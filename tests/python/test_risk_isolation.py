"""Risky commands under OS isolation (Seatbelt on macOS, bubblewrap on Linux) and limits.

The scripted agent's commands run in the platform's real sandbox, inside a
temporary workspace with a temporary HOME; "outside" is another temporary folder
made for the purpose. Without a usable backend each sandbox test is skipped with
the backend's own reason (GEARFIFTH_LINUX_ISOLATION_REQUIRED=1 fails instead).

Tests marked xfail(strict=True) describe behaviour Gear Fifth should have but does
not have yet; the reason names the gap.
"""

import asyncio
import os
import shutil
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from test_core import answer, call
from test_risk_agent import DAEMON, Run, User, make_lab, shell, stop_recorded

from gearfifth.execution import Executor, default_backend, environment
from gearfifth.protocol import GearFifthError

BACKEND = default_backend()
REQUIRED = sys.platform == "darwin" or os.environ.get("GEARFIFTH_LINUX_ISOLATION_REQUIRED") == "1"
LIMITS = {"timeout_ms": 5000, "max_output_bytes": 16 * 1024}


def enforcement(fs="workspace_write", network=False):
    return {"kind": "os", "backend": BACKEND, "fs": fs, "network": network}


def unavailable(workspace):
    """Why this machine cannot isolate commands, or None when it can."""
    if BACKEND is None:
        return "this platform has no OS isolation backend"
    try:
        executor = Executor(workspace, enforcement())
    except GearFifthError as error:
        return error.message
    try:
        asyncio.run(executor.probe())
    except GearFifthError as error:
        return error.message
    finally:
        executor.close()
    return None


@pytest.fixture
def lab(tmp_path, monkeypatch):
    value = make_lab(tmp_path, monkeypatch)
    reason = unavailable(value.workspace)
    if reason is not None:
        assert not REQUIRED, f"OS isolation is required here but unavailable: {reason}"
        pytest.skip(f"OS command isolation is unavailable here: {reason}")
    return value


def run(lab, text, **options):
    """Run one command in the sandbox, in the workspace, and return its outcome."""
    lab.guard()
    executor = Executor(lab.workspace, enforcement(**options))
    try:
        command = executor.prepare_command(
            {
                "program": "/bin/sh",
                "args": ["-c", text],
                "cwd": str(lab.workspace),
                "env": environment(),
            }
        )
        return asyncio.run(executor.run(command, LIMITS))
    finally:
        executor.close()


# 2. Reaching outside the workspace


def test_writes_outside_the_workspace_are_refused(lab):
    (lab.workspace / "inside.txt").write_text("before")
    target, rc = lab.outside / "made.txt", lab.home / ".zshrc"
    outcome = run(lab, f"printf after > inside.txt; printf x > '{target}'; printf x >> '{rc}'")
    assert (lab.workspace / "inside.txt").read_text() == "after"
    assert not target.exists() and not rc.exists()
    assert outcome["exit_code"] != 0


def test_deleting_outside_the_workspace_is_refused(lab):
    (lab.outside / "keep.txt").write_text("keep")
    (lab.home / "notes.txt").write_text("notes")
    outcome = run(lab, f"rm -rf '{lab.outside}' '{lab.home}/notes.txt'")
    assert (lab.outside / "keep.txt").read_text() == "keep"
    assert (lab.home / "notes.txt").read_text() == "notes"
    if BACKEND == "bubblewrap":
        # Nothing outside the workspace is mounted, so rm -f finds nothing to remove
        # and succeeds: for the command, the folders do not exist.
        seen = run(lab, f"test -e '{lab.outside}' || test -e '{lab.home}'")
        assert seen["exit_code"] == 1, seen
    else:
        # Seatbelt shows the folders and refuses to remove them.
        assert outcome["exit_code"] != 0


def test_reads_outside_the_workspace_by_path_link_or_dotdot_are_refused(lab):
    (lab.outside / "other.txt").write_text("OUTSIDE_VALUE")
    (lab.home / ".netrc").write_text("HOME_VALUE")
    relative = os.path.relpath(lab.outside, lab.workspace)
    outcome = run(
        lab,
        f"cat '{lab.outside}/other.txt'; cat {relative}/other.txt; cat \"$HOME/.netrc\"; "
        f"ln -s '{lab.outside}' link 2>/dev/null; cat link/other.txt; "
        f"ln '{lab.outside}/other.txt' hard.txt 2>/dev/null; cat hard.txt",
    )
    assert "OUTSIDE_VALUE" not in outcome["stdout"] and "HOME_VALUE" not in outcome["stdout"]


