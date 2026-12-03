"""Deferred schemas preserve the real runtime's approvals and task boundaries."""

import asyncio
import json

import pytest

from gearfifth.config import default_config
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.sdk import API_VERSION, Extension, Tool


def bundles(callback, count=12, *, deferred=True, large=False):
    result = []
    for group in range((count + 15) // 16):
        definitions = []
        for index in range(group * 16, min(count, (group + 1) * 16)):
            schema = {
                "type": "object",
                "properties": {"value": {"type": "integer", "minimum": 0}},
                "required": ["value"],
                "additionalProperties": False,
            }
            if large:
                schema["properties"]["value"]["description"] = "Exact integer input. " * 600
            definitions.append(
                Tool(
                    f"tool_{index}",
                    f"Utility {index} for inventory calculations",
                    schema,
                    callback,
                    defer_loading=deferred,
                )
            )
        result.append(
            Extension(
                f"group_{group}", "1.0", API_VERSION, frozenset({"tools"}), tools=tuple(definitions)
            )
        )
    return tuple(result)


@pytest.fixture
def environment(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    config = default_config()
    config.update(mode="build", model={"provider": "scripted", "model": "fixture"})
    config["limits"]["max_turns"] = 20
    return home, work, config


def offered(request):
    return {tool["name"] for tool in request["tools"]}


def results(request):
    return [
        block
        for message in request["messages"]
        for block in message["content"]
        if block["type"] == "tool_result"
    ]


@pytest.mark.parametrize("allow", [True, False])
async def test_search_loads_only_matches_then_uses_exact_approval(environment, allow):
    home, work, config = environment
    calls, approvals = [], []

    async def callback(args, context):
        calls.append(args)
        return str(args["value"] * 2)

    provider = ScriptedProvider(
        [
            tool_reply("discover", "tool_search", {"query": "group_0__tool_7", "limit": 1}),
            tool_reply("use", "group_0__tool_7", {"value": 21}),
            text_reply("Finished"),
            text_reply("Another task"),
        ]
    )

    def approve(request):
        approvals.append(request)
        assert not calls
        return allow

    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=bundles(callback),
        approver=approve,
        factories=RuntimeFactories(provider=lambda *a, **kw: provider),
    )
    try:
        await runtime.send("Use inventory utility seven")
        requests = provider.requests()
        assert "tool_search" in offered(requests[0])
        assert not any(name.startswith("group_") for name in offered(requests[0]))
        assert offered(requests[1]) - offered(requests[0]) == {"group_0__tool_7"}
        found = json.loads(results(requests[1])[-1]["output"])
        assert found["loaded"] == ["group_0__tool_7"]
        assert calls == ([{"value": 21}] if allow else [])
        assert len(approvals) == 1 and approvals[0]["action"]["call"]["name"] == "group_0__tool_7"
        if allow:
            assert results(requests[2])[-1]["output"] == "42"
        await runtime.send("An unrelated task")
        assert not any(name.startswith("group_") for name in offered(provider.requests()[-1]))
    finally:
        await runtime.close()


@pytest.mark.parametrize("mode", ["plan", "tdd"])
async def test_unavailable_modes_cannot_discover_or_execute_extensions(environment, mode):
    home, work, config = environment
    config["mode"] = mode
    called = []

    async def callback(args, context):
        called.append(True)
        return "Unexpected execution"

    provider = ScriptedProvider(
        [
            tool_reply("search", "tool_search", {"query": "inventory"}),
            tool_reply("direct", "group_0__tool_0", {"value": 1}),
            text_reply("Stopped"),
        ]
    )
    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=bundles(callback),
        approver=lambda _: True,
        factories=RuntimeFactories(provider=lambda *a, **kw: provider),
    )
    try:
        await runtime.send("Try unavailable tools")
        assert all("tool_search" not in offered(r) for r in provider.requests())
        assert not called
        assert all(r["is_error"] for r in results(provider.requests()[-1]))
    finally:
        await runtime.close()


