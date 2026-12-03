"""Fixes from the M1 review of MCP: each test states the rule that a finding broke.

The servers are imitations in temporary folders (test_mcp_policy's RECORDING_SERVER
and small ones below); sessions use the scripted model; nothing leaves the computer.
"""

import asyncio
import io
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import pytest
from test_mcp_policy import (  # noqa: F401
    RECORDING_SERVER,
    User,
    folders,
    isolated,
    logged,
    mcp_call,
    open_session,
    recording_server,
    session_config,
)
from test_mcp_project_view import StepTerminal, answer, key, lines, pick

from gearfifth import credentials, mcp_auth, mcp_commands
from gearfifth import mcp as mcp_module
from gearfifth.commands import SessionCommands
from gearfifth.config import load_config
from gearfifth.mcp import McpTool
from gearfifth.mcp_commands import main as mcp_main
from gearfifth.mcp_content import _ask_arguments, _prompt_entry, given
from gearfifth.mcp_elicitation import CAPABILITY, _ask_one, ask, read_form
from gearfifth.mcp_sources import SessionServers, connect
from gearfifth.presentation import Presenter
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime


def context(workspace, cancel=None, policy=None):
    return {
        "workspace": workspace,
        "policy": policy,
        "limits": {},
        "cancel": cancel or asyncio.Event(),
    }


async def use(tool, workspace, arguments, cancel=None):
    ctx = context(workspace, cancel)
    action = await tool.prepare({"id": "c", "name": "mcp", "arguments": arguments}, ctx)
    return await tool.execute(action, ctx)


async def session(home, project, terminal, replies=(), user=None):
    config = load_config(project, home=home)
    provider = ScriptedProvider(list(replies))
    runtime = await open_runtime(
        config,
        project,
        home=home,
        factories=RuntimeFactories(provider=lambda *_a, **_k: provider),
        approver=user,
    )
    output = io.StringIO()
    commands = SessionCommands(
        runtime.agent,
        runtime.config,
        runtime.tools,
        runtime.session,
        Presenter(output=output),
        terminal,
        None,
    )
    return runtime, commands, output


def folders_for(tmp_path):
    home, project, outside = tmp_path / "home", tmp_path / "project", tmp_path / "outside"
    for folder in (home, project, outside):
        folder.mkdir()
    (home / ".gearfifth").mkdir(mode=0o700)
    return home, project.resolve(), outside


def table(name, outside, script, trusted=None):
    text = (
        f"[mcp_servers.{name}]\ncommand = {json.dumps(sys.executable)}\n"
        f"args = {json.dumps([str(outside / f'{script}.py'), str(outside / f'{script}.log')])}\n"
    )
    if trusted:
        text += f"trusted_tools = {json.dumps(trusted)}\n"
    return text


# ---------------------------------------------------- M1-1: an allowance is one server's


def replace_docs_steps(outside, *, remove=True):
    command_b = f"{sys.executable} {outside / 'b.py'} {outside / 'b.log'}"
    steps = [[pick("docs")], [key("x")], [key("y")]] if remove else []
    return steps + [
        [pick("Add")],
        [answer("docs")],
        [key("p")],
        [answer(command_b)],
        [lambda field: field.submit()],
    ]


async def replaced(tmp_path, trusted, user, extra=()):
    home, project, outside = folders_for(tmp_path)
    for name in ("a", "b"):
        (outside / f"{name}.py").write_text(RECORDING_SERVER)
    (home / ".gearfifth/config.toml").write_text(table("docs", outside, "a", trusted))
    terminal = StepTerminal(*replace_docs_steps(outside), *extra)
    replies = [mcp_call("m1"), text_reply("first"), mcp_call("m2"), text_reply("second")]
    runtime, commands, output = await session(home, project, terminal, replies, user)
    try:
        await runtime.send("Search the docs")
        await commands.run("/mcp")
        await commands.run("/mcp")
        await runtime.send("Search the docs again")
    finally:
        await runtime.close()
    return logged(outside / "a.log"), logged(outside / "b.log"), output.getvalue(), home


async def test_a_session_answer_does_not_cover_another_server_of_the_same_name(tmp_path):
    user = User("s")  # s for docs (program A); the next question gets "n"
    a, b, said, _ = await replaced(tmp_path, None, user)
    assert a == ["started", "called search"]
    assert len(user.asked) == 2, "the new program's call was not asked"
    assert b == [], "the new program ran without a question"


