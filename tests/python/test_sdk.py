"""Public extensions reuse real sessions, approval policy and cancellation."""

import asyncio
import copy
from dataclasses import replace

import pytest

from gearfifth.config import default_config
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.sdk import API_VERSION, Command, Extension, Tool
from gearfifth.server import JsonServer


@pytest.fixture
def setup(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    config = default_config()
    config.update(mode="build", model={"provider": "scripted", "model": "fixture"})
    return home, work, config


def extension(**options):
    return Extension("sample", "1.0", API_VERSION, frozenset(), **options)


@pytest.mark.parametrize(
    "bad",
    [
        replace(extension(), api_version=2),
        replace(extension(), api_version=True),
        replace(extension(), capabilities=frozenset({"invented"})),
        replace(extension(), capabilities=frozenset({"tools"})),
        replace(extension(), name="../project"),
    ],
)
async def test_manifest_fails_before_provider_or_session_effects(setup, bad):
    home, work, config = setup
    called = []
    with pytest.raises(GearFifthError, match="API|capabilities|manifest"):
        await open_runtime(
            config,
            work,
            home=home,
            extensions=(bad,),
            factories=RuntimeFactories(provider=lambda *args, **kwargs: called.append(True)),
        )
    assert not called and not (home / ".gearfifth/sessions").exists()


@pytest.mark.parametrize(
    "mode,approve,executed",
    [("build", True, True), ("build", False, False), ("plan", True, False), ("tdd", True, False)],
)
async def test_tool_callback_only_runs_after_normal_policy_and_approval(
    setup, mode, approve, executed
):
    home, work, config = setup
    config["mode"] = mode
    calls, permissions, closed = [], [], []

    async def tool(args, context):
        assert context.workspace == work and context.mode == "build"
        calls.append(args)
        return "Extension result"

    async def close():
        closed.append(True)

    definition = Tool(
        "lookup",
        "Lookup through an extension",
        {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
        tool,
    )
    bundle = replace(extension(tools=(definition,), close=close), capabilities=frozenset({"tools"}))
    provider = ScriptedProvider(
        [
            tool_reply("call", "sample__lookup", {"query": "value"}),
            text_reply("Done"),
            text_reply("Done"),
        ]
    )

    def approval(request):
        permissions.append(request)
        assert not calls
        return approve

    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=(bundle,),
        approver=approval,
        factories=RuntimeFactories(provider=lambda *args, **kw: provider),
    )
    try:
        await runtime.send("Use the extension")
        assert bool(calls) == executed
        assert bool(permissions) == (mode == "build")
        assert calls == ([{"query": "value"}] if executed else [])
        offered = {t["name"] for t in provider.requests()[0]["tools"]}
        assert ("sample__lookup" in offered) == (mode == "build")
        assert runtime.status()["extensions"][0]["capabilities"] == ["tools"]
    finally:
        await runtime.close()
    assert closed == [True]


async def test_events_commands_and_provider_use_one_runtime_and_close_once(setup):
    home, work, config = setup
    observed, closed, instances = [], [], []

    class Provider(ScriptedProvider):
        async def close(self):
            closed.append(self)

    def provider(config, **options):
        value = Provider([text_reply("Model result")])
        instances.append(value)
        return value

    async def event(value):
        observed.append(copy.deepcopy(value))
        value.clear()  # Callback mutations cannot alter the journal or UI's event.

    async def command(argument, context):
        return f"Local {argument} in {context.mode}"

    bundle = replace(
        extension(
            provider=provider,
            on_event=event,
            commands=(Command("hello", "Local greeting", command),),
        ),
        capabilities=frozenset({"providers", "events", "commands"}),
    )

    async def factory(**options):
        return await open_runtime(**options, extensions=(bundle,))

    packets = []

    async def emit(packet):
        packets.append(packet)

    server = JsonServer(
        emit,
        home=home,
        factory=factory,
        resolver=lambda *args, **kw: {"config": config, "workspace": work, "home": home},
    )
    await server.dispatch("open", {})
    identifier = server.runtime.session.id
    try:
        local = await server.dispatch("command", {"text": "/sample:hello reader"})
        assert "Local reader in build" in local["text"]
        assert not instances[0].requests()
        assert "/sample:hello" in (await server.dispatch("command", {"text": "/help"}))["text"]
        report = await server.dispatch("send", {"text": "Hello"})
        assert report["stop"] == "completed" and report["final_text"] == "Model result"
        assert any(e.get("kind", {}).get("type") == "user_message" for e in observed)
        assert all(p["event"] for p in packets if "event" in p)
    finally:
        await server.close()
        await server.close()
    assert closed == instances
    assert (home / ".gearfifth/sessions" / f"{identifier}.jsonl").stat().st_size > 0


async def test_cancelled_extension_tool_is_not_retried_and_records_uncertainty(setup):
    home, work, config = setup
    entered, stopped = asyncio.Event(), asyncio.Event()
    calls = []

    async def tool(args, context):
        calls.append(args)
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    definition = Tool(
        "slow",
        "Cancellable operation",
        {"type": "object", "properties": {}, "additionalProperties": False},
        tool,
    )
    bundle = replace(extension(tools=(definition,)), capabilities=frozenset({"tools"}))
    provider = ScriptedProvider([tool_reply("slow", "sample__slow", {})])
    events, cancel = [], asyncio.Event()
    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=(bundle,),
        factories=RuntimeFactories(provider=lambda *args, **kw: provider),
        approver=lambda request: True,
        event_sink=events.append,
    )
    task = asyncio.create_task(runtime.send("Run", cancel=cancel))
    try:
        await asyncio.wait_for(entered.wait(), 3)
        cancel.set()
        report = await asyncio.wait_for(task, 3)
        assert report["stop"] == "cancelled" and stopped.is_set() and len(calls) == 1
        result = next(
            e["kind"]["result"] for e in events if e.get("kind", {}).get("type") == "tool_finished"
        )
        assert result["status"] == "failed" and result["error"]["side_effect"] == "possible"
    finally:
        await runtime.close()


