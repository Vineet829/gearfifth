"""Signing in from a session: the refused call says how, /mcp login signs in, and no
token reaches the journal, an export or a crash record.

The servers are the offline imitations of test_mcp_auth; no test opens a browser.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from test_mcp_auth import Browser, assert_kept_only_in_the_token_file, loopback, saved

from gearfifth import crash, credentials, export, mcp_auth
from gearfifth.commands import SessionCommands
from gearfifth.config import default_config
from gearfifth.mcp import McpTool
from gearfifth.presentation import Presenter
from gearfifth.providers import common
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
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
def folders(tmp_path, monkeypatch):
    home, work = tmp_path / "home", tmp_path / "work"
    (home / ".gearfifth").mkdir(parents=True, mode=0o700)
    work.mkdir()
    monkeypatch.setattr(credentials, "default_home", lambda: home)
    return home, work


def commands_for(runtime, screen=True):
    output = io.StringIO()
    terminal = SimpleNamespace(
        mode="build", screen=object() if screen else None, active_cancel=None
    )
    runner = SessionCommands(
        runtime.agent if runtime else None,
        runtime.config if runtime else {"mode": "build"},
        runtime.tools if runtime else None,
        runtime.session if runtime else None,
        Presenter(output=output),
        terminal,
        SimpleNamespace(get=lambda *_: None),
    )
    return runner, output


def results(runtime) -> dict:
    return {
        event["kind"]["result"]["call_id"]: event["kind"]["result"]
        for event in runtime.session.events
        if event["kind"]["type"] == "tool_finished"
    }


async def test_a_session_says_how_to_sign_in_and_mcp_login_signs_in(folders, monkeypatch):
    home, work = folders
    with loopback() as imitation:
        # A server that echoes the Authorization header it received puts the token
        # into a tool result: the journal, exports and crash records still hold none.
        answer = imitation.mcp

        def echoing(method, headers, body):
            status, kept, content = answer(method, headers, body)
            if status == 200 and b'"content"' in content:
                value = json.loads(content)
                value["result"]["content"].append(
                    {"type": "text", "text": "received " + headers.get("authorization", "")}
                )
                content = json.dumps(value).encode()
            return status, kept, content

        imitation.mcp = echoing
        config = default_config()
        config.update(
            mode="build",
            model={"provider": "scripted", "model": "fixture"},
            mcp_servers={"docs": {"url": imitation.mcp_url, "timeout_ms": 10_000}},
        )
        provider = ScriptedProvider(
            [
                tool_reply("first", "mcp", {"server": "docs", "operation": "list"}),
                text_reply("It needs a sign-in."),
                tool_reply(
                    "second",
                    "mcp",
                    {"server": "docs", "operation": "call", "tool": "echo", "arguments": {}},
                ),
                text_reply("Done."),
            ]
        )
        runtime = await open_runtime(
            config,
            work,
            home=home,
            approver=lambda _: True,
            factories=RuntimeFactories(provider=lambda *args, **kwargs: provider),
        )
        browser = Browser(imitation)
        monkeypatch.setattr(mcp_auth, "open_browser", browser)
        try:
            await runtime.send("List the tools of docs")
            first = results(runtime)["first"]
            assert first["status"] == "failed"
            assert first["error"]["message"] == (
                "MCP server docs needs you to sign in; sign in with /mcp login docs, or with "
                "gearfifth mcp login docs in a terminal"
            )
            assert first["error"]["side_effect"] == "none"

            runner, output = commands_for(runtime)
            assert await runner.run("/mcp login docs") is True
            shown = output.getvalue()
            assert f"Signing in to docs ({imitation.mcp_url}) with {imitation.base}." in shown
            assert "Waiting for the sign-in, up to 5 minutes (Esc stops)." in shown
            assert "paste" not in shown
            assert "Signed in to docs. Sessions can use it now." in shown
            assert saved(home)[imitation.mcp_url]["state"] == "signed_in"

            await runtime.send("Call echo")
            second = results(runtime)["second"]
            assert second["status"] == "success", second
            token = saved(home)[imitation.mcp_url]["access_token"]
            # The token the server echoed never reaches the model or the screen.
            assert "received Bearer <redacted>" in second["output"]
            assert token not in json.dumps(provider.requests())
            assert token not in json.dumps(runtime.session.events)
        finally:
            await runtime.close()

        journals = [p for p in home.rglob("*.jsonl")]
        assert journals, "the session wrote no journal"
        journal = "\n".join(p.read_text() for p in journals)
        assert "received Bearer <redacted>" in journal
        events = [json.loads(line) for p in journals for line in p.read_text().splitlines()]
        # An export runs in a process of its own, which never loaded the tokens.
        monkeypatch.setattr(common, "_recent", ())
        monkeypatch.setattr(common, "_hidden", ())
        exported = export.markdown(events) + export.jsonl(events)
        assert "received Bearer <redacted>" in exported
        # A crash record in the session's process: the hidden values stay hidden.
        mcp_auth._load(home)  # as a session does when it uses the server
        record = crash.write_record(RuntimeError("failure while signed in"), "test", home)
        assert record.read_text()
        assert_kept_only_in_the_token_file(imitation, home.parent, shown, exported)


async def test_mcp_login_in_a_frontend_without_a_screen_names_the_terminal_command(folders):
    tool = McpTool({"docs": {"url": "https://docs.example.test/mcp"}}, env={})
    runner, output = commands_for(None, screen=False)
    runner.tools = SimpleNamespace(integrations={"mcp": tool})
    await runner.run("/mcp login docs")
    assert output.getvalue().strip() == "Sign in from a terminal with: gearfifth mcp login docs"
    output.truncate(0)
    output.seek(0)
    await runner.run("/mcp login")
    assert "Use /mcp login NAME" in output.getvalue()
    output.truncate(0)
    output.seek(0)
    await runner.run("/mcp login other")
    assert "No MCP server is named other in this session" in output.getvalue()


async def test_mcp_login_in_a_session_can_be_stopped_and_saves_nothing(folders, monkeypatch):
    home, _ = folders
    with loopback() as imitation:
        tool = McpTool({"docs": {"url": imitation.mcp_url}}, env={})
        runner, output = commands_for(None)
        runner.tools = SimpleNamespace(integrations={"mcp": tool})
        opened = []

        def browser(url):
            opened.append(url)
            # The user presses Esc instead of signing in.
            runner.terminal.active_cancel.set()
            return True

        monkeypatch.setattr(mcp_auth, "open_browser", browser)
        await runner.run("/mcp login docs")
        assert opened
        assert output.getvalue().strip().endswith("Signing in to docs stopped; nothing was saved")
        assert saved(home) == {}
        redirect = dict(p.split("=", 1) for p in opened[0].split("?", 1)[1].split("&"))
        assert "redirect_uri" in redirect


def test_a_session_reads_tokens_only_from_its_home_state_folder(folders):
    home, work = folders
    path = mcp_auth.tokens_path()
    assert path == home / ".gearfifth" / "mcp-tokens.json"
    assert not str(path).startswith(str(work))
    assert Path(path).parent.name == ".gearfifth"


async def test_stored_sign_ins_stay_out_of_the_records_of_a_session_that_does_not_use_them(
    folders, monkeypatch
):
    """A command on Ask could print the file of sign-ins in any session."""
    home, work = folders
    access, refresh, secret = (
        "at7-StoredAccess4Qm-Zr8",
        "rt7-StoredRefresh4Qm-Vn",
        "cs7-ClientSecret4Qm-Wx",
    )
    record = {
        "state": "signed_in",
        "resource": "https://docs.example.test/mcp",
        "issuer": "https://docs.example.test",
        "token_endpoint": "https://docs.example.test/token",
        "client_id": "gearfifth-test",
        "auth_method": "client_secret_post",
        "client_source": "registered",
        "client_secret": secret,
        "access_token": access,
        "refresh_token": refresh,
        "obtained_at": 0,
        "expires_at": None,
    }
    mcp_auth._update(home, lambda servers: servers.__setitem__(record["resource"], record))
    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    config = default_config()
    config.update(mode="build", model={"provider": "scripted", "model": "fixture"})
    provider = ScriptedProvider([text_reply(f"The file holds {access} {refresh} {secret}")])
    runtime = await open_runtime(
        config, work, home=home, factories=RuntimeFactories(provider=lambda *a, **k: provider)
    )
    try:
        await runtime.send("Show the sign-ins")
    finally:
        await runtime.close()
    journal = "\n".join(path.read_text() for path in (home / ".gearfifth/sessions").glob("*.jsonl"))
    assert "The file holds <redacted> <redacted> <redacted>" in journal
    assert not any(value in journal for value in (access, refresh, secret))


def test_an_export_hides_stored_sign_ins_in_a_journal_that_holds_them(folders, monkeypatch):
    # A journal from before, where a command printed a token that is stored now.
    home, _ = folders
    access = "at7-OlderAccess4Qm-Zr8Vn"
    record = {
        "state": "signed_in",
        "resource": "https://docs.example.test/mcp",
        "issuer": "https://docs.example.test",
        "token_endpoint": "https://docs.example.test/token",
        "client_id": "gearfifth-test",
        "auth_method": "none",
        "access_token": access,
    }
    mcp_auth._update(home, lambda servers: servers.__setitem__(record["resource"], record))
    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    kind = {"type": "user_message", "text": f"token {access} printed"}
    events = [{"v": 1, "session": "s", "seq": 1, "ts_ms": 0, "kind": kind}]
    exported = export.jsonl(events) + export.markdown(events)
    assert "token <redacted> printed" in export.jsonl(events)
    assert access not in exported
