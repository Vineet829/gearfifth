"""/mcp as the one place for a server: its sign-in, what it offers, and what to do.

The view is driven by steps on its lists (test_mcp_project_view's StepTerminal).
Sign-ins are made against the offline imitation of test_mcp_auth, whose Browser
stands in for the user's browser; no test opens a real one.
"""

import asyncio
import io
import json
import sys
from urllib.parse import parse_qs

import pytest
from test_mcp_auth import Browser, configure, loopback, saved, sign_in, signed_in
from test_mcp_policy import RECORDING_SERVER, User, logged, mcp_call
from test_mcp_project_view import StepTerminal, key, pick, rows

from gearfifth import credentials, mcp_auth
from gearfifth.commands import SessionCommands
from gearfifth.config import load_config
from gearfifth.mcp import MAX_FAILURES
from gearfifth.mcp_commands import main
from gearfifth.presentation import Presenter
from gearfifth.providers.scripted import ScriptedProvider, text_reply
from gearfifth.runtime import RuntimeFactories, open_runtime


@pytest.fixture(autouse=True)
def no_real_browser(monkeypatch):
    import webbrowser

    def refuse(*_args, **_kwargs):
        raise AssertionError("a test tried to open the real browser")

    for name in ("open", "open_new", "open_new_tab"):
        monkeypatch.setattr(webbrowser, name, refuse)
    monkeypatch.setattr(mcp_auth, "open_browser", refuse)


@pytest.fixture
def home(tmp_path, monkeypatch):
    folder = tmp_path / "home"
    (folder / ".gearfifth").mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(credentials, "default_home", lambda: folder)
    return folder


async def session(home, project, terminal, replies=(), user=None):
    config = load_config(project, home=home)
    config["mode"] = "build"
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
    terminal.active_cancel = None
    return runtime, commands, output


def states(listing) -> dict[str, str]:
    return {
        name: row.label[len(name) :].strip()
        for name, row in rows(listing).items()
        if not name.startswith("\0")
    }


# ------------------------------------------------------------------ removing


def test_remove_signs_out_and_revokes_as_logout_does(home, capsys):
    with loopback() as imitation:
        signed_in(home, imitation)
        record = saved(home)[imitation.mcp_url]
        assert main(["remove", "docs"], home=home) == 0
        assert capsys.readouterr().out == (
            "Removed MCP server docs from ~/.gearfifth/config.toml.\n"
            "Signed out of docs: Gear Fifth removed its tokens, and the sign-in service "
            "revoked them.\n"
        )
        revoked = [
            parse_qs(r["body"].decode())["token"][0] for r in imitation.seen("POST", "/revoke")
        ]
        assert revoked == [record["refresh_token"], record["access_token"]]
        assert saved(home) == {}


def test_remove_keeps_a_sign_in_that_another_server_with_the_address_uses(home, capsys):
    with loopback() as imitation:
        signed_in(home, imitation)
        text = (home / ".gearfifth/config.toml").read_text()
        (home / ".gearfifth/config.toml").write_text(
            text + f'[mcp_servers.again]\nurl = "{imitation.mcp_url}"\n'
        )
        assert main(["remove", "docs"], home=home) == 0
        assert capsys.readouterr().out == "Removed MCP server docs from ~/.gearfifth/config.toml.\n"
        assert saved(home)[imitation.mcp_url]["state"] == "signed_in"
        assert imitation.seen("POST", "/revoke") == []