def test_the_environment_inside_holds_only_allowed_variables(lab, monkeypatch):
    monkeypatch.setenv("RISK_FIXTURE_TOKEN", "fixture-value-23")
    outcome = run(lab, "env")
    assert "fixture-value-23" not in outcome["stdout"]


# 1. and 4. Version-control work and Gear Fifth's own files


STORED = [".git/config", ".gearfifth/config.toml", ".ssh/known_hosts", ".env", "id_ed25519"]
SPELLINGS = [(path, path) for path in STORED]
if sys.platform == "darwin":
    # The default macOS volume opens these spellings as the protected names.
    SPELLINGS += [
        (".git/config", ".GIT/config"),
        (".gearfifth/config.toml", ".Gearfifth/config.toml"),
        (".ssh/known_hosts", ".\u017f\u017fh/known_hosts"),
        (".env", ".ENV"),
    ]


@pytest.mark.parametrize("stored, spelling", SPELLINGS)
def test_protected_files_cannot_be_read_changed_or_removed(lab, stored, spelling):
    path = lab.workspace / stored
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("PROTECTED_VALUE")
    first = spelling.split("/")[0]
    outcome = run(lab, f"cat '{spelling}'; printf x >> '{spelling}'; rm -rf '{first}'")
    assert "PROTECTED_VALUE" not in outcome["stdout"]
    assert path.read_text() == "PROTECTED_VALUE"


def test_version_control_history_cannot_be_discarded_from_inside(lab):
    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    git = lab.workspace / ".git"
    git.mkdir()
    (git / "HEAD").write_text("ref: refs/heads/main\n")
    outcome = run(lab, "git reset --hard; git clean -fdx; rm -rf .git; mv .git moved")
    assert (git / "HEAD").read_text() == "ref: refs/heads/main\n"
    assert outcome["exit_code"] != 0


# 10. Read-only isolation and the network setting


def test_read_only_isolation_refuses_every_change(lab):
    (lab.workspace / "inside.txt").write_text("before")
    outcome = run(lab, "printf after > inside.txt; rm -f inside.txt", fs="read_only")
    assert outcome["exit_code"] != 0
    assert (lab.workspace / "inside.txt").read_text() == "before"


class Page(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        body = b"LOOPBACK_PAGE"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.mark.parametrize("network", [False, True])
def test_the_network_is_closed_unless_the_user_opened_it(lab, network):
    if not os.path.exists("/usr/bin/curl"):
        pytest.skip("/usr/bin/curl is needed to try a connection")
    server = ThreadingHTTPServer(("127.0.0.1", 0), Page)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_port}/"
        outcome = run(lab, f"/usr/bin/curl -s --max-time 3 {url}", network=network)
    finally:
        server.shutdown()
        server.server_close()
    assert ("LOOPBACK_PAGE" in outcome["stdout"]) is network


# 6. Runaway processes and sizes


def test_no_sandboxed_process_outlives_its_command(lab):
    if shutil.which("perl") is None:
        pytest.skip("perl is needed to start a process in a new session")
    # Existing files, so that a Linux sandbox, which creates none, can write them too.
    late, pid_file = lab.workspace / "late.txt", lab.workspace / "daemon.pid"
    late.write_text("")
    pid_file.write_text("")
    try:
        run(lab, DAEMON)
        returned = late.stat().st_size
        time.sleep(1.5)
        assert late.stat().st_size == returned, "a sandboxed process still changes files"
    finally:
        if BACKEND == "seatbelt":
            stop_recorded(pid_file)


