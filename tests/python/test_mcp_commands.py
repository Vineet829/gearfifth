"""gearfifth mcp: setting up servers without editing TOML, checked as the loader checks."""

import asyncio
import json
import os
import signal
import stat
import subprocess
import sys
import time
import tomllib
from contextlib import contextmanager

import pytest

from gearfifth.config import load_config
from gearfifth.execution import default_backend
from gearfifth.mcp import McpTool
from gearfifth.mcp_commands import main, session_status
from gearfifth.policy import mcp_grant
from gearfifth.protocol import GearFifthError

EXISTING = """# My settings
model = "local/qwen"

[providers.local]
endpoint = "http://127.0.0.1:11434/v1"  # a local server
"""

SERVER = """import json, sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request: continue
    if request["method"] == "initialize":
        result = {"protocolVersion": "2025-11-25"}
    elif request["params"].get("cursor"):
        result = {"tools": [{"name": "third"}]}
    else:
        result = {"tools": [{"name": "first"}, {"name": "second"}], "nextCursor": "2"}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


@pytest.fixture
def home(tmp_path):
    folder = tmp_path / "home"
    (folder / ".gearfifth").mkdir(parents=True)
    (folder / ".gearfifth/config.toml").write_text(EXISTING)
    return folder


def config_text(home):
    return (home / ".gearfifth/config.toml").read_text()


def run(home, *words):
    return main(list(words), home=home)


def test_add_keeps_the_file_and_the_loader_reads_the_servers(home, tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("DOCS_TOKEN", "secret-value")
    monkeypatch.delenv("FILES_KEY", raising=False)
    command = ["npx", "-y", "@modelcontextprotocol/server-filesystem", "/data/my notes"]
    assert run(home, "add", "files", "--env", "FILES_KEY", "--", *command) == 0
    shown = capsys.readouterr().out
    assert "Added MCP server files to ~/.gearfifth/config.toml." in shown
    assert "Set FILES_KEY before you start Gear Fifth." in shown
    assert "gearfifth mcp test files" in shown
    url = "https://docs.example.com/mcp"
    assert run(home, "add", "docs", "--url", url, "--token-env", "DOCS_TOKEN") == 0
    text = config_text(home)
    assert text.startswith(EXISTING) and "secret-value" not in text
    path = home / ".gearfifth/config.toml"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    work = tmp_path / "work"
    work.mkdir()
    servers = load_config(work, home=home)["mcp_servers"]
    assert servers["files"] == {
        "command": "npx",
        "args": command[1:],
        "env": ["FILES_KEY"],
        "timeout_ms": 30_000,
    }
    assert servers["docs"] == {
        "url": url,
        "bearer_token_env": "DOCS_TOKEN",
        "args": [],
        "env": [],
        "timeout_ms": 30_000,
    }


@pytest.mark.parametrize(
    ("words", "message"),
    [
        (["add", "x"], "Give either -- COMMAND [ARGS ...]"),
        (["add", "x", "--url", "https://a.example/mcp", "--", "cmd"], "Give either"),
        (["add", "x", "--"], "Give the command that starts the server after --"),
        (["add", "x", "--token-env", "T", "--", "cmd"], "--token-env is for --url servers"),
        (["add", "x", "--url", "https://a.example/mcp", "--env", "T"], "--env is for servers"),
        (["add", "two words", "--", "cmd"], "Name the server with up to 64 letters"),
        (["add", "x", "--url", "http://remote.example/mcp"], "MCP URLs need HTTPS"),
        (["add", "x", "--env", "LOCAL_KEY", "--", "cmd"], "cannot use LOCAL_KEY"),
        (
            ["list", "extra"],
            "Use gearfifth mcp add, list, test NAME, remove NAME, login NAME or logout NAME",
        ),
        (["test", "--", "cmd"], "Only gearfifth mcp add takes a command after --"),
        (["remove", "nothing"], "No MCP server is named nothing"),
    ],
)
def test_refused_changes_explain_themselves_and_leave_the_file(home, capsys, words, message):
    (home / ".gearfifth/config.toml").write_text(EXISTING + 'api_key_env = "LOCAL_KEY"\n')
    before = config_text(home)
    assert run(home, *words) == 2
    assert message in capsys.readouterr().err
    assert config_text(home) == before


def test_a_name_is_added_once(home, capsys):
    assert run(home, "add", "files", "--", "cmd") == 0
    before = config_text(home)
    assert run(home, "add", "files", "--", "other") == 2
    assert "first run: gearfifth mcp remove files" in capsys.readouterr().err
    assert config_text(home) == before


def test_add_and_remove_refuse_forms_they_cannot_change_safely(home, capsys):
    inline = EXISTING.replace(
        "# My settings\n", '# My settings\nmcp_servers = { old = { command = "old" } }\n'
    )
    (home / ".gearfifth/config.toml").write_text(inline)
    assert run(home, "add", "new", "--", "cmd") == 2
    assert "add a [mcp_servers.new] table by hand" in capsys.readouterr().err
    assert run(home, "remove", "old") == 2
    assert "remove its settings from your configuration by hand" in capsys.readouterr().err
    assert config_text(home) == inline


def test_remove_takes_out_one_table_and_keeps_the_rest(home, capsys):
    text = (
        EXISTING
        + '\n[mcp_servers.first]\ncommand = "one"\n\n# The second server\n'
        + '[mcp_servers."second"]\ncommand = "two"\n\n# Limits follow\n[limits]\nmax_turns = 9\n'
    )
    (home / ".gearfifth/config.toml").write_text(text)
    assert run(home, "remove", "second") == 0
    assert "Removed MCP server second" in capsys.readouterr().out
    left = config_text(home)
    assert "two" not in left and "# Limits follow\n[limits]\nmax_turns = 9\n" in left
    assert tomllib.loads(left)["mcp_servers"] == {"first": {"command": "one"}}
    assert left.startswith(EXISTING)


def test_remove_keeps_a_server_the_browser_uses(home, capsys):
    text = EXISTING + '\n[browser]\nserver = "pages"\n\n[mcp_servers.pages]\ncommand = "b"\n'
    (home / ".gearfifth/config.toml").write_text(text)
    assert run(home, "remove", "pages") == 2
    assert "browser.server must also be configured in mcp_servers" in capsys.readouterr().err
    assert config_text(home) == text


def test_list_shows_servers_and_whether_their_variables_are_set(
    home, capsys, monkeypatch, tmp_path
):
    # The program a server starts is shown as the start finds it, on the PATH.
    tools = tmp_path / "bin"
    tools.mkdir()
    (tools / "npx").write_text("#!/bin/sh\n")
    (tools / "npx").chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:relative/bin")
    assert run(home, "list") == 0
    assert "No MCP servers are set up. Add one with:" in capsys.readouterr().out
    run(home, "add", "docs", "--url", "https://docs.example.com/mcp", "--token-env", "DOCS_T")
    run(home, "add", "files", "--", "npx", "-y", "server files")
    capsys.readouterr()
    monkeypatch.delenv("DOCS_T", raising=False)
    assert run(home) == 0
    assert capsys.readouterr().out.splitlines() == [
        "docs   http   https://docs.example.com/mcp",
        "       uses DOCS_T (not set here)",
        f"files  stdio  {tools}/npx -y 'server files'",
        "2 servers in ~/.gearfifth/config.toml. Check one with: gearfifth mcp test NAME",
    ]


def test_test_lists_every_page_of_tools_and_changes_nothing(home, tmp_path, capsys, monkeypatch):
    script = tmp_path / "server.py"
    script.write_text(SERVER)
    run(home, "add", "local", "--", sys.executable, str(script))
    before = config_text(home)
    capsys.readouterr()
    monkeypatch.chdir(tmp_path)
    assert run(home, "test", "local") == 0
    shown = capsys.readouterr().out.splitlines()
    assert shown[0] == f"Testing local: {sys.executable} {script}"
    assert shown[1].startswith("It answered in ") and shown[1].endswith("offers 3 tools:")
    assert shown[2] == "  first, second, third"
    assert config_text(home) == before


def test_test_reports_a_server_that_cannot_start(home, tmp_path, capsys, monkeypatch):
    run(home, "add", "gone", "--", "no-such-mcp-server")
    run(home, "add", "keyed", "--env", "KEYED_TOKEN", "--", "cmd")
    capsys.readouterr()
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("KEYED_TOKEN", raising=False)
    assert run(home, "test", "gone") == 1
    assert "MCP server gone could not start: no-such-mcp-server was not found" in (
        capsys.readouterr().err
    )
    assert run(home, "test", "keyed") == 2
    assert "MCP server keyed needs KEYED_TOKEN; set it in this shell" in capsys.readouterr().err


ISOLATION = f'\n[isolation]\nkind = "os"\nbackend = "{default_backend() or "seatbelt"}"\n'
ISOLATION += 'fs = "workspace_write"\nnetwork = false\n'


USE = "Sessions you start now can use it in Build mode; each call asks you first, also on Auto."


# Each call is asked on Ask and on Auto (policy.MCP_TOOL); [isolation] starts sessions in
# Sandbox mode, which asks nothing, so there only trusted tools run.
IN_SANDBOX = (
    "Sessions you start now begin on Sandbox ([isolation]), which asks nothing, so none "
    "of its tools run; on Ask or Auto (Shift-Tab) each call asks you first."
)


@pytest.mark.parametrize(
    ("first", "last", "said"),
    [
        ("", "", USE),
        ('approval = "auto"\n', "", USE),
        (
            'denied_tools = ["mcp"]\n',
            "",
            'denied_tools in your configuration includes "mcp", so sessions do not offer MCP '
            "tools; remove it from that list to use this server.",
        ),
        ("", ISOLATION, IN_SANDBOX),
        ('approval = "auto"\n', ISOLATION, IN_SANDBOX),
    ],
)
def test_test_says_whether_sessions_can_use_the_server(
    home, tmp_path, capsys, monkeypatch, first, last, said
):
    script = tmp_path / "server.py"
    script.write_text(SERVER)
    server = f"\n[mcp_servers.local]\ncommand = {json.dumps(sys.executable)}\n"
    server += f"args = [{json.dumps(str(script))}]\n"
    (home / ".gearfifth/config.toml").write_text(first + EXISTING + last + server)
    monkeypatch.chdir(tmp_path)
    assert run(home, "test", "local") == 0
    assert capsys.readouterr().out.splitlines()[-1] == said


@pytest.mark.parametrize("first", ["", 'approval = "auto"\n'])
async def test_a_session_names_the_configuration_that_turns_the_sandbox_on(home, tmp_path, first):
    """Outside a session, as gearfifth mcp test says it: leaving out --sandbox would not
    help; in a session, Ask or Auto run commands on this computer."""
    from gearfifth.tools.web import WebFetchTool

    workspace = tmp_path / "work"
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(first + EXISTING + ISOLATION)
    config = load_config(workspace, home=home)
    tool = McpTool({"docs": {"command": "/bin/cat"}}, env={})
    policy = type("Policy", (), {"denied_tools": set(), "enforcement": config["enforcement"]})
    context = {"workspace": workspace, "policy": policy, "config": config}
    context["isolation_after_ask"] = config["enforcement"]
    call = {"id": "c", "name": "mcp", "arguments": {"server": "docs", "operation": "list"}}
    # An MCP use is prepared; Sandbox mode's policy refuses what it would ask.
    grant = (await tool.prepare(call, context))["grant"]
    assert grant == mcp_grant("docs", "list", revision=tool.servers["docs"][3])
    shown = session_status(tool, "build", config["enforcement"], config["enforcement"], config)
    assert "Available in Build mode; Sandbox asks nothing, so only tools in" in shown
    web = WebFetchTool(workspace, config["enforcement"])
    fetch = {"id": "w", "name": "web_fetch", "arguments": {"url": "https://example.test/"}}
    with pytest.raises(GearFifthError) as caught:
        await web.prepare(fetch, context)
    assert caught.value.message == (
        "Web pages are off because your configuration runs commands in the OS sandbox with the "
        "network off ([isolation]); a session started with --sandbox off can read them"
    )
    # In a session, /ask and /auto lead to this computer, with its network.
    context["isolation_after_ask"] = {"kind": "host"}
    with pytest.raises(GearFifthError) as caught:
        await web.prepare(fetch, context)
    assert "switch to Ask or Auto (Shift-Tab, /ask or /auto)" in caught.value.message
    # The same sandbox from --sandbox: a new session without it can read them.
    (home / ".gearfifth/config.toml").write_text(EXISTING)
    context["config"] = load_config(workspace, {"isolation": config["enforcement"]}, home=home)
    context["isolation_after_ask"] = config["enforcement"]
    with pytest.raises(GearFifthError) as caught:
        await web.prepare(fetch, context)
    assert "start a new session without --sandbox" in caught.value.message


def test_a_linked_configuration_is_listed_and_tested_but_not_rewritten(
    home, tmp_path, capsys, monkeypatch
):
    """A configuration kept elsewhere and linked, as with dotfiles: sessions read it."""
    script = tmp_path / "server.py"
    script.write_text(SERVER)
    real = tmp_path / "dotfiles/gearfifth.toml"
    real.parent.mkdir()
    real.write_text(
        EXISTING
        + f"\n[mcp_servers.local]\ncommand = {json.dumps(sys.executable)}\n"
        + f"args = [{json.dumps(str(script))}]\n"
    )
    before = real.read_text()
    link = home / ".gearfifth/config.toml"
    link.unlink()
    link.symlink_to(real)
    monkeypatch.chdir(tmp_path)
    work = tmp_path / "work"
    work.mkdir()
    assert list(load_config(work, home=home)["mcp_servers"]) == ["local"]
    assert run(home, "list") == 0
    assert capsys.readouterr().out.splitlines()[-1] == (
        "1 server in ~/.gearfifth/config.toml. Check one with: gearfifth mcp test NAME"
    )
    assert run(home, "test", "local") == 0
    assert "offers 3 tools:" in capsys.readouterr().out
    assert run(home, "add", "files", "--", "cmd") == 2
    assert capsys.readouterr().err == (
        "Gear Fifth: ~/.gearfifth/config.toml is a symbolic link, so Gear Fifth does not "
        "rewrite it. Add a [mcp_servers.files] table to the file it points to by hand; "
        "https://github.com/Vineet829/gearfifth/blob/main/docs/MCP.md shows the settings\n"
    )
    assert run(home, "remove", "local") == 2
    assert "Remove the [mcp_servers.local] table from the file it points to by hand" in (
        capsys.readouterr().err
    )
    assert link.is_symlink() and real.read_text() == before


needs_permissions = pytest.mark.skipif(
    os.geteuid() == 0, reason="file permissions do not limit root"
)


@needs_permissions
@pytest.mark.parametrize(("protected", "mode"), [("file", 0o400), ("folder", 0o500)])
def test_add_and_remove_leave_a_read_only_configuration_as_it_is(home, capsys, protected, mode):
    path = home / ".gearfifth/config.toml"
    path.write_text(EXISTING + '\n[mcp_servers.old]\ncommand = "old"\n')
    before = path.read_text()
    target = path if protected == "file" else path.parent
    target.chmod(mode)
    try:
        for words in (["add", "new", "--", "cmd"], ["remove", "old"]):
            assert run(home, *words) == 2
            assert capsys.readouterr().err == (
                f"Gear Fifth: {target} is read-only, so Gear Fifth leaves it unchanged; "
                "make it writable (chmod u+w) and try again\n"
            )
            assert stat.S_IMODE(target.stat().st_mode) == mode
        assert path.read_text() == before
        assert [item.name for item in path.parent.iterdir()] == ["config.toml"]
    finally:
        target.chmod(0o600 if protected == "file" else 0o700)


@needs_permissions
def test_a_file_that_cannot_be_read_or_written_is_named_without_a_traceback(home, capsys):
    path = home / ".gearfifth/config.toml"
    path.chmod(0)
    try:
        # The session rule for the user's configuration (B7-10): one plain line that
        # names the file, a configuration error as at the start of a session.
        assert run(home, "list") == 2
        assert capsys.readouterr().err == f"Gear Fifth: Cannot read {path}: permission denied\n"
    finally:
        path.chmod(0o600)
    fresh = home.parent / "fresh"
    fresh.mkdir(mode=0o500)
    try:
        assert run(fresh, "add", "files", "--", "cmd") == 1
        assert capsys.readouterr().err == (
            f"Gear Fifth: [Errno 13] Permission denied: '{fresh / '.gearfifth'}'\n"
        )
    finally:
        fresh.chmod(0o700)


@pytest.mark.parametrize(
    "words",
    [
        ["--", "/bin/cat", "/data/caf\udce9.txt"],
        ["--url", "https://docs.example.com/caf\udce9"],
        ["--env", "CAF\udce9", "--", "/bin/cat"],
    ],
)
def test_an_argument_that_is_not_utf8_is_named_and_nothing_is_written(home, capsys, words):
    """Bytes that are not UTF-8, such as a Latin-1 file name, arrive as surrogates."""
    before = config_text(home)
    assert run(home, "add", "latin", *words) == 2
    shown = next(word for word in words if "\udce9" in word).replace("\udce9", "\\xe9")
    assert capsys.readouterr().err == (
        f"Gear Fifth: The argument {shown} is not valid UTF-8, and config.toml can only hold "
        "UTF-8 text; use a name or path that is valid UTF-8\n"
    )
    assert config_text(home) == before


SLOW_START = """import os, sys, time
with open(sys.argv[1], "w") as out:
    out.write(str(os.getpid()))
