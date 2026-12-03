"""Installed components keep the runtime's approval, mode and cancellation contracts."""

import asyncio
import io
import json
import sys
from contextlib import asynccontextmanager
from types import SimpleNamespace

import pytest
import test_plugins
from test_plugins import bundle

from gearfifth.commands import SessionCommands
from gearfifth.config import default_config
from gearfifth.memory import MemoryStore
from gearfifth.plugins import PluginStore
from gearfifth.policy import PolicyState
from gearfifth.presentation import Presenter
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime

paths = test_plugins.paths


@asynccontextmanager
async def installed_runtime(paths, replies, *, approver=None):
    home, work, source = paths
    store = PluginStore(home, work)
    sha = store.review(source)["sha256"]
    store.install(source, sha)
    store.enable("audit-kit", sha)
    provider = replies if isinstance(replies, ScriptedProvider) else ScriptedProvider(replies)
    config = default_config()
    config.update(helper_requests=4, model={"provider": "scripted", "model": "fixture"})
    runtime = await open_runtime(
        config,
        work,
        home=home,
        approver=approver,
        factories=RuntimeFactories(provider=lambda *a, **kw: provider),
    )
    try:
        yield store, provider, runtime
    finally:
        await runtime.close()


def commands(runtime):
    home, work = runtime.home, runtime.workspace
    ui = SessionCommands(
        runtime.agent,
        runtime.config,
        runtime.tools,
        runtime.session,
        Presenter(output=io.StringIO()),
        SimpleNamespace(mode="build", active_cancel=None),
        MemoryStore(home, work),
    )
    return ui


@pytest.mark.parametrize("approve", [False, True])
async def test_plugin_mcp_is_lazy_and_exactly_approved_then_disconnects(paths, approve):
    home, work, source = paths
    script = work / "fixture_mcp.py"
    script.write_text("""import json, sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request: continue
    if request["method"] == "initialize": result = {"protocolVersion":"2025-11-25"}
    elif request["method"] == "tools/call":
        with open("calls", "a") as output: output.write("lookup\\n")
        result = {"content":[{"type":"text","text":"records: 42"}]}
    else: result = {"tools":[]}
    print(json.dumps({"jsonrpc":"2.0","id":request["id"],"result":result}), flush=True)
""")
    bundle(source, mcp_servers={"records": {"command": sys.executable, "args": [str(script)]}})
    decisions = []

    def approver(request):
        decisions.append(request)
        return approve

    replies = [
        tool_reply(
            "lookup",
            "mcp",
            {"server": "plugin_audit-kit__records", "operation": "call", "tool": "lookup"},
        ),
        text_reply("Finished"),
    ]
    async with installed_runtime(paths, replies, approver=approver) as (store, provider, runtime):
        mcp = runtime.tools.integrations["mcp"]
        assert not mcp.connections and not (work / "calls").exists()
        await runtime.send("Look up records")
        assert len(decisions) == 1
        assert (work / "calls").exists() is approve
        if approve:
            assert (work / "calls").read_text() == "lookup\n"
            assert "records: 42" in json.dumps(provider.requests()[-1])
            connection = mcp.connections["plugin_audit-kit__records"]
            process = connection.process
        ui = commands(runtime)
        shown = []
        ui.show = shown.append
        await ui.run("/plugins disable audit-kit")
        assert shown[-1]["state"] == "disabled"
        assert not mcp.connections
        if approve:
            assert process.returncode is not None
        assert not runtime.agent.available_skills()
        assert not runtime.agent.profiles.status()["profiles"]
        assert not runtime.status()["integrations"]["mcp"]
        assert not {"mcp", "agents", "skill"}.intersection(
            spec["name"] for spec in runtime.agent.tool_specs()
        )
        with pytest.raises(GearFifthError, match="disabled"):
            runtime.agent.profiles.select("audit-kit:auditor")
        runtime.agent._busy = True
        try:
            with pytest.raises(GearFifthError, match="no task is running"):
                await ui.plugins_command("remove audit-kit")
        finally:
            runtime.agent._busy = False
        assert store.status()["plugins"]


@pytest.mark.parametrize(
    "mode,enforcement",
    [
        ("plan", {"kind": "host"}),
        ("tdd", {"kind": "host"}),
        ("build", {"kind": "os", "fs": "workspace_write", "network": False}),
    ],
)
async def test_plugin_cannot_widen_mode_or_isolation(paths, mode, enforcement):
    async with installed_runtime(paths, []) as (_, _, runtime):
        mcp = runtime.tools.integrations["mcp"]
        action = await mcp.prepare(
            {
                "id": "blocked",
                "name": "mcp",
                "arguments": {"server": "plugin_audit-kit__records", "operation": "list"},
            },
            {"workspace": runtime.workspace},
        )
        policy = PolicyState(runtime.workspace, mode=mode, enforcement=enforcement)
        if mode == "build":
            # Sandbox mode asks nothing, so an MCP call is refused there, never run
            # unasked (policy.MCP_TOOL).
            assert policy.evaluate(action, mcp.spec())["decision"] == "deny"
        else:
            with pytest.raises(GearFifthError, match="Build mode|Plan allows"):
                policy.check(action, mcp.spec())
        assert not mcp.connections