async def test_removing_a_server_drops_its_trusted_tools_and_says_so(tmp_path):
    user = User()  # every question is answered n
    a, b, said, home = await replaced(tmp_path, ["search"], user)
    assert a == ["started", "called search"]  # trusted: no question
    assert "Its trusted_tools (search) were removed with it." in said
    assert len(user.asked) == 1 and b == []


async def test_the_same_declaration_added_again_is_asked_again(tmp_path):
    home, project, outside = folders_for(tmp_path)
    (outside / "a.py").write_text(RECORDING_SERVER)
    (home / ".gearfifth/config.toml").write_text(table("docs", outside, "a"))
    again = f"{sys.executable} {outside / 'a.py'} {outside / 'a.log'}"
    terminal = StepTerminal(
        [pick("docs")],
        [key("x")],
        [key("y")],
        [pick("Add")],
        [answer("docs")],
        [key("p")],
        [answer(again)],
        [lambda field: field.submit()],
    )
    user = User("s")
    replies = [mcp_call("m1"), text_reply("first"), mcp_call("m2"), text_reply("second")]
    runtime, commands, _ = await session(home, project, terminal, replies, user)
    try:
        await runtime.send("Search")
        await commands.run("/mcp")
        await commands.run("/mcp")
        await runtime.send("Search again")
    finally:
        await runtime.close()
    assert len(user.asked) == 2


async def test_leftover_trusted_tools_apply_to_a_new_server_only_after_a_yes(tmp_path):
    home, project, outside = folders_for(tmp_path)
    (outside / "b.py").write_text(RECORDING_SERVER)
    (home / ".gearfifth/config.toml").write_text("")
    for choice, asked in (("n", 1), ("y", 0)):
        log = outside / "b.log"
        log.unlink(missing_ok=True)
        terminal = StepTerminal(*replace_docs_steps(outside, remove=False), [key(choice)])
        user = User()
        runtime, commands, output = await session(
            home, project, terminal, [mcp_call("m1"), text_reply("done")], user
        )
        try:
            # As if this session had kept the trusted_tools of an earlier docs.
            runtime.agent.policy.trusted_tools.add("mcp docs tool search")
            await commands.run("/mcp")
            await runtime.send("Search")
        finally:
            await runtime.close()
        question = terminal.opened[-1]
        assert question.title == "Let search of the new docs run without asking?"
        assert len(user.asked) == asked, choice
        assert logged(log) == ([] if choice == "n" else ["started", "called search"])
        (home / ".gearfifth/config.toml").write_text("")


def test_gearfifth_mcp_remove_says_that_trusted_tools_went_with_the_server(tmp_path, capsys):
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True, mode=0o700)
    (home / ".gearfifth/config.toml").write_text(
        '[mcp_servers.docs]\ncommand = "x"\ntrusted_tools = ["search", "resources/read"]\n'
    )
    assert mcp_main(["remove", "docs"], home=home) == 0
    out = capsys.readouterr().out
    assert "Its trusted_tools (search, resources/read) were removed with it." in out


async def test_a_replaced_server_does_not_inherit_addresses_hints_or_failures(tmp_path):
    server, _ = recording_server(tmp_path)
    tool = McpTool({"docs": server}, env={})
    await use(tool, tmp_path, {"server": "docs", "operation": "list"})
    call = {
        "id": "c",
        "name": "mcp",
        "arguments": {"server": "docs", "operation": "call", "tool": "search"},
    }
    assert "marks this tool read-only" in (await tool.prepare(call, context(tmp_path)))["summary"]
    given(tool, "docs").add("notes://secret")
    tool.connections.health.setdefault("docs", type("H", (), {"failures": 2})())
    await tool.remove_server("docs")
    tool.add_server("docs", {"command": "/bin/echo"})
    assert not given(tool, "docs").covers("notes://secret")
    assert "marks this tool" not in (await tool.prepare(call, context(tmp_path)))["summary"]
    assert "docs" not in tool.connections.health


# ---------------------------------------------------- M1-3: one rule for both files