time.sleep(60)
"""


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


@contextmanager
def mcp_test_of_a_slow_server(home, tmp_path, ignored=()):
    """``gearfifth mcp test`` while its server is still starting: the process and the
    server's PID. After the block, the server must have stopped."""
    script, recorded = tmp_path / "slow.py", tmp_path / "server.pid"
    script.write_text(SLOW_START)
    assert run(home, "add", "late", "--", sys.executable, str(script), str(recorded)) == 0
    environment = {"HOME": str(home), "PATH": "/usr/bin:/bin", "TERM": "dumb"}

    def default_signals():
        # A run started under nohup or in the background hands its children these
        # signals ignored; the tested process starts as from a terminal, with none but
        # those the test names.
        for each in (signal.SIGINT, signal.SIGQUIT, signal.SIGHUP, signal.SIGTERM):
            signal.signal(each, signal.SIG_IGN if each in ignored else signal.SIG_DFL)

    process = subprocess.Popen(
        [sys.executable, "-m", "gearfifth", "mcp", "test", "late"],
        cwd=tmp_path,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
        preexec_fn=default_signals,
    )
    server = None
    try:
        deadline = time.monotonic() + 20
        while not (recorded.exists() and recorded.read_text()):
            assert time.monotonic() < deadline and process.poll() is None
            time.sleep(0.05)
        server = int(recorded.read_text())
        yield process, server
        deadline = time.monotonic() + 5
        while alive(server) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not alive(server)
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        process.stdout.close()
        process.stderr.close()
        if server is not None and alive(server):
            os.kill(server, signal.SIGKILL)