async def test_passive_events_extension_adds_no_model_request_overhead(setup):
    home, work, config = setup
    providers = []

    async def observer(event):
        pass

    for extensions in (
        (),
        (replace(extension(on_event=observer), capabilities=frozenset({"events"})),),
    ):
        provider = ScriptedProvider([text_reply("same")])
        providers.append(provider)
        runtime = await open_runtime(
            config,
            work,
            home=home,
            extensions=extensions,
            factories=RuntimeFactories(provider=lambda *args, **kw: provider),
        )
        try:
            assert (await runtime.send("Same task"))["stop"] == "completed"
        finally:
            await runtime.close()
    assert providers[0].requests() == providers[1].requests()


async def test_tool_stale_action_arguments_and_output_bounds(setup):
    home, work, config = setup
    config["limits"]["tool_output_max_bytes"] = 128
    calls = []

    async def tool(args, context):
        calls.append(args)
        return "large output " * 1000

    definition = Tool(
        "count",
        "Accept a numeric argument",
        {
            "type": "object",
            "properties": {"value": {"type": "number"}},
            "required": ["value"],
            "additionalProperties": False,
        },
        tool,
    )
    bundle = replace(extension(tools=(definition,)), capabilities=frozenset({"tools"}))
    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=(bundle,),
        factories=RuntimeFactories(provider=lambda *args, **kw: ScriptedProvider([])),
    )
    context = runtime.agent._context(asyncio.Event())
    context["approved"] = True
    call = {"id": "one", "name": "sample__count", "arguments": {"value": 1.25}}
    try:
        action = await runtime.tools.prepare(call, context)
        stale = copy.deepcopy(action)
        stale["call"]["arguments"]["value"] = 2
        assert (await runtime.tools.execute(stale, context))["status"] == "failed"
        assert not calls
        for value in (True, float("nan"), "1.25"):
            with pytest.raises(GearFifthError):
                await runtime.tools.prepare({**call, "arguments": {"value": value}}, context)
        result = await runtime.tools.execute(action, context)
        assert result["truncated"] and len(result["output"].encode()) <= 128
        assert calls == [{"value": 1.25}]
        with pytest.raises(GearFifthError, match="version/schema"):
            await runtime.tools.prepare(
                {**call, "arguments": {"value": 1.25, "_binding": "stale"}}, context
            )
    finally:
        await runtime.close()


async def test_role_providers_and_startup_observer_failure_close_owned_resources_once(setup):
    home, work, config = setup
    config["model_roles"] = {
        "planner": {"model": "planner-fixture"},
        "reviewer": {"model": "reviewer-fixture"},
    }
    instances, closed, cleaned = [], [], []

    class Provider(ScriptedProvider):
        async def close(self):
            closed.append(self)

    def provider(config, **options):
        value = Provider([])
        instances.append(value)
        return value

    async def event(value):
        raise RuntimeError("private credential MUST_NOT_APPEAR")

    async def close():
        cleaned.append(True)

    bundle = replace(
        extension(provider=provider, on_event=event, close=close),
        capabilities=frozenset({"providers", "events"}),
    )
    with pytest.raises(GearFifthError, match="Extension callback failed") as error:
        await open_runtime(config, work, home=home, extensions=(bundle,))
    assert "MUST_NOT_APPEAR" not in str(error.value)
    assert len(instances) == 3 and set(closed) == set(instances) and len(closed) == 3
    assert cleaned == [True]