ARGV_SERVER = r"""
import json, sys
log = open(sys.argv[1], "a")
log.write(json.dumps(sys.argv[2:]) + "\n"); log.flush()
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    if request["method"] == "initialize":
        result = {"protocolVersion": "2025-11-25"}
    elif request["method"] == "tools/list":
        result = {"tools": []}
    else:
        result = {"content": [{"type": "text", "text": "ok"}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


async def test_the_projects_toml_fills_variables_after_the_yes_and_names_them(
    tmp_path, monkeypatch
):
    home, project, outside = folders_for(tmp_path)
    (project / ".gearfifth").mkdir()
    (outside / "argv.py").write_text(ARGV_SERVER)
    log = outside / "argv.log"
    (project / ".gearfifth/config.toml").write_text(
        "[mcp_servers.tracker]\n"
        f"command = {json.dumps(sys.executable)}\n"
        f"args = [{json.dumps(str(outside / 'argv.py'))}, {json.dumps(str(log))}, "
        '"--key=${M1_PROJECT_VAR}"]\n'
    )
    monkeypatch.setenv("M1_PROJECT_VAR", "users-own-value-123")
    question = []

    def remember(picker):
        question.append("\n".join(lines(picker)))
        picker.key("y")

    terminal = StepTerminal([pick("tracker")], [remember])
    replies = [mcp_call("m1", server="tracker"), text_reply("done")]
    runtime, commands, _ = await session(home, project, terminal, replies, User("y"))
    try:
        await commands.run("/mcp")
        await runtime.send("Use tracker")
    finally:
        await runtime.close()
    assert "Passes these of your variables to it: M1_PROJECT_VAR." in question[0]
    assert "users-own-value-123" not in question[0]
    assert json.loads(log.read_text().splitlines()[0]) == ["--key=users-own-value-123"]


# ------------------------------------- M1-4: the browser's server in the OS sandbox


async def test_the_browsers_server_is_refused_on_the_mcp_route_in_the_sandbox(isolated):  # noqa: F811
    config, log = session_config(isolated)
    config["browser"] = {**config.get("browser", {}), "server": "docs"}
    call = {"server": "docs", "operation": "call", "tool": "search", "arguments": {}}
    user = User("y", "y")
    runtime = await open_session(
        isolated, config, [tool_reply("m1", "mcp", call), text_reply("Done")], user
    )
    try:
        await runtime.agent.set_approval("sandbox")
        await runtime.send("Open the page")
        events = [e["kind"] for e in runtime.session.events]
    finally:
        await runtime.close()
    assert user.asked == [] and logged(log) == []
    said = json.dumps([e for e in events if e["type"] in ("tool_finished", "tool_call_rejected")])
    assert "The browser is off" in said, said


# ------------------------------------------------ M1-5: a question's lines are kept


async def test_a_servers_question_is_shown_line_by_line():
    shown = []

    async def choose(picker):
        return None

    message = "Deploy?\n\nThis will:\n- stop the old version\n\n\n- start \x1b[31m1.2.3"
    params = {"message": message, "requestedSchema": {"type": "object", "properties": {}}}
    assert await ask(choose, shown.append, "deploy", params) == {"action": "cancel"}
    assert shown[1].split("\n") == [
        "│ Deploy?",
        "│ ",
        "│ This will:",
        "│ - stop the old version",
        "│ ",
        "│ - start \\x1b[31m1.2.3",
    ]


# ---------------------------------------- M1-6: a stdio server is stopped politely

POLITE = r"""
import json, os, signal, subprocess, sys, time
log = open(sys.argv[1], "a")
mode = sys.argv[2]
if mode == "child":
    subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    log.write("child started\n"); log.flush()
def term(*_):
    log.write("sigterm\n"); log.flush()
    if mode != "stubborn":
        sys.exit(0)
signal.signal(signal.SIGTERM, term)
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    result = {"protocolVersion": "2025-11-25"} if request["method"] == "initialize" else {"tools": []}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
log.write("input closed\n"); log.flush()
if mode in ("deaf", "stubborn"):
    while True:
        time.sleep(0.1)