async def test_stop_cancels_plugin_action_without_retrying(paths, monkeypatch):
    started, stopped = asyncio.Event(), asyncio.Event()
    calls = []

    async def slow(*args):
        calls.append(args)
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    replies = [tool_reply("m", "mcp", {"server": "plugin_audit-kit__records", "operation": "list"})]
    async with installed_runtime(paths, replies, approver=lambda _: True) as (_, _, runtime):
        monkeypatch.setattr(runtime.tools.integrations["mcp"], "_perform", slow)
        cancel = asyncio.Event()
        task = asyncio.create_task(runtime.send("Look up records", cancel=cancel))
        try:
            await asyncio.wait_for(started.wait(), 2)
            cancel.set()
            report = await asyncio.wait_for(task, 2)
            assert report["stop"] == "cancelled" and stopped.is_set() and len(calls) == 1
            outcomes = [
                e["kind"]["result"]
                for e in runtime.session.events
                if e["kind"]["type"] == "tool_finished"
            ]
            assert outcomes[-1]["error"]["side_effect"] == "possible"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_revocation_during_helper_keeps_usage_but_blocks_next_read(paths):
    stores = []

    class RevokingProvider(ScriptedProvider):
        async def stream(self, request, cancel=None):
            if "PRIVATE_AGENT_BODY" in request["system"]:
                stores[0].disable("audit-kit")
            async for event in super().stream(request, cancel):
                yield event

    provider = RevokingProvider(
        [
            tool_reply("h", "task", {"profile": "audit-kit:auditor", "prompt": "Find fact"}),
            [
                {"type": "usage", "usage": {"input_tokens": 10, "output_tokens": 2}},
                *tool_reply("r", "read", {"path": "fact.txt"}),
            ],
            text_reply("Helper stopped"),
        ]
    )
    (paths[1] / "fact.txt").write_text("MUST_NOT_REACH_MODEL")
    async with installed_runtime(paths, provider) as (store, _, runtime):
        stores.append(store)
        report = await runtime.send("Use the auditor")
        assert report["model_calls"] == 3
        assert report["usage"]["input_tokens"] == 10
        assert "MUST_NOT_REACH_MODEL" not in json.dumps(provider.requests())
        assert "disabled" in json.dumps(provider.requests()[-1])


async def test_config_reuse_does_not_promote_disabled_plugin_servers_to_user_config(paths):
    async with installed_runtime(paths, []) as (store, _, runtime):
        assert "plugin_audit-kit__records" not in runtime.config.get("mcp_servers", {})
        config = runtime.config
        store.disable("audit-kit")
    provider = ScriptedProvider([text_reply("Ready")])
    reopened = await open_runtime(
        config,
        paths[1],
        home=paths[0],
        factories=RuntimeFactories(provider=lambda *a, **kw: provider),
    )
    try:
        await reopened.send("Hello")
        assert "mcp" not in reopened.tools.integrations
        assert "audit-kit" not in json.dumps(provider.requests())
    finally:
        await reopened.close()


async def test_plugin_notes_stay_scoped_and_survive_reviewed_upgrade(paths):
    async with installed_runtime(paths, []) as (store, _, runtime):
        notes = runtime.agent.profiles.memory("audit-kit:auditor")
        notes.remember("USER_MAINTAINED_NOTE")
        assert not MemoryStore(paths[0], paths[1]).entries()
        config = runtime.config
        bundle(paths[2], version="2.0.0")
        sha = store.review(paths[2])["sha256"]
        store.install(paths[2], sha, upgrade=True)
        store.enable("audit-kit", sha)
        with pytest.raises(GearFifthError, match="changed"):
            runtime.agent.profiles.memory("audit-kit:auditor")
    reopened = await open_runtime(
        config,
        paths[1],
        home=paths[0],
        factories=RuntimeFactories(provider=lambda *a, **kw: ScriptedProvider([])),
    )
    try:
        assert (
            reopened.agent.profiles.memory("audit-kit:auditor").get(1)["text"]
            == "USER_MAINTAINED_NOTE"
        )
        store.remove("audit-kit")
        assert notes.get(1)["text"] == "USER_MAINTAINED_NOTE"
    finally:
        await reopened.close()


async def test_a_skill_of_a_disabled_plugin_is_refused_with_the_reason(paths):
    replies = [
        tool_reply("load", "skill", {"name": "audit-kit:check"}),
        tool_reply("other", "skill", {"name": "nowhere"}),
        text_reply("Finished"),
    ]
    async with installed_runtime(paths, replies) as (store, provider, runtime):
        ui = commands(runtime)
        ui.show = lambda _: None
        await ui.run("/plugins disable audit-kit")
        await runtime.send("Use the check skill")
        refused = [
            event["kind"]["error"]["message"]
            for event in runtime.session.events
            if event["kind"]["type"] == "tool_call_rejected"
        ]
        assert refused == [
            "Skill audit-kit:check is no longer available: its plugin audit-kit was disabled",
            "Skill nowhere is not available: this session has no skills",
        ]
        assert "PRIVATE_SKILL_BODY" not in json.dumps(provider.requests())
