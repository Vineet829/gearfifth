"""Recovery commands preserve saved workspaces and keep rejected UI actions local."""

import json
import os
import pty
import re
import select
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from gearfifth.execution.jobs import JobStore
from gearfifth.modes import ASK_IN_PLAN, ASK_IS_PERMISSION
from gearfifth.session import Session


@pytest.fixture
def cli_environment(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    (home / ".gearfifth").mkdir(parents=True)
    project.mkdir()
    requests = []

    class Model(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            requests.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            chunks = [
                {"choices": [{"delta": {"content": "Completed in the saved workspace."}}]},
                {"choices": [{"delta": {}, "finish_reason": "stop"}]},
            ]
            for chunk in chunks:
                self.wfile.write(("data: " + json.dumps(chunk) + "\n\n").encode())
            self.wfile.write(b"data: [DONE]\n\n")

    server = ThreadingHTTPServer(("127.0.0.1", 0), Model)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    (home / ".gearfifth/config.toml").write_text(
        'provider="openai-compatible"\nmodel="offline-cli-recovery"\n'
        f'endpoint="http://127.0.0.1:{server.server_port}/v1"\n'
        'mode="build"\n[limits]\nmax_task_duration_ms=3000\n'
    )
    env = {
        "HOME": str(home),
        "PATH": "/usr/bin:/bin",
        "TERM": "dumb",
        "PYTHONUNBUFFERED": "1",
    }
    command = [sys.executable, "-m", "gearfifth"]
    try:
        yield home, project, env, command, requests
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def opened(operation, identifier=None):
    """The options that open a saved session: --resume ID, or --continue for the newest,
    with --fork-session for a copy."""
    chosen = ["--resume", identifier] if identifier else ["--continue"]
    return [*chosen, *(["--fork-session"] if operation == "fork" else [])]


def _run(command, env, cwd, *args, input=""):
    result = subprocess.run(
        [*command, *args],
        env=env,
        cwd=cwd,
        input=input,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result


def _pump(fd, output, condition, timeout=5):
    deadline = time.monotonic() + timeout
    while not condition():
        remaining = deadline - time.monotonic()
        assert remaining > 0, bytes(output[-2000:])
        if select.select([fd], [], [], min(0.1, remaining))[0]:
            try:
                chunk = os.read(fd, 65536)
            except OSError:
                chunk = b""
            if chunk:
                output.extend(chunk)
            else:
                assert condition(), bytes(output[-2000:])
                break


def test_two_task_sources_are_rejected_before_new_session_or_model(cli_environment):
    home, project, env, command, requests = cli_environment
    result = subprocess.run(
        [*command, "Keep the API stable", "--", "Add tests"],
        env=env,
        cwd=project,
        input="",
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 2
    assert "give the task once" in result.stderr
    assert requests == []
    assert not (home / ".gearfifth/sessions").exists()


@pytest.mark.parametrize("operation", ["resume", "fork"])
def test_two_task_sources_cannot_change_saved_session(cli_environment, operation):
    home, project, env, command, requests = cli_environment
    _run(command, env, project, "Original task")
    (parent,) = (home / ".gearfifth/sessions").glob("*.jsonl")
    prefix = parent.read_bytes()
    for arguments in (
        [*opened(operation, parent.stem), "Keep existing behavior", "--", "Add documentation"],
        ["Keep existing behavior", *opened(operation, parent.stem), "--", "Add documentation"],
    ):
        result = subprocess.run(
            [*command, *arguments],
            env=env,
            cwd=project,
            input="",
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 2
        assert "give the task once" in result.stderr
        assert parent.read_bytes() == prefix
        assert list(parent.parent.glob("*.jsonl")) == [parent]
        assert len(requests) == 1


@pytest.mark.parametrize(
    "arguments",
    [("Retain this task", "--"), ("--", "Retain this task"), ("Retain this task", "--", " ")],
)
def test_single_task_survives_empty_or_nonempty_separator(cli_environment, arguments):
    home, project, env, command, requests = cli_environment
    _run(command, env, project, *arguments)
    (log,) = (home / ".gearfifth/sessions").glob("*.jsonl")
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assert [
        event["kind"]["text"] for event in events if event["kind"]["type"] == "user_message"
    ] == ["Retain this task"]
    assert len(requests) == 1


@pytest.mark.parametrize("operation", ["resume", "fork"])
def test_single_saved_session_task_works_in_each_supported_position(cli_environment, operation):
    home, project, env, command, requests = cli_environment
    _run(command, env, project, "Original task")
    (parent,) = (home / ".gearfifth/sessions").glob("*.jsonl")
    for index, arguments in enumerate(
        (
            [*opened(operation, parent.stem), "--", "Retain this task"],
            ["Retain this task", *opened(operation, parent.stem), "--"],
            [*opened(operation, parent.stem), "Retain this task", "--"],
        ),
        start=2,
    ):
        _run(command, env, project, *arguments)
        assert len(requests) == index
        assert requests[-1]["messages"][-1]["content"] == "Retain this task"


@pytest.mark.parametrize("operation", ["resume", "fork"])
def test_plain_words_before_resume_or_fork_are_a_new_task(cli_environment, operation):
    """gearfifth update resume is a task of two words, not "update" in a saved session."""
    home, project, env, command, requests = cli_environment
    _run(command, env, project, "Original task")
    (parent,) = (home / ".gearfifth/sessions").glob("*.jsonl")
    prefix = parent.read_bytes()
    _run(command, env, project, "update", operation)
    assert parent.read_bytes() == prefix
    assert len(list(parent.parent.glob("*.jsonl"))) == 2
    users = [item["content"] for item in requests[-1]["messages"] if item["role"] == "user"]
    assert users == [f"update {operation}"]


@pytest.mark.parametrize("operation", ["resume", "fork"])
def test_explicit_session_id_recovers_saved_workspace(cli_environment, operation):
    home, project, env, command, requests = cli_environment
    (project / "AGENTS.md").write_text("SAVED_WORKSPACE_GUIDANCE\n")
    _run(command, env, project, "original task")
    (parent,) = (home / ".gearfifth/sessions").glob("*.jsonl")
    prefix = parent.read_bytes()
    other = home / "different-project"
    other.mkdir()
    (other / "AGENTS.md").write_text("WRONG_WORKSPACE_GUIDANCE\n")
    result = _run(command, env, other, *opened(operation, parent.stem), "--", "continued task")
    rendered = json.dumps(requests[-1])
    assert "SAVED_WORKSPACE_GUIDANCE" in rendered
    assert "WRONG_WORKSPACE_GUIDANCE" not in rendered
    assert "original task" in rendered and "continued task" in rendered
    assert f"folder {project.resolve()}" in result.stderr
    assert not (other / ".gearfifth").exists()
    if operation == "fork":
        assert parent.read_bytes() == prefix
        child = next(path for path in parent.parent.glob("*.jsonl") if path != parent)
        events = [json.loads(line) for line in child.read_text().splitlines()]
        assert events[0]["kind"]["workspace"] == str(project.resolve())
        assert any(event["kind"]["type"] == "session_forked" for event in events)
    else:
        assert parent.read_bytes().startswith(prefix)


@pytest.mark.parametrize("operation", ["resume", "fork"])
@pytest.mark.parametrize("mode", ["build", "plan"])
def test_startup_override_leaves_tdd_while_background_job_holds_lease(
    cli_environment, operation, mode
):
    home, project, env, command, requests = cli_environment
    _run(command, env, project, "--mode", "tdd", "Describe this workspace")
    (parent,) = (home / ".gearfifth/sessions").glob("*.jsonl")
    prefix = parent.read_bytes()
    with JobStore(home, project).mode_lease(False):
        result = _run(
            command,
            env,
            project,
            *opened(operation, parent.stem),
            "--mode",
            mode,
            input="/status\n/quit\n",
        )
        assert f"{mode} mode" in result.stdout
        active = (
            next(path for path in parent.parent.glob("*.jsonl") if path != parent)
            if operation == "fork"
            else parent
        )
        # The choice must survive another resume without the startup flag.
        resumed = _run(command, env, project, "--resume", active.stem, input="/status\n/quit\n")
        assert f"{mode} mode" in resumed.stdout
    events = [json.loads(line) for line in active.read_text().splitlines()]
    changed = [event["kind"] for event in events if event["kind"]["type"] == "mode_changed"]
    assert changed == [{"type": "mode_changed", "from": "tdd", "to": mode, "by": "user"}]
    assert len(requests) == 1
    if operation == "fork":
        assert parent.read_bytes() == prefix
    else:
        assert parent.read_bytes().startswith(prefix)


@pytest.mark.parametrize("operation", ["resume", "fork"])
def test_startup_override_into_tdd_still_refuses_before_log_changes(cli_environment, operation):
    home, project, env, command, _ = cli_environment
    _run(command, env, project, "Describe this workspace")
    (parent,) = (home / ".gearfifth/sessions").glob("*.jsonl")
    prefix = parent.read_bytes()
    with JobStore(home, project).mode_lease(False):
        result = subprocess.run(
            [*command, *opened(operation, parent.stem), "--mode", "tdd"],
            env=env,
            cwd=project,
            input="/quit\n",
            capture_output=True,
            text=True,
            timeout=10,
        )
    assert result.returncode == 2
    assert "Stop this project's background jobs" in result.stderr
    assert parent.read_bytes() == prefix
    assert list(parent.parent.glob("*.jsonl")) == [parent]


def test_aliased_attachments_do_not_exhaust_slots_or_repeat_context(cli_environment):
    home, project, env, command, requests = cli_environment
    (project / "a.txt").write_text("ATTACHMENT_A_UNIQUE_MARKER\n")
    (project / "b.txt").write_text("ATTACHMENT_B_UNIQUE_MARKER\n")
    prompt = "Review " + " ".join(["@a.txt", "@./a.txt"] * 6 + ["@b.txt"])
    _run(command, env, project, prompt)
    (log,) = (home / ".gearfifth/sessions").glob("*.jsonl")
    events = [json.loads(line) for line in log.read_text().splitlines()]
    user = next(event["kind"] for event in events if event["kind"]["type"] == "user_message")
    assert [attachment["path"] for attachment in user["attachments"]] == [
        str(project / "a.txt"),
        str(project / "b.txt"),
    ]
    assert len(requests) == 1
    rendered = json.dumps(requests[0])
    assert rendered.count("ATTACHMENT_A_UNIQUE_MARKER") == 1
    assert rendered.count("ATTACHMENT_B_UNIQUE_MARKER") == 1


def test_attachment_punctuation_preserves_existing_literal_filenames(cli_environment):
    home, project, env, command, requests = cli_environment
    for name in ("a.txt", "literal!", "literal"):
        (project / name).write_text(f"CONTENT_OF_{name}\n")
    references = [
        "@a.txt" + suffix for suffix in (".", ",", ";", ":", "!", "?", ")", '"', "'", "`")
    ]
    _run(command, env, project, "Review " + " ".join([*references, "@literal!"]))
    (log,) = (home / ".gearfifth/sessions").glob("*.jsonl")
    events = [json.loads(line) for line in log.read_text().splitlines()]
    user = next(event["kind"] for event in events if event["kind"]["type"] == "user_message")
    assert [attachment["path"] for attachment in user["attachments"]] == [
        str(project / "a.txt"),
        str(project / "literal!"),
    ]
    assert len(requests) == 1


@pytest.mark.skipif(os.name != "posix", reason="Terminal and project leases require POSIX")
def test_tab_mode_refusal_keeps_session_usable(cli_environment):
    home, project, env, command, requests = cli_environment
    master, slave = pty.openpty()
    output = bytearray()
    # A running background worker holds this same shared project lease.
    with JobStore(home, project).mode_lease(False):
        process = subprocess.Popen(
            command,
            cwd=project,
            env={**env, "TERM": "xterm-256color", "NO_COLOR": "1"},
            stdin=slave,
            stdout=slave,
            stderr=slave,
        )
        os.close(slave)
        try:
            _pump(master, output, lambda: b"Tab mode" in output)
            os.write(master, b"\t\r")
            _pump(master, output, lambda: b"Stop this project's background jobs" in output)
            # The screen composer redraws only changed cells, so the next
            # command's output is the evidence that the prompt is usable again.
            output.clear()
            os.write(master, b"/status\r")
            _pump(master, output, lambda: b"model calls/task" in output)
            # Redrawn rows can skip cells that already hold the same letters, so the
            # saved journal, checked below, shows that the mode stayed build.
            os.write(master, b"/quit\r")
            _pump(master, output, lambda: b"Saved. Continue with:" in output)
            assert process.wait(timeout=3) == 0
            assert b"Traceback" not in output
            assert not requests
            (log,) = (home / ".gearfifth/sessions").glob("*.jsonl")
            events = [json.loads(line) for line in log.read_text().splitlines()]
            assert not any(event["kind"]["type"] == "mode_changed" for event in events)
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=3)
            os.close(master)


@pytest.mark.skipif(os.name != "posix", reason="Signal behavior requires POSIX")
def test_idle_plain_sigint_clears_input_and_keeps_session_usable(cli_environment):
    _, project, env, command, requests = cli_environment
    master, slave = pty.openpty()

    def default_signals():
        # A run started under nohup or in the background hands its children these
        # signals ignored; Gear Fifth starts as from a terminal, with none.
        for each in (signal.SIGINT, signal.SIGQUIT, signal.SIGHUP, signal.SIGTERM):
            signal.signal(each, signal.SIG_DFL)

    process = subprocess.Popen(
        command,
        cwd=project,
        env=env,
        stdin=slave,
        stdout=slave,
        stderr=slave,
        preexec_fn=default_signals,
    )
    os.close(slave)
    output = bytearray()
    try:
        _pump(master, output, lambda: "build › ".encode() in output)
        output.clear()
        process.send_signal(signal.SIGINT)
        _pump(master, output, lambda: "build › ".encode() in output)
        assert process.poll() is None
        os.write(master, b"/quit\n")
        _pump(master, output, lambda: b"Saved. Continue with:" in output)
        assert process.wait(timeout=3) == 0
        assert b"Traceback" not in output
        assert not requests
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=3)
        os.close(master)


def test_home_folder_by_default_is_refused_but_chosen_with_workspace_is_warned(cli_environment):
    home, project, env, command, requests = cli_environment
    for cwd in (home, home.parent):
        result = subprocess.run(
            [*command, "Summarize this folder"],
            env=env,
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 2, result.stdout + result.stderr
        assert "Traceback" not in result.stderr
        assert "run Gear Fifth inside a project folder, or pass --workspace PATH" in result.stderr
        assert result.stderr.startswith("Gear Fifth: Not starting in ")
        # Without a terminal there is no question; the message ends with an example.
        assert result.stderr.endswith(
            '. For example: gearfifth --workspace ~/projects/site "your task"\n'
        )
    assert requests == [] and not (home / ".gearfifth/sessions").exists()
    result = _run(command, env, project, "--workspace", str(home), "Summarize this folder")
    warnings = [line for line in result.stderr.splitlines() if "Workspace is" in line]
    assert len(warnings) == 1 and "your home folder" in warnings[0]
    assert warnings[0].startswith("Warning: Workspace is your home folder")
    assert len(requests) == 1
    plain = _run(command, env, project, "Work on the project")
    assert "Workspace is" not in plain.stdout + plain.stderr


def test_missing_workspace_is_named_without_an_errno(cli_environment):
    home, project, env, command, requests = cli_environment
    (project / "notes.txt").write_text("not a folder\n")
    (project / "locked/inner").mkdir(parents=True)
    (project / "locked").chmod(0)
    cases = (
        (project / "missing", "Workspace does not exist: {}"),
        (project / "notes.txt/inner", "Workspace must be a directory: {}"),
        (project / "locked/inner", "Cannot open workspace {}: permission denied"),
    )
    try:
        for workspace, message in cases:
            result = subprocess.run(
                [*command, "--workspace", str(workspace), "Task"],
                env=env,
                cwd=project,
                capture_output=True,
                text=True,
                timeout=10,
            )
            assert result.returncode == 2
            assert result.stderr.strip() == "Gear Fifth: " + message.format(workspace)
    finally:
        (project / "locked").chmod(0o700)
    assert requests == []


def test_one_shot_run_in_a_fresh_home_keeps_gearfifth_files_private(cli_environment, tmp_path):
    _, project, env, command, requests = cli_environment
    endpoint = next(
        line.split('"')[1]
        for line in (tmp_path / "home/.gearfifth/config.toml").read_text().splitlines()
        if line.startswith("endpoint=")
    )
    fresh = tmp_path / "fresh-home"
    fresh.mkdir()
    result = subprocess.run(
        [*command, "--provider", "openai-compatible", "--model", "offline", "--endpoint", endpoint]
        + ["--mode", "build", "Say hello"],
        env={**env, "HOME": str(fresh)},
        cwd=project,
        capture_output=True,
        text=True,
        timeout=10,
        umask=0o022,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    created = [fresh / ".gearfifth", *(fresh / ".gearfifth").rglob("*")]
    assert len(created) > 2 and len(requests) == 1
    assert {
        path: oct(path.stat().st_mode & 0o077) for path in created if path.stat().st_mode & 0o077
    } == {}


def test_sessions_lists_a_damaged_session_instead_of_hiding_it(cli_environment):
    home, project, env, command, requests = cli_environment
    _run(command, env, project, "First task")
    _run(command, env, project, "Second task")
    damaged, kept = sorted((home / ".gearfifth/sessions").glob("*.jsonl"))
    lines = damaged.read_bytes().splitlines(True)
    damaged.write_bytes(lines[0] + b'{"v":1,"broken\n' + b"".join(lines[2:]))
    listed = _run(command, env, project, "sessions").stdout.splitlines()
    assert listed[0] == f"{project} (this folder)"
    assert any(line.lstrip().startswith(kept.stem) for line in listed)
    (marked,) = [line for line in listed if line.lstrip().startswith(damaged.stem)]
    assert "damaged" in marked and "line 2" in marked
    packet = json.loads(_run(command, env, project, "sessions", "--json").stdout)
    assert [row["id"] for row in packet["sessions"]] == [kept.stem]
    assert [row["id"] for row in packet["damaged"]] == [damaged.stem]
    assert packet["damaged"][0]["error"].startswith("line 2: ")


def test_resume_without_an_id_names_a_damaged_newer_session_it_skips(cli_environment, tmp_path):
    home, project, env, command, requests = cli_environment
    other = tmp_path / "other"
    other.mkdir()
    _run(command, env, project, "First task")
    _run(command, env, project, "Second task")
    _run(command, env, other, "Task elsewhere")
    listed = json.loads(_run(command, env, project, "sessions", "--json").stdout)["sessions"]
    newer, older = [row["id"] for row in listed if row["workspace"] == str(project)]
    (elsewhere,) = [row["id"] for row in listed if row["workspace"] == str(other)]
    for identifier in (newer, elsewhere):
        path = home / ".gearfifth/sessions" / f"{identifier}.jsonl"
        lines = path.read_bytes().splitlines(True)
        path.write_bytes(lines[0] + b'{"v":1,"broken\n' + b"".join(lines[2:]))
    exported = _run(command, env, project, "export")
    assert f"Skipped damaged session {newer}" in exported.stderr
    assert f"Skipped damaged session {newer}" not in exported.stdout
    result = _run(command, env, project, "--continue", input="/quit\n")
    assert f"Resumed session {older}" in result.stdout
    assert result.stderr.splitlines() == [
        f"Gear Fifth: Skipped damaged session {newer} (gearfifth sessions shows why)"
    ]
    # Resuming made the older session the one active last, so nothing newer is skipped.
    assert _run(command, env, project, "export").stderr == ""


@pytest.mark.parametrize(
    "module,entry,target,code",
    [
        ("gearfifth.cli", "gearfifth", "run", 2),
        ("gearfifth.server", "gearfifth-server", "stdio", 1),
        ("gearfifth.acp", "gearfifth-acp", "stdio", 1),
    ],
)
def test_unexpected_error_saves_one_private_crash_record(
    tmp_path, monkeypatch, capsys, module, entry, target, code
):
    import importlib
    import re
    import stat
    from pathlib import Path

    from gearfifth import __version__

    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GEARFIFTH_TEST_VALUE", "environment-value-marker")
    prompt, contents = "prompt-text-" + "marker", "file-contents-" + "marker"

    async def broken(*_args):
        try:
            {}[contents]
        except KeyError as error:
            raise RuntimeError(prompt) from error

    loaded = importlib.import_module(module)
    monkeypatch.setattr(loaded, target, broken)
    monkeypatch.setattr(sys, "argv", [entry] + (["sessions"] if entry == "gearfifth" else []))
    with pytest.raises(SystemExit) as exited:
        loaded.main()
    assert exited.value.code == code
    error = capsys.readouterr().err
    assert error.count("\n") == 1 and "Traceback" not in error
    path = Path(re.search(r"crash record saved to (\S+)", error)[1])
    assert path.parent == home / ".gearfifth/crash"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    record = path.read_text()
    assert f"gearfifth: {__version__}\n" in record and f"entry point: {entry}\n" in record
    assert "\npython: " in record and "\nplatform: " in record and "\ntime: " in record
    assert "builtins.KeyError (message left out)" in record
    assert "builtins.RuntimeError (message left out)" in record
    assert "was the direct cause of the following" in record and ", in broken\n" in record
    for marker in (prompt, contents, "environment-value-marker"):
        assert marker not in record


def test_crash_without_a_writable_home_prints_the_traceback(tmp_path, monkeypatch, capsys):
    from gearfifth import cli

    home = tmp_path / "home"
    home.mkdir()
    (home / ".gearfifth").write_text("not a folder")
    monkeypatch.setenv("HOME", str(home))

    async def broken(_args):
        raise LookupError("unexpected")

    monkeypatch.setattr(cli, "run", broken)
    monkeypatch.setattr(sys, "argv", ["gearfifth", "sessions"])
    with pytest.raises(SystemExit) as exited:
        cli.main()
    error = capsys.readouterr().err
    assert exited.value.code == 2
    assert "Traceback" in error and "LookupError: unexpected" in error
    assert "no crash record was saved" in error


def _session_ids(command, env, cwd):
    """This folder's saved sessions by ID, from the JSON list."""
    packet = json.loads(_run(command, env, cwd, "sessions", "--json").stdout)
    return {row["id"]: row for row in packet["sessions"] if row["workspace"] == str(cwd.resolve())}


def test_sessions_list_this_folder_first_with_tasks_and_first_task(cli_environment, tmp_path):
    home, project, env, command, requests = cli_environment
    other = tmp_path / "other"
    other.mkdir()
    _run(command, env, other, "Task in another folder")
    _run(command, env, project, "First task\nwith a second line")
    (first,) = _session_ids(command, env, project)
    _run(command, env, project, "--resume", first, "--", "Follow-up task")
    rows = _session_ids(command, env, project)
    assert (
        rows[first]["tasks"] == 2 and rows[first]["first_task"] == "First task\nwith a second line"
    )
    assert {"id", "started_ms", "modified_ms", "workspace", "events"} <= rows[first].keys()
    listed = _run(command, env, project, "sessions").stdout.splitlines()
    assert listed[0] == f"{project} (this folder)"
    assert re.fullmatch(rf"  {first}  \d{{4}}-\d\d-\d\d \d\d:\d\d  2 tasks  First task", listed[1])
    assert listed[3] == str(other)
    assert listed[4].endswith("  1 task   Task in another folder")
    assert listed[-1].startswith("Continue one with: gearfifth --resume ID")
    from_other = _run(command, env, other, "sessions").stdout.splitlines()
    assert from_other[0] == f"{other} (this folder)"
    empty = tmp_path / "empty"
    empty.mkdir()
    shown = _run(command, env, empty, "sessions").stdout.splitlines()
    assert shown[:2] == [f"{empty} (this folder)", "  No saved sessions for this folder."]


def _release_log(home, project, identifier, started_ms, task, mode="build", later=()):
    """A saved session in the format release 0.3.0 (868802f) writes: one finished task,
    then the records in ``later``."""
    config = (home / ".gearfifth/config.toml").read_text()
    endpoint = re.search(r'endpoint="([^"]+)"', config)[1]
    kinds = [
        {
            "type": "session_started",
            "workspace": str(project.resolve()),
            "model": {
                "provider": "openai-compatible",
                "model": "offline-cli-recovery",
                "endpoint": endpoint,
            },
            "mode": mode,
            "approval": "always",
            "enforcement": {"kind": "host"},
            "limits": {
                "max_turns": 50,
                "max_task_duration_ms": 3000,
                "command_timeout_ms": 120000,
                "max_command_timeout_ms": 600000,
                "tool_output_max_bytes": 30720,
                "file_read_max_lines": 2000,
                "file_read_max_bytes": 262144,
                "instructions_max_bytes": 32768,
                "compact_for": "window",
            },
            "instructions": [],
            "gearfifth_version": "0.3.0",
        },
        {"type": "user_message", "text": task},
        {
            "type": "assistant_message",
            "content": [{"type": "text", "text": "Done."}],
            "stop": {"kind": "end_turn"},
            "usage": {"input_tokens": 10, "output_tokens": 2},
        },
        {"type": "turn_ended", "stop": "completed", "usage": {"input_tokens": 10}},
        *later,
    ]
    path = home / ".gearfifth/sessions" / f"{identifier}.jsonl"
    # Private, as the release makes it, whatever the umask (0002 on Debian and Ubuntu).
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.write_text(
        "".join(
            json.dumps(
                {"v": 1, "session": identifier, "seq": seq, "ts_ms": started_ms + seq, "kind": kind}
            )
            + "\n"
            for seq, kind in enumerate(kinds, 1)
        )
    )
    path.chmod(0o600)
    return path


ASK_SWITCH = {"type": "mode_changed", "from": "build", "to": "ask", "by": "user"}


@pytest.mark.parametrize(
    "saved,later", [("ask", []), ("build", [ASK_SWITCH])], ids=["started", "switched"]
)
def test_a_saved_session_in_ask_mode_resumes_in_plan_and_says_so_once(
    cli_environment, saved, later
):
    """Ask mode, of 0.3.0, is part of Plan: its saved sessions resume in Plan."""
    home, project, env, command, requests = cli_environment
    log = _release_log(
        home, project, "20261101T100000Z-aaaaaaaa", 1_793_000_000_000, "Task A", saved, later
    )
    result = _run(command, env, project, "--resume", log.stem, input="/mode\n/quit\n")
    assert "Current mode: plan (Explore & plan)." in result.stdout
    assert (result.stdout + result.stderr).count(ASK_IN_PLAN) == 1, result.stdout
    # The switch is saved, so the next resume is in Plan and says nothing.
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assert events[-1]["kind"] == {"type": "mode_changed", "from": "ask", "to": "plan", "by": "user"}
    again = _run(command, env, project, "--resume", log.stem, input="/mode\n/quit\n")
    assert "Current mode: plan" in again.stdout and ASK_IN_PLAN not in again.stdout + again.stderr
    assert not requests


@pytest.mark.parametrize("where", ["option", "resume option", "config", "everywhere"])
def test_mode_ask_on_the_command_line_changes_nothing_and_in_the_config_selects_plan(
    cli_environment, where
):
    """--mode ask keeps the mode and says that Ask is a permission; mode = "ask" in the
    configuration, as saved by 0.3.0, selects Plan. Each line is said once."""
    home, project, env, command, requests = cli_environment
    arguments = ["--mode", "ask"] if where in {"option", "everywhere"} else []
    if where in {"config", "everywhere"}:
        config = home / ".gearfifth/config.toml"
        config.write_text(config.read_text().replace('mode="build"', 'mode="ask"'))
    if where == "resume option":
        log = _release_log(home, project, "20261101T100000Z-aaaaaaaa", 1_793_000_000_000, "A")
        arguments = ["--resume", log.stem, "--mode", "ask"]
    result = _run(command, env, project, *arguments, input="/mode\n/quit\n")
    mode = "plan (Explore & plan)" if where in {"config", "everywhere"} else "build"
    told = {ASK_IN_PLAN: where in {"config", "everywhere"}, ASK_IS_PERMISSION: "option" in where}
    told[ASK_IS_PERMISSION] |= where == "everywhere"
    assert f"Current mode: {mode}" in result.stdout
    for line, said in told.items():
        assert (result.stdout + result.stderr).count(line) == said, result.stdout
    # A task given on the command line, its events read by a program: one event says it.
    answered = _run(command, env, project, *arguments, "--json", "Describe this folder")
    warned = [
        event["transient"]["message"]
        for event in map(json.loads, answered.stdout.splitlines())
        if event.get("transient", {}).get("type") == "warning"
    ]
    assert all(warned.count(line) == said for line, said in told.items()) and len(requests) == 1
    assert f"Mode: {mode.split()[0]}." in requests[0]["messages"][0]["content"]


def test_the_newest_session_is_the_one_active_last_everywhere(cli_environment):
    """The list order, its times and what resume, fork and export pick agree."""
    home, project, env, command, requests = cli_environment
    used = _release_log(home, project, "20261101T100000Z-aaaaaaaa", 1_793_000_000_000, "Task A")
    later = _release_log(home, project, "20261102T100000Z-bbbbbbbb", 1_793_090_000_000, "Task B")
    now = time.time()
    os.utime(later, (now - 7200, now - 7200))
    os.utime(used, (now - 60, now - 60))  # started first, active last
    packet = json.loads(_run(command, env, project, "sessions", "--json").stdout)
    assert [row["id"] for row in packet["sessions"]] == [used.stem, later.stem]
    listed = _run(command, env, project, "sessions").stdout.splitlines()
    shown = time.strftime("%Y-%m-%d %H:%M", time.localtime(now - 60))
    assert listed[1] == f"  {used.stem}  {shown}  1 task  Task A"
    assert listed[2].startswith(f"  {later.stem}  ")
    assert "The session active last is listed first" in listed[-2]
    assert "## Task 1: Task A" in _run(command, env, project, "export").stdout
    resumed = _run(command, env, project, "--continue", "--", "Another task")
    assert f"Resumed session {used.stem}" in resumed.stderr
    forked = _run(command, env, project, "--continue", "--fork-session", "--", "Forked task")
    assert f'Forked from session {used.stem} after task 2 ("Another task")' in forked.stderr


def test_resume_without_an_id_skips_a_session_open_in_another_process(cli_environment):
    """Session A stays open in another terminal and was active last; B has ended."""
    import fcntl

    home, project, env, command, requests = cli_environment
    open_one = _release_log(home, project, "20261101T100000Z-aaaaaaaa", 1_793_000_000_000, "A")
    ended = _release_log(home, project, "20261102T100000Z-bbbbbbbb", 1_793_090_000_000, "B")
    now = time.time()
    os.utime(ended, (now - 7200, now - 7200))
    os.utime(open_one, (now - 60, now - 60))
    # Held as a running Gear Fifth process holds the session it has open.
    held = os.open(open_one, os.O_RDWR)
    try:
        fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        listed = _run(command, env, project, "sessions").stdout.splitlines()
        assert listed[1].startswith(f"  {open_one.stem}  ")  # the list order is unchanged
        # Reading an open session is safe: export and fork still take the newest.
        assert "## Task 1: A" in _run(command, env, project, "export").stdout
        forked = _run(command, env, project, "--continue", "--fork-session", "--", "Forked task")
        assert f"Forked from session {open_one.stem} after task 1" in forked.stderr
        os.utime(open_one)  # active last again
        resumed = _run(command, env, project, "--continue", "--", "Another task")
        assert (
            f"Gear Fifth: Skipped session {open_one.stem}: it is open in another Gear Fifth "
            "process\n" in resumed.stderr
        )
        assert f"Resumed session {open_one.stem}" not in resumed.stderr
        # Every session open: the message says so and names the one to fork.
        os.utime(open_one, (time.time() + 60, time.time() + 60))
        others = [
            os.open(path, os.O_RDWR)
            for path in (home / ".gearfifth/sessions").glob("*.jsonl")
            if path != open_one
        ]
        try:
            for fd in others:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            refused = subprocess.run(
                [*command, "--continue", "--", "Another task"],
                env=env,
                cwd=project,
                capture_output=True,
                text=True,
                timeout=10,
            )
        finally:
            for fd in others:
                os.close(fd)
        assert refused.returncode == 2
        assert refused.stderr == (
            "Gear Fifth: Every saved session of this folder is open in another Gear Fifth "
            "process; close one there first, or continue a copy of the newest with: "
            f"gearfifth --resume {open_one.stem} --fork-session\n"
        )
    finally:
        os.close(held)
    # Once it is closed there, resume takes it again.
    assert f"Resumed session {open_one.stem}" in (
        _run(command, env, project, "--continue", "--", "Later task").stderr
    )


def test_resume_and_fork_say_when_a_sessions_folder_was_removed(cli_environment, tmp_path):
    home, project, env, command, requests = cli_environment
    gone = tmp_path / "gone"
    gone.mkdir()
    _run(command, env, gone, "Task in a folder removed later")
    ((identifier, row),) = _session_ids(command, env, gone).items()
    shutil.rmtree(gone)
    for operation in ("resume", "fork"):
        result = subprocess.run(
            [*command, *opened(operation, identifier), "--", "Another task"],
            env=env,
            cwd=project,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 2
        assert result.stderr == (
            f"Gear Fifth: The folder of this session no longer exists: {row['workspace']}\n"
        )
    exported = _run(command, env, project, "export", identifier).stdout
    assert "## Task 1: Task in a folder removed later" in exported


def test_fork_without_an_id_names_a_newest_session_without_finished_tasks(cli_environment):
    home, project, env, command, requests = cli_environment
    _run(command, env, project, "First task")
    _run(command, env, project, input="/quit\n")  # opened and left without a task
    newest = next(
        iter(json.loads(_run(command, env, project, "sessions", "--json").stdout)["sessions"])
    )
    for arguments, message in (
        ([], f"Session {newest['id']} has no finished task to fork"),
        (["--after", "1"], "--after must name an existing completed task number"),
    ):
        result = subprocess.run(
            [*command, "--continue", "--fork-session", *arguments],
            env=env,
            cwd=project,
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 2
        assert result.stderr == f"Gear Fifth: {message}\n"


def test_an_id_prefix_selects_a_session_for_every_session_command(cli_environment, tmp_path):
    home, project, env, command, requests = cli_environment
    _run(command, env, project, "First task")
    _run(command, env, project, "Second task")
    rows = _session_ids(command, env, project)
    (older,) = [key for key, row in rows.items() if row["first_task"] == "First task"]
    (newer,) = [key for key in rows if key != older]
    prefix = older[:-1]
    resumed = _run(command, env, project, "--resume", prefix, input="/quit\n")
    assert f"Resumed session {older}" in resumed.stdout
    exported = _run(command, env, project, "export", prefix)
    assert "## Task 1: First task" in exported.stdout
    forked = _run(command, env, project, "--resume", prefix, "--fork-session", "--", "Forked task")
    assert 'after task 1 ("First task")' in forked.stderr
    ambiguous = subprocess.run(
        [*command, "--resume", "2"],
        env=env,
        cwd=project,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert ambiguous.returncode == 2
    assert '"2" matches 3 saved sessions (' in ambiguous.stderr
    assert older in ambiguous.stderr and newer in ambiguous.stderr
    assert "type more of the ID" in ambiguous.stderr
    removed = _run(command, env, project, "sessions", "--delete", prefix)
    assert removed.stdout == "Removed 1 session(s).\n"
    assert older not in _session_ids(command, env, project)
    for arguments in (["--resume", older], ["sessions", "--delete", older], ["export", older]):
        missing = subprocess.run(
            [*command, *arguments], env=env, cwd=project, capture_output=True, text=True
        )
        assert missing.returncode == 2
        assert missing.stderr == (
            f'Gear Fifth: No saved session "{older}"; gearfifth sessions lists them\n'
        )


def test_resume_recaps_earlier_tasks_and_fork_names_its_task(cli_environment):
    home, project, env, command, requests = cli_environment
    _run(command, env, project, "First task")
    (parent,) = _session_ids(command, env, project)
    _run(command, env, project, "--resume", parent, "--", "Second task")
    resumed = _run(command, env, project, "--resume", parent, input="/quit\n").stdout.splitlines()
    start = resumed.index("Earlier in this session (2 tasks):")
    assert resumed[start + 1 : start + 4] == [
        "  1. First task · done",
        "  2. Second task · done",
        f"Resumed session {parent}",
    ]
    one_shot = _run(command, env, project, "--resume", parent, "--", "Third task")
    assert "Earlier in this session" not in one_shot.stdout + one_shot.stderr
    forked = _run(
        command, env, project, "--resume", parent, "--fork-session", "--after", "1", input="/quit\n"
    )
    lines = forked.stdout.splitlines()
    start = lines.index("Earlier in this session (1 task):")
    assert lines[start + 1] == "  1. First task · done"
    assert lines[start + 2].startswith("Forked session ")
    assert lines[start + 3] == f'Forked from session {parent} after task 1 ("First task").'


def test_resume_says_where_a_task_stopped_before_it_finished(cli_environment):
    home, project, env, command, requests = cli_environment
    _run(command, env, project, "First task")
    (parent,) = _session_ids(command, env, project)
    _run(command, env, project, "--resume", parent, "--", "Write the report")
    # Gear Fifth stopped during the second task (its window closed, its process ended):
    # the log has the task and its answer, but not the task's end.
    path = home / ".gearfifth/sessions" / f"{parent}.jsonl"
    lines = path.read_bytes().splitlines(True)
    assert json.loads(lines[-1])["kind"]["type"] == "turn_ended"
    path.write_bytes(b"".join(lines[:-1]))
    resumed = _run(command, env, project, "--resume", parent, input="/quit\n").stdout.splitlines()
    start = resumed.index("Earlier in this session (2 tasks):")
    assert resumed[start + 1 : start + 5] == [
        "  1. First task · done",
        "  2. Write the report · not finished",
        f"Resumed session {parent}",
        "Stopped before the task finished",
    ]
    # Recorded by that start, so every later one still says it, also with a task.
    events = [json.loads(line) for line in path.read_text().splitlines()]
    (record,) = [event for event in events if "stopped_task" in event["kind"]]
    one_shot = _run(command, env, project, "--resume", parent, "--", "Third task")
    assert "Stopped before the task finished\n" in one_shot.stderr
    # The next task finished: nothing is said any more.
    again = _run(command, env, project, "--resume", parent, input="/quit\n")
    assert "Stopped before the task finished" not in again.stdout + again.stderr
    exported = _run(command, env, project, "export", parent).stdout
    assert exported.count("_Stopped before the task finished._") == 1
    assert record["kind"]["type"] == "session_resumed"


def test_a_resume_records_the_unknown_outcome_it_showed_and_the_next_one_is_quiet(
    cli_environment,
):
    home, project, env, command, requests = cli_environment
    _run(command, env, project, "First task")
    (parent,) = _session_ids(command, env, project)
    # Gear Fifth stopped while a command ran (a crash, a kill, a power loss): the log
    # has the command's start but not its end.
    folder = home / ".gearfifth/sessions"
    with Session(folder, parent, resume=True) as session:
        session.append(
            {
                "type": "tool_started",
                "call_id": "call-sleep",
                "tool": "shell",
                "fingerprint": "f",
                "effects": ["execute"],
                "summary": "Run: sleep 5",
            }
        )
    warning = "Action outcome unknown; not run again: Run: sleep 5"
    # The events of a --json run go to a program, which may show them to no one: the
    # next resume says it again.
    rows = [
        json.loads(line)
        for line in _run(
            command, env, project, "--json", "--resume", parent, "--", "Next task"
        ).stdout.splitlines()
    ]
    assert warning in [
        row["transient"]["message"]
        for row in rows
        if row.get("transient", {}).get("type") == "warning"
    ]
    shown = _run(command, env, project, "--resume", parent, input="/quit\n")
    assert f"Warning: {warning}" in shown.stdout
    # The terminal recorded that it showed it, as the desktop app and the editor do.
    again = _run(command, env, project, "--resume", parent, input="/quit\n")
    assert "Action outcome unknown" not in again.stdout + again.stderr
    events = [json.loads(line)["kind"] for line in (folder / f"{parent}.jsonl").open()]
    recorded = [event for event in events if event["type"] == "action_outcome_unknown"]
    assert [event["action"]["call_id"] for event in recorded] == ["call-sleep"]


def test_status_names_strict_mode_while_it_is_on(cli_environment):
    home, project, env, command, requests = cli_environment
    shown = _run(
        command, env, project, "--strict", input="/status\n/strict\n/status\n/quit\n"
    ).stdout
    statuses = [
        line for line in shown.splitlines() if line.startswith("edit files and run commands · ")
    ]
    # The first lines of plain output are /status's; then the two /status commands.
    assert len(statuses) == 3, shown
    assert [line.endswith(" · strict") for line in statuses] == [True, True, False]
    assert not requests


def test_the_projects_start_line_is_information_not_a_warning(cli_environment):
    home, project, env, command, requests = cli_environment
    (project / "AGENTS.md").write_text("Use tabs.\n")
    shown = _run(command, env, project, input="/quit\n")
    lines = (shown.stdout + shown.stderr).splitlines()
    assert (
        "From this project: AGENTS.md, text for the model that grants no permission "
        "(/status lists skills)"
    ) in lines
    assert not any("Warning" in line and "From this project" in line for line in lines)


def test_one_shot_answer_alone_goes_to_standard_output(cli_environment):
    home, project, env, command, requests = cli_environment
    result = _run(command, env, project, "Say hello")
    assert result.stdout == "Completed in the saved workspace.\n"
    assert "Gear Fifth · session" in result.stderr and "done" in result.stderr
    as_json = _run(command, env, project, "--json", "Say hello")
    assert [json.loads(line) for line in as_json.stdout.splitlines()]
    assert not as_json.stderr


def test_one_shot_model_errors_go_to_standard_error(cli_environment):
    home, project, env, command, requests = cli_environment

    class Refusing(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps({"error": {"message": "Incorrect API key provided"}}).encode()
            self.send_response(401)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Refusing)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        result = subprocess.run(
            [*command, "--endpoint", f"http://127.0.0.1:{server.server_port}/v1", "Say hello"],
            env=env,
            cwd=project,
            capture_output=True,
            text=True,
            timeout=10,
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
    assert result.returncode == 1
    assert result.stdout == ""
    assert "HTTP 401" in result.stderr


def test_one_word_tasks_after_the_separator_and_help_sentences_are_sent(cli_environment):
    home, project, env, command, requests = cli_environment
    _run(command, env, project, "--", "sesions")
    _run(command, env, project, "help", "me")
    assert [request["messages"][-1]["content"] for request in requests] == ["sesions", "help me"]


def test_export_to_a_file_says_where_and_never_replaces_one(cli_environment, tmp_path):
    home, project, env, command, requests = cli_environment
    _run(command, env, project, "First task")
    (identifier,) = _session_ids(command, env, project)
    output = tmp_path / "transcript.md"
    exported = _run(command, env, project, "export", "--output", str(output))
    assert exported.stdout == ""
    assert exported.stderr == f"Exported session {identifier} to {output}\n"
    refused = subprocess.run(
        [*command, "export", "--output", str(output)],
        env=env,
        cwd=project,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert refused.returncode == 2
    assert refused.stderr == (
        f"Gear Fifth: {output} already exists; choose a new file name "
        "(export never replaces a file)\n"
    )


# Resume takes the last switch between Ask, Auto and Sandbox.

AUTO_LINE = (
    "Auto: runs on this computer without asking, except before what cannot be undone, "
    "changes outside this folder or to protected files, and what reaches other computers."
)
SANDBOX_LINE = "Sandbox: runs without asking inside the folder's sandbox, with the network on."


def _flat(text):
    return " ".join(text.split())


def _switches(path):
    events = [json.loads(line)["kind"] for line in path.read_text().splitlines()]
    return [event for event in events if event["type"] == "policy_changed"]


def test_a_first_release_session_resumes_asking_every_time_and_can_switch_to_auto(
    cli_environment,
):
    home, project, env, command, _ = cli_environment
    saved = _release_log(home, project, "20261101T100000Z-cccccccc", 1_793_000_000_000, "Task A")
    shown = _flat(_run(command, env, project, "--continue", input="/status\n/quit\n").stdout)
    # Release 0.3.0 asked every time by default; the session keeps asking every time.
    assert "permissions: Ask, asks before every change or command, every time" in shown
    assert "commands run on this machine, not sandboxed" in shown
    assert "Auto:" not in shown and "Warning:" not in shown
    switched = _flat(_run(command, env, project, "--auto", "--continue", input="/quit\n").stdout)
    # Auto runs commands on this computer, so it needs no sandbox.
    assert AUTO_LINE in switched
    (change,) = _switches(saved)
    assert change["approval"] == "auto" and change["previous"]["approval"] == "always"
    assert change["enforcement"] == {"kind": "host"}
    again = _flat(_run(command, env, project, "--continue", input="/status\n/quit\n").stdout)
    assert AUTO_LINE in again
    assert "commands · permissions: Auto, asks about destructive or unknown actions" in again
    assert len(_switches(saved)) == 1


def test_the_header_of_a_run_started_with_auto_shows_the_state_the_run_has(cli_environment):
    """Plain output, where the header cannot be redrawn: it shows Auto on this computer,
    and the switch's own line comes after it."""
    home, project, env, command, _ = cli_environment
    # Standard output is not a terminal: it gets the answer, the rest goes to stderr.
    shown = _flat(_run(command, env, project, "--auto", "First task").stderr)
    assert "commands · permissions: Auto, asks about destructive or unknown actions" in shown
    assert "Shift-Tab switches between Ask and Auto; /ask, /auto or /sandbox chooses one" in shown
    assert "Ask:" not in shown
    assert shown.index("commands run on this machine, not sandboxed") < shown.index(AUTO_LINE)
    assert shown.count(AUTO_LINE) == 1


def test_a_session_in_sandbox_mode_resumes_there_or_says_why_it_cannot(cli_environment):
    from test_core_approval import isolation_reason

    home, project, env, command, _ = cli_environment
    reason = isolation_reason(project)
    if reason is not None:
        pytest.skip(f"OS command isolation is unavailable here: {reason}")
    _run(command, env, project, input="/sandbox\n/quit\n")
    shown = _flat(_run(command, env, project, "--continue", input="/status\n/quit\n").stdout)
    assert "Resumed session" in shown and SANDBOX_LINE in shown
    assert "edit files and run commands · permissions: Sandbox, runs without asking" in shown
    assert "OS sandbox: writes only in this folder · network on" in shown
    if sys.platform != "darwin":
        return  # Below, a sandbox that cannot start another one makes the self-check fail.
    nested = ["/usr/bin/sandbox-exec", "-p", "(version 1)(allow default)", *command]
    failed = subprocess.run(
        [*nested, "--json", "--continue", "--", "Another task"],
        env=env,
        cwd=project,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert failed.returncode != 0 and '"isolation_unavailable"' in failed.stderr, failed.stderr
    shown = _flat(_run(nested, env, project, "--continue", input="/status\n/quit\n").stdout)
    assert "Warning: Sandbox is not available: the sandbox failed its self-check (" in shown
    assert "). This session continues on Ask, with commands on this machine (no sandbox)." in shown
    assert "commands run on this machine, not sandboxed" in shown and SANDBOX_LINE not in shown
    assert (
        "permissions: Ask, asks before every change or command; “Yes, for this session” (s) allows the same action until exit"
        in shown
    )
    # The journal records it: the next resume, where the sandbox works, is on Ask too.
    shown = _flat(_run(command, env, project, "--continue", input="/status\n/quit\n").stdout)
    assert (
        "permissions: Ask, asks before every change or command; “Yes, for this session” (s) allows the same action until exit"
        in shown
    )
    assert SANDBOX_LINE not in shown


def test_json_runs_carry_the_warnings_a_session_opens_with(cli_environment):
    """B7-6 and B7-18: a program reading --json events gets what the terminal shows."""
    home, project, env, command, requests = cli_environment
    (project / ".gearfifth").mkdir()
    (project / ".gearfifth/config.toml").write_text('approval = "always"\n')
    (project / "AGENTS.md").write_text("Keep every rule.\n" * 3000)  # over 32 KiB
    cut = f"{project.resolve()}/AGENTS.md was cut to its first "
    ignored = "Project configuration was ignored because this folder is not trusted"
    rows = [
        json.loads(line)
        for line in _run(command, env, project, "--json", "Task").stdout.splitlines()
    ]
    warnings = [
        row["transient"]["message"]
        for row in rows
        if row.get("transient", {}).get("type") == "warning"
    ]
    assert ignored in warnings and any(text.startswith(cut) for text in warnings), warnings
    (line,) = [text for text in warnings if text.startswith(cut)]
    kept = int(line[len(cut) :].split(" ", 1)[0])
    assert 0 < kept < 32768 and "share limits.instructions_max_bytes (32768)" in line
    plain = _run(command, env, project, "Task")
    assert f"Warning: {ignored}" in plain.stderr and f"Warning: {cut}" in plain.stderr


# ------------------------------------------- --resume, --continue and --fork-session

NEEDS_AN_ID = (
    "Gear Fifth: --resume without an ID opens a list in a terminal; here give an ID, as in "
    "gearfifth --resume ID, or use --continue for the newest session."
)


def _refused(command, env, cwd, *args):
    result = subprocess.run(
        [*command, *args], env=env, cwd=cwd, input="", capture_output=True, text=True, timeout=10
    )
    assert result.returncode == 2, result.stdout + result.stderr
    return result


def _two_sessions(home, project):
    """Session A was active last; B started later but ended earlier."""
    older = _release_log(home, project, "20261101T100000Z-aaaaaaaa", 1_793_000_000_000, "Task A")
    newer = _release_log(home, project, "20261102T100000Z-bbbbbbbb", 1_793_090_000_000, "Task B")
    now = time.time()
    os.utime(newer, (now - 7200, now - 7200))
    os.utime(older, (now - 60, now - 60))
    return older.stem, newer.stem


@pytest.mark.parametrize("short", [False, True], ids=["long", "short"])
def test_continue_opens_the_newest_session_and_resume_id_the_one_it_names(cli_environment, short):
    home, project, env, command, requests = cli_environment
    newest, other = _two_sessions(home, project)
    cont, resume = ("-c", "-r") if short else ("--continue", "--resume")
    resumed = _run(command, env, project, cont, "--", "Next step")
    assert f"Resumed session {newest}" in resumed.stderr
    # A task may also follow --continue as the main command takes one.
    again = _run(command, env, project, cont, "Another step")
    assert f"Resumed session {newest}" in again.stderr
    named = _run(command, env, project, resume, other[:22], "--", "Step in B")
    assert f"Resumed session {other}" in named.stderr
    assert requests[-1]["messages"][-1]["content"].endswith("Step in B")
    # A session opened and left says how to come back to it, with the new form.
    left = _run(
        command,
        {**env, "GEARFIFTH_RESUME_PREFIX": '["gearfifth"]'},
        project,
        resume,
        other,
        input="/quit\n",
    )
    assert f"Saved. Continue with: gearfifth --resume {other}" in left.stdout + left.stderr


def test_fork_session_goes_with_resume_or_continue_and_copies_that_session(cli_environment):
    home, project, env, command, requests = cli_environment
    newest, other = _two_sessions(home, project)
    forked = _run(command, env, project, "--continue", "--fork-session", "--", "Forked task")
    assert f'Forked from session {newest} after task 1 ("Task A")' in forked.stderr
    named = _run(command, env, project, "-r", other, "--fork-session", "--after", "1", "--", "X")
    assert f'Forked from session {other} after task 1 ("Task B")' in named.stderr
    alone = _refused(command, env, project, "--fork-session", "--", "Task")
    assert alone.stderr == (
        "Gear Fifth: --fork-session copies a saved session into a new one; use it with "
        "--resume ID or --continue, as in: gearfifth --resume ID --fork-session\n"
    )
    after = _refused(command, env, project, "--continue", "--after", "1")
    assert after.stderr == "Gear Fifth: --after is only valid with --fork-session\n"
    both = _refused(command, env, project, "--resume", other, "--continue")
    assert both.stderr == "Gear Fifth: use --resume or --continue, not both\n"
    assert len(requests) == 2


def test_resume_without_an_id_needs_a_terminal_for_its_list(cli_environment):
    home, project, env, command, requests = cli_environment
    _two_sessions(home, project)
    for args in (["--resume"], ["-r", "--", "Task"]):
        assert _refused(command, env, project, *args).stderr == NEEDS_AN_ID + "\n"
    refused = _refused(command, env, project, "--resume", "--json", "--", "Task")
    message = json.loads(refused.stderr)["error"]["message"]
    assert message == NEEDS_AN_ID.removeprefix("Gear Fifth: ")
    assert not requests


@pytest.mark.parametrize(
    "words, now",
    [
        (["resume"], "gearfifth --continue"),
        (["resume", "20261101T1000"], "gearfifth --resume 20261101T1000"),
        (
            ["--mode", "plan", "resume", "20261101T1000", "--", "Next step"],
            "gearfifth --resume 20261101T1000 --mode plan -- 'Next step'",
        ),
        (["Fix the tests now", "resume"], "gearfifth --continue 'Fix the tests now'"),
        (["fork"], "gearfifth --continue --fork-session"),
        (
            ["fork", "20261101T1000", "--after", "1"],
            "gearfifth --resume 20261101T1000 --fork-session --after 1",
        ),
        (["resume", "--help"], "gearfifth --continue --help"),
    ],
)
def test_the_old_resume_and_fork_commands_say_what_to_type_now_and_run_nothing(
    cli_environment, words, now
):
    home, project, env, command, requests = cli_environment
    _two_sessions(home, project)
    before = sorted(path.read_bytes() for path in (home / ".gearfifth/sessions").iterdir())
    refused = _refused(command, env, project, *words)
    name = "fork" if "fork" in words else "resume"
    assert refused.stderr == f"Gear Fifth: gearfifth {name} is now {now}: run that instead.\n"
    assert not refused.stdout and not requests
    after = sorted(path.read_bytes() for path in (home / ".gearfifth/sessions").iterdir())
    assert after == before


def test_help_about_the_old_resume_and_fork_names_the_new_options(cli_environment):
    home, project, env, command, _ = cli_environment
    shown = _refused(command, env, project, "help", "resume").stderr
    assert shown == (
        "Gear Fifth: gearfifth resume is now gearfifth --resume [ID] (or --continue for the "
        "newest); gearfifth --help describes it.\n"
    )
    shown = _refused(command, env, project, "help", "fork").stderr
    assert shown == (
        "Gear Fifth: gearfifth fork is now gearfifth --resume ID --fork-session (or --continue "
        "--fork-session); gearfifth --help describes it.\n"
    )


@pytest.mark.parametrize(
    "args",
    [
        ["sessions", "--help"],
        ["export", "--help"],
        ["jobs", "--help"],
        ["models", "--help"],
        ["connect", "--help"],
        ["plugins", "--help"],
        ["help", "export"],
        ["--resume", "--help"],
        ["-r", "--help"],
        ["--continue", "--help"],
        ["-c", "--help"],
        ["--resume", "20261101T100000Z", "--fork-session", "--help"],
    ],
)
def test_help_needs_no_model(cli_environment, tmp_path, args):
    """Help is printed before anything is read: no model, no saved sessions needed."""
    _, project, env, command, _ = cli_environment
    fresh = tmp_path / "fresh-home"
    fresh.mkdir()
    shown = subprocess.run(
        [*command, *args],
        env={**env, "HOME": str(fresh)},
        cwd=project,
        input="",
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert shown.returncode == 0 and shown.stdout.startswith("usage: gearfifth"), shown.stderr
    assert "No model is set" not in shown.stdout + shown.stderr


@pytest.mark.parametrize("form", [["--continue"], ["--resume", "ID"], ["-c", "--fork-session"]])
def test_auto_and_strict_work_with_every_resume_form_as_on_a_new_session(cli_environment, form):
    home, project, env, command, _ = cli_environment
    newest, _other = _two_sessions(home, project)
    form = [newest if word == "ID" else word for word in form]
    shown = _flat(_run(command, env, project, *form, "--auto", input="/status\n/quit\n").stdout)
    assert AUTO_LINE in shown and ("Resumed session" in shown or "Forked" in shown)
    strict = _run(command, env, project, *form, "--strict", input="/status\n/quit\n").stdout
    statuses = [
        line for line in strict.splitlines() if line.startswith("edit files and run commands · ")
    ]
    assert statuses and all(line.endswith(" · strict") for line in statuses), strict


@pytest.mark.parametrize("form", [["--continue"], ["--resume", "ID"], ["-c", "--fork-session"]])
def test_sandbox_works_with_every_resume_form_as_on_a_new_session(cli_environment, form):
    from test_core_approval import isolation_reason

    home, project, env, command, _ = cli_environment
    reason = isolation_reason(project)
    if reason is not None:
        pytest.skip(f"OS command isolation is unavailable here: {reason}")
    newest, _other = _two_sessions(home, project)
    form = [newest if word == "ID" else word for word in form]
    shown = _flat(_run(command, env, project, *form, "--sandbox", input="/status\n/quit\n").stdout)
    assert SANDBOX_LINE in shown, shown
    assert "OS sandbox: writes only in this folder · network on" in shown


def test_slash_resume_in_plain_output_lists_the_sessions_and_opens_one_by_id(cli_environment):
    home, project, env, command, requests = cli_environment
    newest, other = _two_sessions(home, project)
    shown = _run(
        command,
        env,
        project,
        "--mode",
        "plan",
        "--continue",
        input=f"/resume\n/resume {other[:22]}\n/mode\n/quit\n",
    ).stdout
    # The list leaves out the session open here, and says how to open one.
    # The list leaves out the session open here, and says how to open one.
    listed = shown[shown.index(f"Resumed session {newest}") : shown.index("Open one with")]
    assert listed.splitlines()[1:] == [f"  {other}  Task B · " + listed.split(" · ")[-1].strip()]
    # The session chosen opens in place of this one, in its own saved mode: --mode
    # was for the session the run opened.
    after = shown[shown.index(f"Resumed session {other}") :]
    assert "Current mode: build" in after
    assert '"mode_changed"' not in (home / ".gearfifth/sessions" / f"{other}.jsonl").read_text()
    assert f"Saved. Continue with: gearfifth --resume {other}" in after