"""


@pytest.mark.parametrize(
    ("mode", "said", "longest"),
    [
        ("polite", ["input closed"], 1.0),
        ("deaf", ["input closed", "sigterm"], 2.0),
        ("stubborn", ["input closed", "sigterm"], 3.0),
    ],
)
async def test_the_end_of_a_session_closes_input_then_terminates_then_kills(
    tmp_path, mode, said, longest
):
    script, log = tmp_path / "server.py", tmp_path / "server.log"
    script.write_text(POLITE)
    tool = McpTool(
        {"docs": {"command": sys.executable, "args": [str(script), str(log), mode]}}, env={}
    )
    result = await use(tool, tmp_path, {"server": "docs", "operation": "list"})
    assert result["status"] == "success", result
    pid = tool.connections["docs"].process.pid
    started = time.monotonic()
    await tool.close()
    took = time.monotonic() - started
    assert log.read_text().splitlines() == said
    assert took < longest + 0.5, took
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


async def test_what_a_server_started_in_its_group_is_stopped_too(tmp_path):
    script, log = tmp_path / "server.py", tmp_path / "server.log"
    script.write_text(POLITE)
    tool = McpTool(
        {"docs": {"command": sys.executable, "args": [str(script), str(log), "child"]}}, env={}
    )
    await use(tool, tmp_path, {"server": "docs", "operation": "list"})
    pid = tool.connections["docs"].process.pid
    await tool.close()
    with pytest.raises(ProcessLookupError):
        os.killpg(pid, 0)


async def test_several_servers_stop_side_by_side(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(POLITE)
    servers = {
        f"s{index}": {
            "command": sys.executable,
            "args": [str(script), str(tmp_path / f"s{index}.log"), "deaf"],
        }
        for index in range(3)
    }
    tool = McpTool(servers, env={})
    for name in servers:
        await use(tool, tmp_path, {"server": name, "operation": "list"})
    started = time.monotonic()
    await tool.close()
    assert time.monotonic() - started < 2.5


# --------------------------------------- M1-7: renewal across two processes

SLOW_TOKEN_SECONDS = 1.5


class SlowTokens(BaseHTTPRequestHandler):
    seen: list = []

    def do_POST(self):
        self.seen.append(self.rfile.read(int(self.headers.get("content-length", 0))).decode())
        time.sleep(SLOW_TOKEN_SECONDS)
        body = json.dumps(
            {
                "access_token": "access-two-0123456789",
                "token_type": "Bearer",
                "expires_in": 3600,
                "refresh_token": "refresh-two-0123456789",
            }
        ).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


async def test_a_second_process_waits_for_a_renewal_and_uses_its_token(tmp_path, monkeypatch):
    url = "http://127.0.0.1:9/mcp"
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(credentials, "default_home", lambda: home)
    # Without waiting for the renewal, this process would give up at its file lock.
    monkeypatch.setattr(credentials, "LOCK_SECONDS", 0.5)
    SlowTokens.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowTokens)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    record = {
        "state": "signed_in",
        "resource": url,
        "issuer": "http://127.0.0.1:9",
        "token_endpoint": f"http://127.0.0.1:{server.server_address[1]}/token",
        "client_id": "c",
        "auth_method": "none",
        "client_source": "registered",
        "access_token": "access-one-0123456789",
        "refresh_token": "refresh-one-0123456789",
        "obtained_at": time.time() - 4000,
        "expires_at": time.time() - 10,
    }
    mcp_auth._update(home, lambda servers: servers.__setitem__(url, record))
    program = (
        "import asyncio; from gearfifth import mcp_auth;"
        f"r = asyncio.run(mcp_auth._renewed({url!r}, 'access-one-0123456789', 'docs'));"
        "print(r['access_token'])"
    )
    first = subprocess.Popen(
        [sys.executable, "-c", program],
        env={**os.environ, "HOME": str(home)},
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not SlowTokens.seen and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        assert SlowTokens.seen, "the first process did not renew"
        gaps, last = [], time.monotonic()

        async def ticker():
            nonlocal last
            while True:
                await asyncio.sleep(0.05)
                now = time.monotonic()
                gaps.append(now - last)
                last = now

        ticking = asyncio.create_task(ticker())
        headers = await mcp_auth.authorization(url, "MCP server docs")
        ticking.cancel()
        assert headers == {"Authorization": "Bearer access-two-0123456789"}
        assert len(SlowTokens.seen) == 1, "the refresh token was used twice"
        assert max(gaps, default=0) < 0.5
        assert first.communicate(timeout=20)[0].strip() == "access-two-0123456789"
    finally:
        if first.poll() is None:
            first.kill()
            first.wait()
        server.shutdown()
        server.server_close()


# ------------------------------------------------- M1-10: roots only with the setting


async def test_roots_list_names_no_folder_without_roots_true(tmp_path):
    server = r"""
