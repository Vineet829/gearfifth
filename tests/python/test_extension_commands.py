"""Optional feature controls are local and mode restrictions are enforced twice."""

import io
from types import SimpleNamespace

import pytest
from test_core import setup

from gearfifth.commands import SessionCommands
from gearfifth.memory import MemoryStore
from gearfifth.presentation import Presenter
from gearfifth.protocol import GearFifthError


@pytest.mark.asyncio
async def test_session_memory_controls_do_not_send_model_requests(tmp_path):
    agent, provider, session, workspace, _ = setup(tmp_path, [])
    stream = io.StringIO()
    ui = SessionCommands(
        agent,
        agent.config,
        agent.tools,
        session,
        Presenter(output=stream),
        SimpleNamespace(mode="build", active_cancel=None),
        MemoryStore(tmp_path / "home", workspace),
    )
    try:
        for text in [
            "/memory auto on",
            "/memory status",
            "/memory recall contract",
            "/memory browse",
            "/memory clear",
            "/memory auto off",
            "/hooks",
            "/lsp",
        ]:
            assert await ui.run(text)
        assert not agent.memory_status()["enabled"]
        assert "Saved session logs remain" in stream.getvalue()
        assert "/hooks is now part of /status: it lists the hooks." in stream.getvalue()
        assert "/lsp is now part of /status: it lists the language servers." in stream.getvalue()
        assert provider.requests == []
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.asyncio
async def test_session_memory_browse_pages_sources_and_sections_without_model_calls(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path, [], automatic_memory={"enabled": True, "max_sources": 1}
    )
    ui = SessionCommands(
        agent,
        agent.config,
        agent.tools,
        session,
        Presenter(output=io.StringIO()),
        SimpleNamespace(mode="build", active_cancel=None),
        MemoryStore(tmp_path / "home", workspace),
    )
    shown = []
    ui.show = shown.append
    try:
        await agent._record(
            {
                "type": "user_message",
                "text": "# Packing\nBring a coat.\n# Check-in\nArrive at six.\n",
            }
        )
        await agent._record({"type": "user_message", "text": "# Lunch\nAvoid peanuts.\n"})
        sources = list(agent.session_memory.sources)
        assert await ui.run("/memory browse")
        first = shown[-1]
        assert first["view"] == "catalogue"
        assert [entry["id"] for entry in first["entries"]] == sources[:1]
        assert first["next_cursor"]
        assert await ui.run(f"/memory browse {first['next_cursor']}")
        assert [entry["id"] for entry in shown[-1]["entries"]] == sources[1:]
        assert shown[-1]["next_cursor"] is None

        assert await ui.run(f"/memory browse {sources[0]}")
        section = shown[-1]
        assert section["entries"][0]["heading"] == "# Packing"
        assert section["next_cursor"]
        assert await ui.run(f"/memory browse {sources[0]} {section['next_cursor']}")
        assert shown[-1]["entries"][0]["heading"] == "# Check-in"
        assert shown[-1]["next_cursor"] is None
        assert ui.terminal.active_cancel is None
        assert provider.requests == []
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.asyncio
async def test_session_memory_browse_rejects_invalid_input_and_shared_denied_policy(tmp_path):
    agent, provider, session, workspace, _ = setup(tmp_path, [], automatic_memory={"enabled": True})
    ui = SessionCommands(
        agent,
        agent.config,
        agent.tools,
        session,
        Presenter(output=io.StringIO()),
        SimpleNamespace(mode="build", active_cancel=None),
        MemoryStore(tmp_path / "home", workspace),
    )
    shown = []
    ui.show = shown.append
    try:
        for command in (
            "/memory browse not-a-source",
            "/memory browse 00:0",
            "/memory browse 999:0",
            "/memory browse u1 invalid-cursor",
            "/memory browse u1 1:0 extra",
        ):
            assert await ui.run(command)
            assert isinstance(shown[-1], str)
            assert ui.terminal.active_cancel is None
        agent.policy.set_denied_tools({"session_memory"})
        assert await ui.run("/memory browse")
        assert "denied" in shown[-1].lower()
        assert provider.requests == []
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.asyncio
async def test_declared_integration_modes_hide_and_reject_stale_calls(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [])

    class Integration:
        modes = {"build"}

        def spec(self):
            return {
                "name": "only_build",
                "effects": ["read"],
                "input_schema": {"type": "object", "properties": {}},
            }

        async def prepare(self, call, context):
            raise AssertionError("Forbidden integration must not prepare")

    agent.tools.register(Integration())
    try:
        assert "only_build" in {item["name"] for item in agent.tools.definitions("build")}
        for mode in ("plan", "tdd"):
            assert "only_build" not in {item["name"] for item in agent.tools.definitions(mode)}
            with pytest.raises(GearFifthError) as denied:
                await agent.tools.prepare(
                    {"id": "old", "name": "only_build", "arguments": {}}, {"mode": mode}
                )
            assert denied.value.code == "mode_forbidden"
    finally:
        agent.close()
        await agent.tools.close()
        session.close()