async def test_extension_command_deadline_and_stop_keep_shared_session_usable(setup):
    home, work, config = setup
    entered, stopped = asyncio.Event(), asyncio.Event()

    async def slow(argument, context):
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    bundle = replace(
        extension(commands=(Command("slow", "Wait for cancellation", slow, timeout_ms=100),)),
        capabilities=frozenset({"commands"}),
    )

    async def factory(**options):
        return await open_runtime(
            **options,
            extensions=(bundle,),
            factories=RuntimeFactories(
                provider=lambda *args, **kw: ScriptedProvider([text_reply("Still works")])
            ),
        )

    async def emit(packet):
        pass

    server = JsonServer(
        emit,
        home=home,
        factory=factory,
        resolver=lambda *args, **kw: {"config": config, "workspace": work, "home": home},
    )
    await server.dispatch("open", {})
    try:
        result = await server.dispatch("command", {"text": "/sample:slow"})
        assert "timed out" in result["text"] and stopped.is_set()
        entered.clear()
        stopped.clear()
        task = asyncio.create_task(server.dispatch("command", {"text": "/sample:slow"}))
        await asyncio.wait_for(entered.wait(), 3)
        await server.dispatch("cancel", {})
        result = await asyncio.wait_for(task, 3)
        assert "cancelled" in result["text"] and stopped.is_set()
        assert (await server.dispatch("send", {"text": "Continue"}))["final_text"] == "Still works"
    finally:
        await server.close()


async def test_optional_null_arguments_are_left_out_of_the_callback(setup):
    home, work, config = setup
    received = []

    async def tool(args, context):
        received.append(args)
        return "ok"

    schema = {
        "type": "object",
        "properties": {"label": {"type": "string", "maxLength": 10}},
        "required": [],
        "additionalProperties": False,
    }
    definition = Tool("lookup", "Lookup", schema, tool)
    provider = ScriptedProvider(
        [tool_reply("call", "sample__lookup", {"label": None}), text_reply("Done")]
    )
    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=(
            Extension("sample", "1.0", API_VERSION, frozenset({"tools"}), tools=(definition,)),
        ),
        factories=RuntimeFactories(provider=lambda *args, **kwargs: provider),
        approver=lambda request: True,
    )
    try:
        await runtime.send("Look")
    finally:
        await runtime.close()
    assert received == [{}]


@pytest.mark.parametrize(
    "rule,required",
    [
        ({"type": "integer", "default": "two"}, False),
        ({"type": "number", "default": True}, False),
        ({"type": "string", "default": None}, True),
        ({"enum": ["red", "blue"], "default": "green"}, False),
        ({"type": "array", "maxItems": 1, "default": [1, 2]}, False),
    ],
)
async def test_unusable_top_level_default_fails_before_provider_and_session(setup, rule, required):
    home, work, config = setup
    started = []

    async def callback(args, context):
        pytest.fail("Registration should finish before a callback can run")

    def provider(*args, **kwargs):
        started.append(True)
        return ScriptedProvider([])

    schema = {
        "type": "object",
        "properties": {"value": rule},
        "required": ["value"] if required else [],
        "additionalProperties": False,
    }
    definition = Tool("lookup", "Lookup", schema, callback, defer_loading=True)
    bundle = replace(extension(tools=(definition,)), capabilities=frozenset({"tools"}))
    with pytest.raises(GearFifthError, match='invalid default for "value"') as failure:
        runtime = await open_runtime(
            config,
            work,
            home=home,
            extensions=(bundle,),
            factories=RuntimeFactories(provider=provider),
        )
        await runtime.close()
    assert failure.value.code == "invalid_arguments"
    assert not started and not (home / ".gearfifth/sessions").exists()


async def test_defaults_preserve_optional_omission_and_callback_owned_nested_rules(setup):
    home, work, config = setup
    received = []

    async def callback(args, context):
        received.append(args)
        return "ok"

    schema = {
        "type": "object",
        "properties": {
            "scope": {"type": "string"},
            "count": {"type": "integer", "default": 3},
            "label": {"type": "string", "default": None},
            "variant": {"type": ["string", "null"], "default": "auto"},
            "tags": {"type": "array", "items": {"type": "integer"}, "default": ["owner-checked"]},
        },
        "required": ["scope"],
        "additionalProperties": False,
    }
    definition = Tool("lookup", "Lookup", schema, callback)
    bundle = replace(extension(tools=(definition,)), capabilities=frozenset({"tools"}))
    provider = ScriptedProvider(
        [tool_reply("call", "sample__lookup", {"scope": "local", "label": None}), text_reply("OK")]
    )
    runtime = await open_runtime(
        config,
        work,
        home=home,
        extensions=(bundle,),
        factories=RuntimeFactories(provider=lambda *args, **kwargs: provider),
        approver=lambda request: True,
    )
    try:
        await runtime.send("Use the extension")
        assert runtime.tools.spec("sample__lookup")["input_schema"] == schema
        assert received == [{"scope": "local"}]
    finally:
        await runtime.close()