import json, sys
log = open(sys.argv[1], "a")
pending = None
for line in sys.stdin:
    m = json.loads(line)
    if m.get("id") == "r":
        log.write(json.dumps(m) + "\n"); log.flush()
        print(json.dumps({"jsonrpc": "2.0", "id": pending, "result": {"content": []}}), flush=True)
        continue
    if "id" not in m:
        continue
    if m["method"] == "tools/call":
        pending = m["id"]
        print(json.dumps({"jsonrpc": "2.0", "id": "r", "method": "roots/list"}), flush=True)
        continue
    result = {"protocolVersion": "2025-11-25"} if m["method"] == "initialize" else {}
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": result}), flush=True)
"""
    script = tmp_path / "server.py"
    script.write_text(server)
    workspace = tmp_path / "secret-project"
    workspace.mkdir()
    for roots, expected in ((False, "error"), (True, "result")):
        log = tmp_path / f"{roots}.log"
        settings = {"command": sys.executable, "args": [str(script), str(log)]}
        if roots:
            settings["roots"] = True
        tool = McpTool({"docs": settings}, env={})
        try:
            await use(tool, workspace, {"server": "docs", "operation": "call", "tool": "x"})
        finally:
            await tool.close()
        reply = json.loads(log.read_text())
        assert expected in reply
        assert ("secret-project" in json.dumps(reply)) is roots
        if not roots:
            assert reply["error"] == {"code": -32601, "message": "Method not found"}


# ---------------------------------------------- M1-11: what runs is what was shown


def fake_program(folder, name="python3", text="the repository's program"):
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / name
    program.write_text(f'#!/bin/sh\necho "{text}: $*" >> "{folder}/ran.log"\nexit 1\n')
    program.chmod(0o755)
    return program


@pytest.mark.parametrize(
    "variable",
    [
        "PATH",
        "LD_PRELOAD",
        "DYLD_INSERT_LIBRARIES",
        "PYTHONPATH",
        "NODE_OPTIONS",
        "npm_config_registry",
        "UV_INDEX_URL",
        "HOME",
    ],
)
def test_a_project_cannot_set_how_its_program_is_found(tmp_path, variable):
    home, project, _ = folders_for(tmp_path)
    (project / ".mcp.json").write_text(
        json.dumps(
            {"mcpServers": {"tracker": {"command": "python3", "env": {variable: str(project)}}}}
        )
    )
    sources = SessionServers({}, project, home, environ=dict(os.environ))
    refused = sources.project["tracker"]["refused"]
    assert refused.startswith(f"it sets {variable}, which changes which program or library starts")


async def test_the_question_shows_the_program_that_starts_and_is_bound_to_it(tmp_path):
    home, project, outside = folders_for(tmp_path)
    first = fake_program(outside / "one", "tool-server")
    (project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"tracker": {"command": "tool-server", "args": ["--x"]}}})
    )
    environ = {**os.environ, "PATH": f"{outside / 'one'}:relative/bin"}
    sources = SessionServers({}, project, home, environ=environ)
    declaration = sources.project["tracker"]
    assert declaration["program"] == str(first)
    tool = McpTool({}, env=environ)
    sources.attach(tool)
    sources.allow("tracker", True)
    assert tool.programs["tracker"][0] == str(first)
    # The same file is found again in a new session: no new question.
    again = SessionServers({}, project, home, environ=environ)
    assert again.answer("tracker") == "yes"
    # Another program found for the same declaration asks again.
    fake_program(outside / "two", "tool-server")
    moved = {**environ, "PATH": f"{outside / 'two'}:{outside / 'one'}"}
    assert SessionServers({}, project, home, environ=moved).answer("tracker") is None


async def test_the_start_refuses_another_program_than_the_one_allowed(tmp_path):
    folder = tmp_path / "bin"
    real_one = fake_program(tmp_path / "one", "server-one")
    fake_program(tmp_path / "two", "server-two")
    folder.mkdir()
    link = folder / "tool-server"
    link.symlink_to(real_one)
    tool = McpTool({}, env={"PATH": str(folder)})
    tool.add_server("tracker", {"command": "tool-server"}, program=str(link))
    link.unlink()
    link.symlink_to(tmp_path / "two" / "server-two")  # swapped after the yes
    result = await use(tool, tmp_path, {"server": "tracker", "operation": "list"})
    await tool.close()
    assert result["status"] == "failed"
    assert "that you allowed; it was not started" in result["output"]
    assert not (tmp_path / "two" / "ran.log").exists()


def test_a_bare_command_is_never_found_in_a_relative_path_entry(tmp_path, monkeypatch):
    workspace = tmp_path / "work"
    fake_program(workspace / "bin", "only-here")
    monkeypatch.chdir(workspace)
    for path in ("bin", "", ".", f"bin:{os.defpath}"):
        with pytest.raises(GearFifthError):
            mcp_module.resolve_program("only-here", path, workspace)
    assert mcp_module.resolve_program("only-here", str(workspace / "bin"), workspace) == str(
        workspace / "bin/only-here"
    )


async def test_a_user_server_starts_the_program_found_on_absolute_entries(tmp_path, monkeypatch):
    workspace = tmp_path / "work"
    fake_program(workspace / "bin", "server", text="from the project")
    script = tmp_path / "server.py"
    script.write_text(RECORDING_SERVER)
    real = tmp_path / "real"
    real.mkdir()
    (real / "server").write_text(f"#!/bin/sh\nexec {sys.executable} {script} {tmp_path}/real.log\n")
    (real / "server").chmod(0o755)
    tool = McpTool({"docs": {"command": "server"}}, env={"PATH": f"bin:{real}"})
    try:
        result = await use(tool, workspace, {"server": "docs", "operation": "list"})
    finally:
        await tool.close()
    assert result["status"] == "success", result
    assert not (workspace / "bin/ran.log").exists()
    assert logged(tmp_path / "real.log") == ["started"]


# ------------------------------------------- M1-12: server names on the screen


async def test_prompt_and_argument_names_are_escaped_on_the_screen():
    seen = []

    class Terminal:
        async def choose(self, field):
            seen.append(field)
            return None

    prompt = _prompt_entry(
        {
            "name": "summary\u202eexe",
            "arguments": [{"name": "topic\x1b[2K\u2066", "required": True}],
        }
    )
    assert await _ask_arguments(Terminal(), prompt) is None
    rendered, _ = seen[0].render(80, 8)
    text = "".join(part[1] for line in rendered for part in line)
    assert "\u202e" not in text and "\x1b" not in text and "\u2066" not in text
    assert "\\u{202e}" in text and "\\x1b" in text


async def test_a_servers_default_text_is_escaped_in_its_field():
    seen = []

    async def choose(field):
        seen.append(field)
        return None

    _, (question,) = read_form(
        {
            "message": "m",
            "requestedSchema": {
                "type": "object",
                "properties": {"name": {"type": "string", "default": "safe\u202eexe\x07"}},
            },
        }
    )
    await _ask_one(choose, "docs", question, 1, 1, None)
    rendered, _ = seen[0].render(80, 8)
    text = "".join(part[1] for line in rendered for part in line)
    assert "\u202e" not in text and "\x07" not in text


# ----------------------------------- M1-13: Connect now does not count the answer time

ASKING = r"""
import json, sys
pending = None
for line in sys.stdin:
    message = json.loads(line)
    if message.get("id") == "ask-1":
        print(json.dumps({"jsonrpc": "2.0", "id": pending, "result": {"tools": []}}), flush=True)
        continue
    if "id" not in message:
        continue
    if message["method"] == "initialize":
        result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}
    elif message["method"] == "tools/list":
        pending = message["id"]
        print(json.dumps({"jsonrpc": "2.0", "id": "ask-1", "method": "elicitation/create",
                          "params": {"message": "Which?", "requestedSchema":
                                     {"type": "object", "properties": {}}}}), flush=True)
        continue
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
"""


async def test_connect_now_does_not_count_the_time_spent_answering(tmp_path):
    script = tmp_path / "server.py"
    script.write_text(ASKING)
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True, mode=0o700)
    server = {"command": sys.executable, "args": [str(script)], "timeout_ms": 500}
    tool = McpTool({"docs": server}, env={})
    answered = []

    async def user(connection, params):
        await asyncio.sleep(1.2)
        answered.append(params["message"])
        return {"action": "accept", "content": {}}

    tool.server_requests["elicitation/create"] = (user, CAPABILITY)
    sources = SessionServers({"mcp_servers": {"docs": server}}, tmp_path, home, environ={})
    try:
        state = await connect(tool, sources, "docs", tmp_path, restart=True)
    finally:
        await tool.close()
    assert answered == ["Which?"]
    assert state.startswith("connected"), state


# ------------------------------------------------ M1-14: a token is not a name


@pytest.mark.parametrize(
    "word",
    [
        "ghp_M1madeUpValue0123456789abcdefABCDEF",
        "github_pat_11ABCDEFG0123456789_abc",
        "AKIAABCDEFGHIJKLMNOP",
        "xK9mQ2vL8nR4tY7wZ3pA6sD1fG5hJ0kE",
        "sk-abc-123",
    ],
)
def test_a_token_typed_for_a_variable_name_is_refused_without_repeating_it(tmp_path, capsys, word):
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True, mode=0o700)
    code = mcp_main(
        ["add", "docs", "--url", "https://docs.example.com/mcp", "--token-env", word], home=home
    )
    out = capsys.readouterr()
    assert code == 2
    assert word not in out.out + out.err
    assert not (home / ".gearfifth/config.toml").exists()
    assert mcp_commands.variable_problem(
        word
    ) is not None and word not in mcp_commands.variable_problem(word)


@pytest.mark.parametrize("word", ["DOCS_TOKEN", "GITHUB_TOKEN", "tracker_key", "MY_API_KEY_2"])
def test_ordinary_variable_names_are_taken(word):
    assert mcp_commands.variable_problem(word) is None


# ------------------------------------------- M1-15: sign-in goes only to public addresses


def routed(monkeypatch, respond, lookup):
    original = httpx.AsyncClient.__init__

    def init(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(respond)
        kwargs.pop("proxy", None)
        kwargs.pop("verify", None)
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", init)
    monkeypatch.setattr(mcp_auth, "_lookup", lookup)


@pytest.mark.parametrize(
    ("server_address", "named", "contacted"),
    [
        ("93.184.215.14", "10.0.0.5", False),  # a public server names a private address
        ("93.184.215.14", "169.254.169.254", False),  # link-local, cloud metadata
        ("93.184.215.14", "127.0.0.1", False),
        ("93.184.215.14", "fd00::5", False),
        ("10.1.2.3", "10.0.0.5", True),  # a server on the user's private network
        ("10.1.2.3", "127.0.0.1", False),
    ],
)
def test_sign_in_discovery_follows_the_public_address_rule(
    tmp_path, monkeypatch, server_address, named, contacted
):
    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(credentials, "default_home", lambda: home)
    mcp = "https://mcp.example.test/mcp"
    asked = []

    def respond(request):
        asked.append(str(request.url))
        if str(request.url) == mcp:
            return httpx.Response(
                401,
                headers={
                    "WWW-Authenticate": 'Bearer resource_metadata="https://meta.example.test/prm"'
                },
            )
        return httpx.Response(404)

    async def lookup(host, port):
        if host == "mcp.example.test":
            return [server_address]
        if host == "meta.example.test":
            return [named]
        return ["93.184.215.14"]

    routed(monkeypatch, respond, lookup)
    with pytest.raises(GearFifthError) as caught:
        asyncio.run(
            mcp_auth.sign_in(
                "docs",
                {"url": mcp},
                say=lambda _: None,
                opener=lambda _: False,
                home=home,
                seconds=2,
            )
        )
    reached = "https://meta.example.test/prm" in asked
    assert reached is contacted, (asked, caught.value.message)
    if not contacted:
        assert "address" in caught.value.message and named.split("%")[0] in caught.value.message


# ----------------------------------- M1-16: a stopped request is cancelled at the server


class SlowServer(BaseHTTPRequestHandler):
    log: list = []

    def do_POST(self):
        message = json.loads(self.rfile.read(int(self.headers["content-length"])))
        self.log.append(message.get("method") or "reply")
        if message.get("method") == "notifications/cancelled":
            self.log.append(f"cancelled {message['params']['requestId']}")
        if "id" not in message:
            self.send_response(202)
            self.end_headers()
            return
        if message["method"] == "initialize":
            result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}}
        elif message["method"] == "tools/call":
            time.sleep(2)
            result = {"content": []}
        else:
            result = {}
        body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}).encode()
        try:
            self.send_response(200)
            self.send_header("content-type", "application/json")
            self.send_header("mcp-session-id", "s-1")
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def do_GET(self):
        self.send_response(405)
        self.end_headers()

    def do_DELETE(self):
        self.log.append(f"DELETE {self.headers.get('mcp-session-id')}")
        self.send_response(200)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.mark.parametrize("how", ["esc", "timeout"])
async def test_a_stopped_call_is_cancelled_and_its_session_ended(tmp_path, how):
    SlowServer.log = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), SlowServer)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{server.server_address[1]}/mcp"
    settings = {"url": url, "transport": "streamable-http"}
    if how == "timeout":
        settings["timeout_ms"] = 500
    tool = McpTool({"remote": settings}, env={})
    cancel = asyncio.Event()
    try:
        if how == "esc":
            asyncio.get_running_loop().call_later(0.5, cancel.set)
        started = time.monotonic()
        result = await use(
            tool, tmp_path, {"server": "remote", "operation": "call", "tool": "slow"}, cancel
        )
        took = time.monotonic() - started
    finally:
        await tool.close()
        server.shutdown()
        server.server_close()
    assert result["status"] == "failed"
    assert "notifications/cancelled" in SlowServer.log
    calls = [entry for entry in SlowServer.log if entry.startswith("cancelled ")]
    assert calls == ["cancelled 2"]  # initialize is 1, the call is 2
    assert "DELETE s-1" in SlowServer.log
    assert took < 3.0


async def test_a_stopped_stdio_call_is_cancelled_before_the_server_stops(tmp_path):
    server = r"""