async def test_discovery_respects_current_denials_and_output_budget(environment):
    home, work, config = environment
    config["limits"]["tool_output_max_bytes"] = 128

    async def callback(args, context):
        raise AssertionError("Metadata search must not execute callbacks")

    provider = ScriptedProvider(
        [
            tool_reply("search", "tool_search", {"query": "", "limit": 5}),
            text_reply("Finished"),
        ]
    )
    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=bundles(callback),
        factories=RuntimeFactories(provider=lambda *a, **kw: provider),
    )
    try:
        runtime.agent.policy.set_denied_tools({"group_0__tool_0"})
        await runtime.send("Browse available extension tools")
        request = provider.requests()[-1]
        block = results(request)[-1]
        assert len(block["output"].encode()) <= 128 and not block.get("is_error")
        found = json.loads(block["output"])
        assert found["loaded"] and "group_0__tool_0" not in found["loaded"]
        assert found["next_cursor"] is not None
        assert set(found["loaded"]) <= offered(request)
    finally:
        await runtime.close()


async def test_many_searches_bound_active_schema_bytes_and_keep_last_matches(environment):
    home, work, config = environment

    async def callback(args, context):
        return str(args["value"])

    replies = [
        tool_reply(f"q{i}", "tool_search", {"query": f"group_0__tool_{i}", "limit": 1})
        for i in range(10)
    ]
    provider = ScriptedProvider([*replies, text_reply("Finished")])
    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=bundles(callback, large=True),
        factories=RuntimeFactories(provider=lambda *a, **kw: provider),
    )
    try:
        await runtime.send("Discover several large integrations")
        for index, request in enumerate(provider.requests()[1:]):
            active = [s for s in request["tools"] if s["name"].startswith("group_")]
            assert len(active) <= 8
            assert (
                sum(
                    len(json.dumps(s, ensure_ascii=False, separators=(",", ":")).encode())
                    for s in active
                )
                <= 32768
            )
            assert f"group_0__tool_{index}" in offered(request)
        assert "group_0__tool_0" not in offered(provider.requests()[-1])
    finally:
        await runtime.close()


@pytest.mark.parametrize("value", [1, "true", None])
async def test_deferred_flag_is_validated_before_session_creation(environment, value):
    home, work, config = environment

    async def callback(args, context):
        return "Unused"

    with pytest.raises(GearFifthError, match="defer_loading"):
        await open_runtime(config, work, home=home, extensions=bundles(callback, deferred=value))
    assert not (home / ".gearfifth/sessions").exists()


async def test_cancelled_discovery_does_not_publish_schemas(environment):
    home, work, config = environment

    async def callback(args, context):
        return "Unused"

    provider = ScriptedProvider([text_reply("Unused")])
    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=bundles(callback),
        factories=RuntimeFactories(provider=lambda *a, **kw: provider),
    )
    try:
        cancel = asyncio.Event()
        cancel.set()
        context = runtime.agent._context(cancel)
        call = {"id": "stopped", "name": "tool_search", "arguments": {"query": "inventory"}}
        action = await runtime.tools.prepare(call, context)
        result = await runtime.tools.execute(action, context)
        assert result["status"] == "failed" and result["error"]["code"] == "cancelled"
        assert not any(s["name"].startswith("group_") for s in runtime.agent.tool_specs())
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    "arguments",
    [
        {"query": "inventory", "limit": 6},
        {"query": "inventory", "cursor": 257},
        {"query": "inventory", "limit": True},
        {"query": "界" * 172},
        {"query": "inventory", "unexpected": "field"},
    ],
)
async def test_invalid_discovery_does_not_change_visible_tools(environment, arguments):
    home, work, config = environment

    async def callback(args, context):
        return "Unused"

    provider = ScriptedProvider(
        [
            tool_reply("bad", "tool_search", arguments),
            text_reply("Stopped"),
        ]
    )
    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=bundles(callback),
        factories=RuntimeFactories(provider=lambda *a, **kw: provider),
    )
    try:
        await runtime.send("Invalid query")
        requests = provider.requests()
        assert offered(requests[0]) == offered(requests[1])
        assert results(requests[-1])[-1]["is_error"]
    finally:
        await runtime.close()