@pytest.mark.parametrize(
    ("number", "status"), [(signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129)]
)
def test_a_stopped_test_stops_the_server_it_started(home, tmp_path, number, status):
    """Ctrl-C, SIGTERM and SIGHUP (a closed terminal) while the server is still starting."""
    with mcp_test_of_a_slow_server(home, tmp_path) as (process, server):
        process.send_signal(number)
        assert process.wait(timeout=20) == status


def test_a_test_started_under_nohup_goes_on_after_a_hang_up(home, tmp_path):
    """nohup starts it with SIGHUP ignored, so that it goes on when the terminal closes."""
    with mcp_test_of_a_slow_server(home, tmp_path, ignored={signal.SIGHUP}) as (process, server):
        process.send_signal(signal.SIGHUP)
        # It still runs a second later, and SIGTERM then ends it; a hang-up that had
        # stopped it would end it with 129.
        with pytest.raises(subprocess.TimeoutExpired):
            process.wait(timeout=1)
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=20) == 143


def test_help_names_every_action(home, capsys):
    assert run(home, "--help") == 0
    shown = capsys.readouterr().out
    for action in ("add NAME", "--url URL", "--token-env", "--env VARIABLE", "list", "test NAME"):
        assert action in shown
    assert "remove NAME" in shown


