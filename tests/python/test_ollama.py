"""Ollama's own chat route: wire shapes, the window Gear Fifth sets, and old configs.

Everything runs against loopback imitations (``loopback_models``); nothing here
contacts Ollama's real address.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from loopback_models import ModelServer, Ndjson, OllamaImitation, reply

from gearfifth.config import load_config
from gearfifth.protocol import GearFifthError
from gearfifth.providers import OllamaProvider, OpenAiCompatProvider, create_provider
from gearfifth.providers.common import ModelOptions, RetryPolicy
from gearfifth.providers.ollama import (
    DEFAULT_WINDOW,
    NdjsonParser,
    planned_window,
    request_body,
    think_value,
)
from gearfifth.providers.registry import resolve_connection


def request(**extra) -> dict:
    return {
        "model": "m",
        "system": "Be brief.",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        "tools": [{"name": "read", "description": "Read", "input_schema": {"type": "object"}}],
        **extra,
    }


async def collect(provider, body=None) -> list[dict]:
    return [item async for item in provider.stream(body or request())]


def native(url: str, **options) -> OllamaProvider:
    return OllamaProvider(
        "ollama",
        url + "/v1",
        None,
        "m",
        retry=RetryPolicy(max_attempts=1),
        options=ModelOptions(**options),
    )


# ------------------------------------------------------------------ wire shapes


async def test_a_streamed_reply_maps_to_text_reasoning_calls_usage_and_stop():
    lines = Ndjson(
        [
            {"message": {"role": "assistant", "thinking": "look at "}, "done": False},
            {"message": {"role": "assistant", "thinking": "a.py"}, "done": False},
            {"message": {"role": "assistant", "content": "Read"}, "done": False},
            {"message": {"role": "assistant", "content": "ing."}, "done": False},
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"index": 0, "name": "read", "arguments": {"path": "a.py"}}},
                        {"id": "x1", "function": {"name": "list", "arguments": {}}},
                    ],
                },
                "done": False,
            },
            {
                "message": {"role": "assistant", "content": ""},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": 120,
                "prompt_eval_cached_count": 0,
                "eval_count": 30,
            },
        ]
    )
    async with ModelServer({("POST", "/api/chat"): reply(200, lines)}) as server:
        events = await collect(native(server.url, context_window=8192))
    assert [e["text"] for e in events if e["type"] == "text_delta"] == ["Read", "ing."]
    calls = [e["call"] for e in events if e["type"] == "tool_call"]
    assert calls == [
        {"id": "call_0", "name": "read", "arguments": {"path": "a.py"}},
        {"id": "x1", "name": "list", "arguments": {}},
    ]
    (content,) = [e["blocks"] for e in events if e["type"] == "content"]
    assert content[0] == {
        "type": "thinking",
        "thinking": "look at a.py",
        "signature": "",
        "field": "thinking",
    }
    assert [block["type"] for block in content] == ["thinking", "text", "tool_use", "tool_use"]
    (usage,) = [e["usage"] for e in events if e["type"] == "usage"]
    assert usage == {"input_tokens": 120, "output_tokens": 30, "cache_read_tokens": 0}
    assert events[-1] == {"type": "done", "stop": {"kind": "tool_use"}}


@pytest.mark.parametrize(
    ("reason", "stop"),
    [
        ("stop", {"kind": "end_turn"}),
        ("length", {"kind": "max_tokens"}),
        ("unload", {"kind": "other", "reason": "unload"}),
    ],
)
async def test_done_reasons_map_to_stops(reason, stop):
    lines = Ndjson([{"message": {"content": "x"}, "done": True, "done_reason": reason}])
    async with ModelServer({("POST", "/api/chat"): reply(200, lines)}) as server:
        events = await collect(native(server.url, context_window=8192))
    assert events[-1] == {"type": "done", "stop": stop}


def test_lines_are_framed_across_chunks_and_bounded():
    parser = NdjsonParser(max_line=64)
    first = parser.push(b'{"a": 1}\n\n{"b"')
    assert [event.data for event in first] == ['{"a": 1}']
    assert [event.data for event in parser.push(b": 2}\r\n")] == ['{"b": 2}']
    assert [event.data for event in parser.push(b'{"c": 3}')] == []
    assert [event.data for event in parser.finish()] == ['{"c": 3}']
    long = NdjsonParser(max_line=8)
    with pytest.raises(GearFifthError, match="larger than the limit"):
        long.push(b"x" * 9)


async def test_an_error_line_after_content_ends_the_reply_without_a_retry():
    lines = Ndjson(
        [
            {"message": {"content": "partial"}, "done": False},
            {"error": "an error was encountered while running the model"},
        ]
    )
    async with ModelServer({("POST", "/api/chat"): reply(200, lines)}) as server:
        provider = native(server.url, context_window=8192)
        provider.retry = RetryPolicy(max_attempts=3, base_delay=0, max_delay=0)
        with pytest.raises(GearFifthError) as caught:
            await collect(provider)
        assert server.paths().count("POST /api/chat") == 1
    assert caught.value.code == "provider_protocol"
    assert "an error was encountered while running the model" in caught.value.message


async def test_refusals_say_what_to_check():
    tools = {"error": "registry.ollama.ai/library/gemma:2b does not support tools"}
    async with ModelServer({("POST", "/api/chat"): reply(400, tools)}) as server:
        with pytest.raises(GearFifthError) as caught:
            await collect(native(server.url, context_window=8192, tool_hint="pick another"))
    assert caught.value.code == "provider_bad_request"
    assert caught.value.message.endswith(
        "This server may lack tool calls for this model: pick another"
    )
    missing = {"error": "model 'm' not found, try pulling it first"}
    async with ModelServer({("POST", "/api/chat"): reply(404, missing)}) as server:
        with pytest.raises(GearFifthError) as caught:
            await collect(native(server.url, context_window=8192))
    assert "does not know this model" in caught.value.message
    assert "try pulling it first" in caught.value.message


async def test_a_refused_connection_says_ollama_does_not_answer():
    server = ModelServer({})
    await server.__aenter__()
    port = server.port
    await server.__aexit__()
    provider = native(f"http://127.0.0.1:{port}", context_window=8192)
    with pytest.raises(GearFifthError) as caught:
        await collect(provider)
    assert caught.value.message.startswith("Ollama does not answer; start it with `ollama serve`.")
    assert str(caught.value) == caught.value.message


def test_the_request_body_uses_ollamas_own_message_shapes():
    history = [
        {"role": "user", "content": [{"type": "text", "text": "fix a.py"}]},
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "first look", "signature": "", "field": "x"},
                {"type": "text", "text": "Looking."},
                {"type": "tool_use", "id": "g5_call_1", "name": "read", "arguments": {"path": "a"}},
                {"type": "tool_use", "id": "g5_call_2", "name": "grep", "arguments": "{bad"},
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "call_id": "g5_call_1", "output": "text"},
                {"type": "tool_result", "call_id": "g5_call_2", "output": "no", "is_error": True},
            ],
        },
    ]
    body = request_body(request(messages=history), task_reasoning=True)
    assert body["messages"] == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "fix a.py"},
        {
            "role": "assistant",
            "content": "Looking.",
            "thinking": "first look",
            "tool_calls": [
                {
                    "type": "function",
                    "function": {"index": 0, "name": "read", "arguments": {"path": "a"}},
                },
                {
                    "type": "function",
                    "function": {
                        "index": 1,
                        "name": "grep",
                        "arguments": {"INVALID_JSON": "{bad"},
                    },
                },
            ],
        },
        {"role": "tool", "content": "text", "tool_name": "read"},
        {"role": "tool", "content": "ERROR: no", "tool_name": "grep"},
    ]
    assert body["tools"] == [
        {
            "type": "function",
            "function": {"name": "read", "description": "Read", "parameters": {"type": "object"}},
        }
    ]
    assert body["stream"] is True
    # Without the setting, no reasoning goes back.
    assert "thinking" not in request_body(request(messages=history))["messages"][2]


def test_options_carry_the_window_limits_thinking_and_keep_alive():
    provider = OllamaProvider(
        "ollama",
        "http://127.0.0.1:9/v1",
        None,
        "m",
        effort="high",
        options=ModelOptions(
            context_window=24576, max_output_tokens=2048, temperature=0.2, keep_alive="10m"
        ),
    )
    body = provider.body(request())
    assert body["options"] == {"num_ctx": 24576, "num_predict": 2048, "temperature": 0.2}
    assert body["think"] == "high" and body["keep_alive"] == "10m"
    plain = OllamaProvider("ollama", "http://127.0.0.1:9/v1", None, "m").body(request())
    assert plain["options"] == {"num_ctx": DEFAULT_WINDOW}
    assert "think" not in plain and "keep_alive" not in plain
    quiet = OllamaProvider(
        "ollama",
        "http://127.0.0.1:9/v1",
        None,
        "m",
        effort="high",
        options=ModelOptions(send_effort=False),
    )
    assert "think" not in quiet.body(request())


def test_efforts_map_to_the_thinking_values_a_model_lists():
    assert think_value(None, ["low", "high"]) is None
    assert think_value("none", None) is False
    assert think_value("high", None) == "high"
    assert think_value("xhigh", None) is True
    assert think_value("medium", ["low", "medium", "high"]) == "medium"
    assert think_value("xhigh", ["low", "medium", "high"]) == "high"
    assert think_value("minimal", ["low", "medium", "high"]) == "low"
    assert think_value("high", [False, True]) is True
    assert think_value("high", [False]) is None


# ------------------------------------------------------------- the window


def test_the_planned_window_is_the_trained_one_capped_unless_declared_or_loaded_larger():
    assert planned_window(None, None, None) == DEFAULT_WINDOW == 32768
    assert planned_window(None, 8192, None) == 8192
    assert planned_window(None, 131072, 4096) == 32768
    assert planned_window(None, 131072, 65536) == 65536
    assert planned_window(None, 40960, 65536) == 32768
    assert planned_window(4096, 131072, 65536) == 4096


async def test_the_window_is_read_once_and_sent_the_same_on_every_request():
    imitation = OllamaImitation(lambda kept, body: {"text": "ok"}, trained=131072)
    async with ModelServer(imitation.routes()) as server:
        provider = native(server.url)
        await provider.prepare()
        assert provider.capabilities()["context_window"] == 32768
        status = provider.window_status()
        assert (status["requested"], status["reported"]) == (32768, None)
        for _ in range(3):
            assert (await collect(provider))[-1]["type"] == "done"
        assert server.paths().count("POST /api/show") == 1
        assert server.paths().count("GET /api/ps") == 2  # before the first task and after
    assert imitation.options == [{"num_ctx": 32768}] * 3
    assert imitation.loads == 1 and imitation.truncated == 0
    status = provider.window_status()
    assert (status["window"], status["requested"], status["reported"]) == (32768, 32768, 32768)
    assert status["trained"] == 131072 and provider.window_notice() is None


async def test_a_model_loaded_with_a_larger_window_keeps_it_without_a_reload():
    imitation = OllamaImitation(lambda kept, body: {"text": "ok"}, trained=131072)
    imitation.loaded, imitation.loads = 65536, 1
    async with ModelServer(imitation.routes()) as server:
        provider = native(server.url)
        await collect(provider)
        assert server.paths().count("GET /api/ps") == 1  # already known, nothing to confirm
    assert imitation.options == [{"num_ctx": 65536}] and imitation.loads == 1
    assert provider.window_status()["reported"] == 65536


async def test_without_model_details_the_default_window_is_asked_for():
    async with ModelServer(
        {("POST", "/api/chat"): reply(200, Ndjson([{"message": {}, "done": True}]))}
    ) as server:
        provider = native(server.url)
        await collect(provider)
        sent = [seen.body for seen in server.requests if seen.path == "/api/chat"]
    assert sent[0]["options"] == {"num_ctx": DEFAULT_WINDOW}
    assert provider.trained is None and provider.capabilities()["context_window"] == 32768


async def test_a_declared_window_is_asked_for_and_wins():
    imitation = OllamaImitation(lambda kept, body: {"text": "ok"}, trained=131072)
    async with ModelServer(imitation.routes()) as server:
        provider = native(server.url, context_window=4096)
        await provider.prepare()
        await collect(provider)
    assert imitation.options == [{"num_ctx": 4096}]
    assert provider.capabilities()["context_window"] == 4096
    notice = provider.window_notice()
    assert notice.startswith("ollama/m runs with a 4,096-token context window;")
    assert "remove context_window for this model from your configuration" in notice


async def test_a_small_trained_window_is_said_with_its_cause():
    imitation = OllamaImitation(lambda kept, body: {"text": "ok"}, trained=8192)
    async with ModelServer(imitation.routes()) as server:
        provider = native(server.url)
        await provider.prepare()
    assert provider.num_ctx == 8192
    assert provider.window_notice().endswith(
        "The model was trained for only 8,192 tokens; choose one with a larger window."
    )


async def test_effort_follows_the_levels_ollama_lists_for_the_model():
    imitation = OllamaImitation(
        lambda kept, body: {"text": "ok"},
        thinking={"values": ["low", "medium", "high"], "default": "medium"},
    )
    async with ModelServer(imitation.routes()) as server:
        provider = OllamaProvider("ollama", server.url + "/v1", None, "m", effort="xhigh")
        await collect(provider)
        (sent,) = [seen.body for seen in server.requests if seen.path == "/api/chat"]
    assert sent["think"] == "high"


# ---------------------------------------------------------- configurations

DEFAULT = "http://localhost:11434/v1"


def configured(tmp_path: Path, text: str, **overrides) -> dict:
    home, workspace = tmp_path / "home", tmp_path / "work"
    (home / ".gearfifth").mkdir(parents=True, exist_ok=True)
    workspace.mkdir(exist_ok=True)
    (home / ".gearfifth/config.toml").write_text(text)
    return load_config(workspace, overrides or None, home=home)


@pytest.mark.parametrize(
    ("text", "overrides", "api"),
    [
        # The single-server form, at the usual address and at addresses users declare.
        ('provider = "ollama"\nmodel = "qwen3:8b"\n', {}, "ollama"),
        (f'provider = "ollama"\nmodel = "qwen3:8b"\nendpoint = "{DEFAULT}"\n', {}, "ollama"),
        (
            'provider = "ollama"\nmodel = "qwen3:8b"\nendpoint = "http://127.0.0.1:11434/v1"\n',
            {},
            "chat",
        ),
        ("", {"provider": "ollama", "model": "qwen3:8b"}, "ollama"),
        # A [providers.ollama] table, as setup writes it and as users write it.
        ('model = "ollama/qwen3:8b"\n[providers.ollama]\n', {}, "ollama"),
        ('model = "ollama/qwen3:8b"\n[providers.ollama]\npreset = "ollama"\n', {}, "ollama"),
        (
            'model = "ollama/qwen3:8b"\n[providers.ollama]\npreset = "ollama"\n'
            '[providers.ollama.models."qwen3:8b"]\ncontext_window = 4096\n'
            "parallel_tool_calls = true\nreplay_reasoning = true\n",
            {},
            "ollama",
        ),
        ('model = "local/qwen3:8b"\n[providers.local]\npreset = "ollama"\n', {}, "ollama"),
        (
            'model = "ollama/qwen3:8b"\n[providers.ollama]\n'
            'endpoint = "https://ollama.example.test/v1"\n',
            {},
            "chat",
        ),
        ('model = "ollama/qwen3:8b"\n[providers.ollama]\napi = "chat"\n', {}, "chat"),
        ('model = "ollama/qwen3:8b"\n[providers.ollama]\nstream_usage = false\n', {}, "chat"),
        (
            'model = "ollama/qwen3:8b"\n[providers.ollama]\nmax_tokens_field = "max_tokens"\n',
            {},
            "chat",
        ),
        (
            'model = "ollama/qwen3:8b"\n[providers.ollama]\napi = "ollama"\n'
            'endpoint = "http://127.0.0.1:11500/v1"\nkeep_alive = "30m"\n',
            {},
            "ollama",
        ),
        # Any other server at Ollama's address keeps the OpenAI-compatible route.
        (
            f'provider = "openai-compatible"\nmodel = "qwen3:8b"\nendpoint = "{DEFAULT}"\n',
            {},
            "chat",
        ),
    ],
)
def test_every_existing_ollama_config_form_still_loads_and_picks_its_route(
    tmp_path, text, overrides, api
):
    config = configured(tmp_path, text, **overrides)
    connection = resolve_connection(config)
    assert connection.api == api
    provider = create_provider(config, env=lambda name: None)
    assert type(provider) is (OllamaProvider if api == "ollama" else OpenAiCompatProvider)
    # Saved sessions keep matching: the recorded address is the same either way.
    assert provider.info()["endpoint"] == connection.endpoint
    if "openai-compatible" in text:
        assert connection.preset is None and not provider.options.replay_task_reasoning


def test_a_resumed_session_at_the_usual_address_takes_ollamas_own_route():
    # resumed_config puts the session's recorded model, with its address, back.
    config = {"model": {"provider": "ollama", "model": "m", "endpoint": DEFAULT}}
    assert resolve_connection(config).api == "ollama"


@pytest.mark.parametrize("value", ["5m", "1h30m", "0", "-1s", 300, -1, 0])
def test_keep_alive_takes_ollamas_durations(tmp_path, value):
    text = 'model = "ollama/m"\n[providers.ollama]\nkeep_alive = ' + json.dumps(value) + "\n"
    provider = create_provider(configured(tmp_path, text), env=lambda name: None)
    assert provider.body(request())["keep_alive"] == value


@pytest.mark.parametrize(
    ("table", "message"),
    [
        ('keep_alive = "soon"', 'use a duration such as "10m"'),
        ("keep_alive = 1.5", 'use a duration such as "10m"'),
        ('api = "chat"\nkeep_alive = "5m"', 'only api = "ollama" uses this setting'),
        ('api = "ollama"\nstream_usage = false', 'only api = "chat" uses this setting'),
    ],
)
def test_settings_for_the_other_route_are_refused_by_name(tmp_path, table, message):
    with pytest.raises(GearFifthError, match=message):
        configured(tmp_path, f'model = "ollama/m"\n[providers.ollama]\n{table}\n')


def test_local_presets_keep_reasoning_within_a_task_and_hosted_ones_do_not(tmp_path):
    local = create_provider(
        configured(tmp_path, 'model = "llamacpp/m"\n[providers.llamacpp]\n'), env=lambda n: None
    )
    assert local.options.replay_task_reasoning and not local.options.replay_reasoning
    off = configured(
        tmp_path,
        'model = "llamacpp/m"\n[providers.llamacpp]\n'
        "[providers.llamacpp.models.m]\nreplay_reasoning = false\n",
    )
    off = create_provider(off, env=lambda n: None)
    assert not off.options.replay_task_reasoning and not off.options.replay_reasoning
    hosted = create_provider(
        configured(tmp_path, 'model = "openrouter/m"\n[providers.openrouter]\n'),
        env=lambda n: "router-key",
    )
    assert not hosted.options.replay_task_reasoning and not hosted.options.replay_reasoning


async def test_the_chat_route_still_works_for_an_ollama_at_a_declared_address(tmp_path):
    imitation = OllamaImitation(lambda kept, body: {"text": "fine"})
    async with ModelServer(imitation.routes()) as server:
        text = f'model = "ollama/m"\n[providers.ollama]\nendpoint = "{server.url}/v1"\n'
        provider = create_provider(configured(tmp_path, text), env=lambda n: None)
        events = await collect(provider, request(tools=[]))
        assert "POST /v1/chat/completions" in server.paths()
        assert "POST /api/chat" not in server.paths()
    assert "".join(e["text"] for e in events if e["type"] == "text_delta") == "fine"
    # Ollama's OpenAI-compatible route cannot set the window: the default applies.
    assert imitation.loaded == 4096 and provider.capabilities()["context_window"] == 4096


def test_the_native_adapter_needs_no_running_server_to_be_built():
    provider = OllamaProvider("ollama", DEFAULT, None, "m")
    assert provider.info() == {"provider": "ollama", "model": "m", "endpoint": DEFAULT}
    assert "context_window" not in provider.capabilities()
    assert provider.window_notice() is None


def test_setup_saves_no_window_for_ollamas_own_route_and_keeps_saving_it_elsewhere():
    from gearfifth.model_setup import ModelInfo, Server, plan_choice

    loaded = ModelInfo("qwen3:8b", 4096, True, True)
    text, reference, _, added = plan_choice("", Server("ollama", "Ollama", DEFAULT, True), loaded)
    assert reference == "ollama/qwen3:8b" and "context_window" not in text and not added
    assert text == 'model = "ollama/qwen3:8b"\n\n[providers.ollama]\npreset = "ollama"\n'
    elsewhere = Server("ollama", "Ollama", "http://127.0.0.1:5555/v1", True)
    text, _, _, added = plan_choice("", elsewhere, loaded)
    assert "context_window = 4096" in text and added