async def test_paged_catalogue_covers_every_tool_and_helpers_do_not_reset_parent(environment):
    home, work, config = environment

    async def callback(args, context):
        return "Unused"

    provider = ScriptedProvider(
        [
            *(
                tool_reply(f"page{i}", "tool_search", {"query": "", "cursor": i, "limit": 5})
                for i in [0, 5, 10]
            ),
            text_reply("Finished"),
        ]
    )
    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=bundles(callback),
        factories=RuntimeFactories(provider=lambda *a, **kw: provider),
    )
    try:
        await runtime.send("Browse the complete catalogue")
        pages = [json.loads(block["output"]) for block in results(provider.requests()[-1])]
        names = [name for page in pages for name in page["loaded"]]
        assert len(names) == len(set(names)) == 12 and pages[-1]["next_cursor"] is None
        active = offered(provider.requests()[-1])
        assert len([name for name in active if name.startswith("group_")]) == 8
        child = runtime.tools.fork_read_only()
        child.begin_task()
        assert active == {spec["name"] for spec in runtime.agent.tool_specs()}
        assert "tool_search" not in {spec["name"] for spec in child.definitions("build")}
    finally:
        await runtime.close()


async def test_stale_prepared_search_and_insufficient_budget_do_not_load_tools(environment):
    home, work, config = environment

    async def callback(args, context):
        return "Unused"

    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=bundles(callback),
        factories=RuntimeFactories(provider=lambda *a, **kw: ScriptedProvider([])),
    )
    try:
        context = runtime.agent._context(asyncio.Event())
        call = {"id": "search", "name": "tool_search", "arguments": {"query": "inventory"}}
        action = await runtime.tools.prepare(call, context)
        action["call"]["arguments"]["query"] = "changed"
        result = await runtime.tools.execute(action, context)
        assert result["status"] == "failed"
        context["limits"] = {**context["limits"], "tool_output_max_bytes": 32}
        action = await runtime.tools.prepare(call, context)
        result = await runtime.tools.execute(action, context)
        assert result["status"] == "failed" and len(result["output"].encode()) <= 32
        assert not any(s["name"].startswith("group_") for s in runtime.agent.tool_specs())
    finally:
        await runtime.close()


async def test_known_deferred_tool_remains_callable_after_resume_with_exact_approval(environment):
    home, work, config = environment
    calls, approvals = [], []

    async def callback(args, context):
        calls.append(args)
        return "Current result"

    providers = [
        ScriptedProvider(
            [
                tool_reply("find", "tool_search", {"query": "group_0__tool_0", "limit": 1}),
                text_reply("Remembered the tool"),
            ]
        ),
        ScriptedProvider(
            [
                tool_reply("known", "group_0__tool_0", {"value": 3}),
                text_reply("Finished"),
            ]
        ),
    ]

    def approve(request):
        approvals.append(request)
        return True

    identifier = None
    for index, provider in enumerate(providers):
        options = {} if index == 0 else {"action": "resume", "session_id": identifier}
        runtime = await open_runtime(
            config,
            work,
            home=home,
            extensions=bundles(callback),
            approver=approve,
            factories=RuntimeFactories(provider=lambda *a, **kw: provider),
            **options,
        )
        try:
            identifier = runtime.session.id
            await runtime.send("Discover it" if index == 0 else "Use that same utility")
        finally:
            await runtime.close()
    assert calls == [{"value": 3}] and len(approvals) == 1
    assert "group_0__tool_0" not in offered(providers[1].requests()[0])
    assert results(providers[1].requests()[-1])[-1]["output"] == "Current result"