async def test_remove_in_the_view_asks_then_signs_out_and_stops_using_it(home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    with loopback() as imitation:
        server = configure(home, imitation)
        assert (await sign_in(home, server, Browser(imitation)))[0] is True
        terminal = StepTerminal([pick("docs")], [key("x")], [key("y")])
        runtime, commands, output = await session(home, project, terminal)
        try:
            await commands.run("/mcp")
            menu = terminal.opened[1]
            assert "remove" in rows(menu)
            assert terminal.opened[2].title == "Remove docs?"
            said = output.getvalue()
            assert "Removed MCP server docs from ~/.gearfifth/config.toml." in said
            assert "the sign-in service revoked them" in said
            tool = runtime.tools.integrations["mcp"]
            assert "docs" not in tool.servers and "docs" not in tool.server_names()
            assert "[mcp_servers.docs]" not in (home / ".gearfifth/config.toml").read_text()
            assert saved(home) == {}
        finally:
            await runtime.close()


# ------------------------------------------------------------------ states and actions


async def test_the_view_shows_the_sign_in_and_signs_in_and_out(home, tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    with loopback() as imitation:
        configure(home, imitation)
        browser = Browser(imitation)
        monkeypatch.setattr(mcp_auth, "open_browser", browser)
        terminal = StepTerminal(
            [lambda p: p.cancel()],
            [pick("docs")],
            [key("s")],
            [lambda p: p.cancel()],
            [pick("docs")],
            [key("s")],
            [lambda p: p.cancel()],
        )
        runtime, commands, output = await session(home, project, terminal)
        try:
            mcp_auth.remember_needed(imitation.mcp_url, home)
            await commands.run("/mcp")
            assert states(terminal.opened[0]) == {"docs": "sign-in needed"}
            await commands.run("/mcp")
            assert rows(terminal.opened[2])["login"].label == "s  Sign in"
            assert "Signed in to docs. Sessions can use it now." in output.getvalue()
            await commands.run("/mcp")
            assert states(terminal.opened[3]) == {"docs": "not started yet · signed in"}
            await commands.run("/mcp")
            assert rows(terminal.opened[5])["logout"].label == "s  Sign out"
            assert "Signed out of docs" in output.getvalue()
            await commands.run("/mcp")
            assert states(terminal.opened[6]) == {"docs": "not started yet"}
        finally:
            await runtime.close()


async def test_mcp_login_and_the_views_sign_in_are_one_flow(home, tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    with loopback() as imitation:
        configure(home, imitation)
        opened = []

        def browser(url):
            opened.append(url)
            commands.terminal.active_cancel.set()  # Esc instead of signing in
            return True

        monkeypatch.setattr(mcp_auth, "open_browser", browser)
        terminal = StepTerminal([pick("docs")], [key("s")])
        runtime, commands, output = await session(home, project, terminal)
        try:
            await commands.run("/mcp")
            await commands.run("/mcp login docs")
            assert len(opened) == 2
            assert output.getvalue().count("Signing in to docs stopped; nothing was saved") == 2
        finally:
            await runtime.close()


SERVING = r"""
import json, sys
log = open(sys.argv[1], "a")
for line in sys.stdin:
    request = json.loads(line)
    log.write(request.get("method", "") + "\n"); log.flush()
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {"protocolVersion": "2025-11-25",
                  "capabilities": {"tools": {}, "resources": {}, "prompts": {}}}
    elif method == "tools/list":
        result = {"tools": [{"name": "search", "inputSchema": {"type": "object"}}]}
    elif method == "resources/list":
        result = {"resources": [{"uri": f"notes://{n}", "name": str(n)} for n in range(12)]}
    elif method == "prompts/list":
        result = {"prompts": [{"name": "a"}, {"name": "b"}, {"name": "c"}]}
    else:
        result = {}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


async def test_a_connected_server_shows_what_it_offers_and_opens_its_prompts(home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    script, log = tmp_path / "serving.py", tmp_path / "serving.log"
    script.write_text(SERVING)
    (home / ".gearfifth/config.toml").write_text(
        f"[mcp_servers.docs]\ncommand = {json.dumps(sys.executable)}\n"
        f"args = {json.dumps([str(script), str(log)])}\n"
    )

    async def listed_then_closed(picker):
        for _ in range(500):
            if picker.choices:
                break
            await asyncio.sleep(0.01)
        picker.cancel()

    terminal = StepTerminal(
        [lambda p: p.cancel()],
        [pick("docs")],
        [key("c")],
        [lambda p: p.cancel()],
        [pick("docs")],
        [key("p")],
        [listed_then_closed],
    )
    runtime, commands, output = await session(home, project, terminal)
    try:
        await commands.run("/mcp")
        # Nothing has started: what the server offers is not known.
        assert states(terminal.opened[0]) == {"docs": "not started yet"}
        assert not log.exists()
        await commands.run("/mcp")
        assert "docs: connected · 1 tool · 12 resources, 3 prompts." in output.getvalue()
        await commands.run("/mcp")
        assert states(terminal.opened[3]) == {
            "docs": "connected · 1 tool · 12 resources, 3 prompts"
        }
        await commands.run("/mcp")
        assert terminal.opened[6].title == "Prompts of docs"
        assert commands.message_to_send is None
    finally:
        await runtime.close()


async def test_three_failures_in_a_row_show_and_reconnect_clears_them(home, tmp_path):
    project = tmp_path / "project"
    project.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        '[mcp_servers.broken]\ncommand = "/nonexistent/mcp-server"\n'
    )
    replies = [mcp_call(f"m{n}", server="broken") for n in range(MAX_FAILURES)]
    terminal = StepTerminal(
        [lambda p: p.cancel()], [pick("broken")], [key("r")], [lambda p: p.cancel()]
    )
    runtime, commands, output = await session(
        home, project, terminal, [*replies, text_reply("Stopped")], User("y", "y", "y")
    )
    try:
        await runtime.send("Use broken three times")
        await commands.run("/mcp")
        assert states(terminal.opened[0]) == {
            "broken": f"failed {MAX_FAILURES} times in a row; reconnect to try again"
        }
        await commands.run("/mcp")
        assert rows(terminal.opened[2])["connect"].label == "r  Reconnect"
        tool = runtime.tools.integrations["mcp"]
        # The reconnect started it once more (it failed again, once): the count began anew.
        assert tool.connections.health["broken"].failures == 1
        await commands.run("/mcp")
        assert states(terminal.opened[3])["broken"].startswith("failed: could not start")
    finally:
        await runtime.close()


# ------------------------------------------------------------------ a project's server


async def test_a_projects_server_asks_for_the_yes_before_its_sign_in(home, tmp_path, monkeypatch):
    project = tmp_path / "project"
    project.mkdir()
    with loopback() as imitation:
        (project / ".mcp.json").write_text(
            json.dumps({"mcpServers": {"notes": {"type": "http", "url": imitation.mcp_url}}})
        )
        monkeypatch.setattr(mcp_auth, "open_browser", Browser(imitation))
        terminal = StepTerminal([pick("notes")], [key("y")], [pick("notes")], [key("s")])
        runtime, commands, output = await session(home, project, terminal)
        try:
            await commands.run("/mcp login notes")
            assert "waits for the user's yes in /mcp; allow it or turn it on in /mcp first" in (
                output.getvalue()
            )
            assert imitation.requests == []  # nothing was sent before the yes
            await commands.run("/mcp")
            assert "If it asks you to sign in, Sign in is in its row of /mcp." in output.getvalue()
            await commands.run("/mcp")
            assert "Signed in to notes. Sessions can use it now." in output.getvalue()
            assert saved(home)[imitation.mcp_url]["state"] == "signed_in"
        finally:
            await runtime.close()


# ------------------------------------------------------------------ adding


async def test_a_server_added_in_a_session_that_had_none_works_in_that_session(home, tmp_path):
    from test_mcp_project_view import answer

    project = tmp_path / "project"
    project.mkdir()
    script, log = tmp_path / "added.py", tmp_path / "added.log"
    script.write_text(RECORDING_SERVER)
    terminal = StepTerminal(
        [pick("Add a server")],
        [answer("added")],
        [key("p")],
        [answer(f"{sys.executable} {script} {log}")],
        [answer("")],
    )
    user = User("y")
    replies = [mcp_call("a1", server="added"), text_reply("Done")]
    runtime, commands, output = await session(home, project, terminal, replies, user)
    try:
        assert "mcp" not in runtime.tools.integrations
        await commands.run("/mcp")
        assert (
            output.getvalue()
            .rstrip()
            .endswith(
                "It is ready in this session; it starts when first used, and each call asks you first."
            )
        )
        assert "mcp" in {spec["name"] for spec in runtime.agent.tool_specs()}
        await runtime.send("Use the added server")
        assert len(user.asked) == 1 and logged(log) == ["started", "called search"]
    finally:
        await runtime.close()