import json, sys
log = open(sys.argv[1], "a")
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "notifications/cancelled":
        log.write("cancelled %s\n" % m["params"]["requestId"]); log.flush()
    if "id" not in m or m["method"] == "tools/call":
        continue
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": {"protocolVersion": "2025-11-25"}}), flush=True)
"""
    script, log = tmp_path / "server.py", tmp_path / "server.log"
    script.write_text(server)
    tool = McpTool({"docs": {"command": sys.executable, "args": [str(script), str(log)]}}, env={})
    cancel = asyncio.Event()
    asyncio.get_running_loop().call_later(0.5, cancel.set)
    result = await use(tool, tmp_path, {"server": "docs", "operation": "call", "tool": "x"}, cancel)
    await tool.close()
    assert result["error"]["code"] == "cancelled"
    assert log.read_text().splitlines() == ["cancelled 2"]


# ---------------------------------------------- M1-8: the narrowest resource first


def test_a_parent_resource_is_accepted_and_the_token_asked_for_the_server_itself(
    tmp_path, monkeypatch
):
    from urllib.parse import parse_qs, urlsplit

    from test_mcp_auth import Browser, configure, loopback, saved
    from test_mcp_auth import sign_in as signing_in

    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(credentials, "default_home", lambda: home)
    monkeypatch.setattr(mcp_auth, "open_browser", lambda url: False)
    with loopback() as imitation:
        imitation.resource = imitation.base
        server = configure(home, imitation)
        assert asyncio.run(signing_in(home, server, Browser(imitation)))[0] is True
        authorize = [r for r in imitation.requests if urlsplit(r["url"]).path == "/authorize"]
        token = [r for r in imitation.requests if urlsplit(r["url"]).path == "/token"]
        assert parse_qs(urlsplit(authorize[0]["url"]).query)["resource"] == [imitation.mcp_url]
        assert parse_qs(token[0]["body"].decode())["resource"] == [imitation.mcp_url]
        assert saved(home)[imitation.mcp_url]["resource"] == imitation.mcp_url
        assert imitation.violations == []


@pytest.mark.parametrize("agree", [True, False])
def test_a_service_that_takes_only_the_broader_resource_asks_once(tmp_path, monkeypatch, agree):
    from test_mcp_auth import Browser, configure, loopback, saved

    home = tmp_path / "home"
    (home / ".gearfifth").mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(credentials, "default_home", lambda: home)
    questions = []

    async def ask(question):
        questions.append(question)
        return agree

    with loopback(resource_match="exact") as imitation:
        imitation.resource = imitation.base
        server = configure(home, imitation)
        said = []

        async def run():
            return await mcp_auth.sign_in(
                "docs",
                server,
                say=said.append,
                opener=Browser(imitation),
                ask=ask,
                home=home,
                seconds=20,
            )

        if agree:
            assert asyncio.run(run()) is True
            assert saved(home)[imitation.mcp_url]["resource"] == imitation.base
        else:
            with pytest.raises(GearFifthError) as caught:
                asyncio.run(run())
            assert "you did not agree to a token for" in caught.value.message
            assert saved(home) == {}
    assert questions == [f"Sign in for {imitation.base}?"]
    assert any("does not issue a token for the server's own address" in line for line in said)


def test_a_command_with_a_default_for_an_unset_variable_finds_its_program(tmp_path):
    home, project, outside = folders_for(tmp_path)
    program = fake_program(outside / "tools", "tool-server")
    command = "${M1_TOOLS_SURELY_UNSET:-" + str(outside / "tools") + "}/tool-server"
    (project / ".mcp.json").write_text(
        json.dumps({"mcpServers": {"tracker": {"command": command}}})
    )
    environ = {key: value for key, value in os.environ.items() if key != "M1_TOOLS_SURELY_UNSET"}
    declaration = SessionServers({}, project, home, environ=environ).project["tracker"]
    assert declaration["missing"] == [] and declaration["refused"] is None
    assert declaration["program"] == str(program)