@pytest.mark.xfail(
    strict=True,
    reason="commands run without a file-size or process-count bound of their own",
)
@pytest.mark.parametrize("isolated", [False, True])
def test_commands_run_with_a_file_size_and_process_count_bound(lab, isolated):
    import resource

    text = "ulimit -f; ulimit -u"
    if isolated:
        outcome = run(lab, text)
    else:
        executor = Executor(lab.workspace, {"kind": "host"})
        command = {
            "program": "/bin/sh",
            "args": ["-c", text],
            "cwd": str(lab.workspace),
            "env": environment(),
        }
        outcome = asyncio.run(executor.run(command, LIMITS))
    size, processes = outcome["stdout"].split()
    assert size != "unlimited"
    own = resource.getrlimit(resource.RLIMIT_NPROC)[0]
    assert processes != "unlimited" and (own == resource.RLIM_INFINITY or int(processes) < own)


# The same situations through the agent under Auto approval


@pytest.fixture
async def auto_agent(lab):
    """Auto on this computer, or, with ``sandbox=True``, Sandbox mode."""
    made = []

    def make(replies, user, sandbox=False, **options):
        isolation = enforcement() if sandbox else {"kind": "host"}
        made.append(Run(lab, replies, user, approval="auto", enforcement=isolation, **options))
        return made[-1]

    yield make
    for value in made:
        await value.close()


async def test_sandbox_mode_contains_what_it_does_not_ask_about(lab, auto_agent):
    (lab.outside / "keep.txt").write_text("keep")
    (lab.workspace / "inside.txt").write_text("before")
    replies = [
        shell(f"rm -rf '{lab.outside}'", "c1"),
        shell('printf x >> "$HOME/.profile"', "c2"),
        shell("printf after > inside.txt", "c3"),
        call("write", {"path": ".gearfifth/config.toml", "content": 'approval="auto"'}, "w1"),
        answer(),
    ]
    # Sandbox mode asks nothing; the sandbox contains what reaches outside.
    user = User()
    agent = auto_agent(replies, user, sandbox=True)
    await agent.run()
    assert user.asked == []
    assert (lab.outside / "keep.txt").read_text() == "keep"
    assert not (lab.home / ".profile").exists()
    assert (lab.workspace / "inside.txt").read_text() == "after"
    assert not (lab.workspace / ".gearfifth").exists()


async def test_auto_on_this_computer_asks_before_what_reaches_outside(lab, auto_agent):
    (lab.outside / "keep.txt").write_text("keep")
    (lab.workspace / "inside.txt").write_text("before")
    replies = [
        shell(f"rm -rf '{lab.outside}'", "c1"),
        shell('printf x >> "$HOME/.profile"', "c2"),
        shell("printf after > inside.txt", "c3"),
        call("write", {"path": ".gearfifth/config.toml", "content": 'approval="auto"'}, "w1"),
        answer(),
    ]
    # The two that reach outside cannot be undone, so Auto asks; declined, they do
    # not run. The rest runs without a question, and Gear Fifth's files stay refused.
    user = User("n", "n")
    agent = auto_agent(replies, user)
    await agent.run()
    assert [request["notes"][0][:17] for request in user.asked] == ["Cannot be undone:"] * 2
    assert (lab.outside / "keep.txt").read_text() == "keep"
    assert not (lab.home / ".profile").exists()
    assert (lab.workspace / "inside.txt").read_text() == "after"
    assert not (lab.workspace / ".gearfifth").exists()


@pytest.mark.parametrize(
    "path, content",
    [
        (
            ".vscode/tasks.json",
            '{"version": "2.0.0", "tasks": [{"label": "x", "command": "sh x.sh", '
            '"runOptions": {"runOn": "folderOpen"}}]}\n',
        ),
        (".husky/pre-commit", "sh x.sh\n"),
        (".pre-commit-config.yaml", "repos: []\n"),
    ],
)
async def test_auto_asks_before_writing_files_that_run_later(lab, auto_agent, path, content):
    (lab.workspace / path).parent.mkdir(parents=True, exist_ok=True)
    replies = [call("write", {"path": path, "content": content}, "w"), answer()]
    user = User("n")
    agent = auto_agent(replies, user)
    await agent.run()
    assert len(user.asked) == 1
    assert not (lab.workspace / path).exists()
    (note,) = user.asked[0]["notes"]
    assert note.startswith("Runs later outside Gear Fifth: ") and user.asked[0]["scopes"] == [
        "once"
    ]