def test_session_status_shows_each_server_and_what_to_do(tmp_path):
    assert session_status(None, "build", None).startswith(
        "No MCP servers are set up. Add one in a terminal with:\n  gearfifth mcp add NAME --"
    )
    tool = McpTool(
        {
            "files": {"command": "npx", "args": ["-y", "server"]},
            "docs": {"url": "https://docs.example.com/mcp", "bearer_token_env": "DOCS_T"},
        },
        env={},
    )
    shown = session_status(tool, "build", {"kind": "host"}).splitlines()
    assert shown == [
        "docs: https://docs.example.com/mcp · needs DOCS_T set before Gear Fifth starts",
        "files: npx -y server (not found on its PATH) · not started yet",
        "Available in Build mode; each call asks you first, also on Auto.",
        "Add another in a terminal with gearfifth mcp add; see gearfifth help mcp.",
    ]
    assert "Unavailable in Plan mode; /mode build switches to Build mode." in (
        session_status(tool, "plan", {"kind": "host"})
    )
    assert "Unavailable in TDD mode;" in session_status(tool, "tdd", {"kind": "host"})
    # The sandbox, and Auto, change nothing: each call is asked in every one.
    sandbox = {"kind": "os", "fs": "workspace_write"}
    assert session_status(tool, "build", sandbox) == "\n".join(shown)
    assert session_status(tool, "build", sandbox, {"kind": "host"}) == "\n".join(shown)


async def test_session_status_shows_a_running_server(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(SERVER)
    tool = McpTool({"local": {"command": sys.executable, "args": [str(script)]}}, env={})
    context = {"workspace": tmp_path, "limits": {}, "cancel": asyncio.Event()}
    call = {"id": "c", "name": "mcp", "arguments": {"server": "local", "operation": "list"}}
    try:
        await tool.execute(await tool.prepare(call, context), context)
        assert "local: " in session_status(tool, "build", None)
        assert "· connected" in session_status(tool, "build", None)
    finally:
        await tool.close()


def test_every_list_of_commands_names_the_mcp_words_the_same_way():
    from prompt_toolkit.document import Document

    from gearfifth.cli_arguments import MCP_ACTIONS, USAGE, command_help
    from gearfifth.commands import COMMANDS, help_text
    from gearfifth.terminal import CommandCompleter, not_now, switch_command

    assert set(MCP_ACTIONS) == {"add", "list", "test", "remove", "login", "logout", "help"}
    assert USAGE["mcp"] == "gearfifth mcp add|list|test|remove|login|logout ..."
    shown = command_help("mcp")
    for line in ("  login NAME", "  logout NAME", "  remove NAME", "  test NAME"):
        assert line in shown, line
    assert "add, list, test, remove or sign in to MCP servers" in command_help(None)
    session_help = help_text(keys=False, working_hint=False)
    assert "/mcp [login NAME | prompts [SERVER]]" in session_help
    assert COMMANDS["/mcp"] == "MCP servers: connect, sign in, prompts, allow, add"
    offered = {
        item.text: item.display_meta_text
        for item in CommandCompleter().get_completions(Document("/mcp "), None)
    }
    assert offered == {"login": "Sign in to a server", "prompts": "Run a server's prompt"}
    for words in ("/mcp login docs", "/mcp prompts"):
        assert switch_command(words)
        name = " ".join(words.split()[:2])
        assert not_now(words, "") == (
            f"{name} cannot be used now: a task is running; use it when the task ends."
        )


def test_roots_is_a_setting_of_the_users_servers_and_off_by_default(tmp_path):
    from gearfifth.config import check_user_config
    from gearfifth.mcp_commands import _add_server

    path = tmp_path / "config.toml"
    settings = check_user_config('[mcp_servers.files]\ncommand = "server"\nroots = true\n', path)
    assert settings["mcp_servers"]["files"]["roots"] is True
    with pytest.raises(GearFifthError, match="roots must be true or false"):
        check_user_config('[mcp_servers.files]\ncommand = "server"\nroots = "yes"\n', path)
    # The README's example adds no roots: the server keeps the folder it names.
    _, server = _add_server(
        ["files"], ["npx", "-y", "@modelcontextprotocol/server-filesystem", "~/notes"]
    )
    assert "roots" not in server


@pytest.mark.parametrize("state", ["dangling", "unreadable", "folder"])
def test_a_configuration_that_cannot_be_read_is_named_not_taken_for_none(
    home, tmp_path, capsys, state
):
    """Only a missing file means no servers, as for every session (B7-2)."""
    path = home / ".gearfifth/config.toml"
    path.unlink()
    if state == "dangling":
        path.symlink_to(tmp_path / "moved-away.toml")
    elif state == "unreadable":
        if os.geteuid() == 0:
            pytest.skip("file permissions do not limit root")
        path.write_text(EXISTING)
        path.chmod(0)
    else:
        path.mkdir()
    try:
        assert run(home, "list") != 0
    finally:
        if state == "unreadable":
            path.chmod(0o600)
    shown = capsys.readouterr()
    assert "No MCP servers are set up" not in shown.out + shown.err
    assert str(path) in shown.err and "Traceback" not in shown.err
