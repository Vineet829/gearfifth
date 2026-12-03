"""Observable wire, recovery, and credential contracts of the provider adapters."""

import asyncio
import copy
import json

import httpx
import pytest
from loopback_models import ModelServer, chat_chunks, reply

from gearfifth.protocol import GearFifthError
from gearfifth.providers import create_provider
from gearfifth.providers.anthropic import AnthropicProvider, AnthropicStream
from gearfifth.providers.anthropic import request_body as anthropic_body
from gearfifth.providers.common import (
    ModelOptions,
    RetryPolicy,
    check_base_url,
    context_overflow,
    looks_like_tool_markup,
    redact_error,
    replayed_arguments,
    status_error,
    thinking_mismatch,
    tool_arguments,
)
from gearfifth.providers.openai import ChatStream, OpenAiCompatProvider
from gearfifth.providers.openai import request_body as chat_body
from gearfifth.providers.presets import PRESETS
from gearfifth.providers.responses import ResponsesProvider, ResponsesStream
from gearfifth.providers.responses import request_body as responses_body
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.providers.sse import SseEvent, SseParser


def request():
    return {
        "model": "test-model",
        "system": "be brief",
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "fix the test"}]},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "reason", "signature": "opaque"},
                    {"type": "text", "text": "reading"},
                    {"type": "tool_use", "id": "c1", "name": "read", "arguments": {"path": "a.py"}},
                ],
            },
            {
                "role": "user",
                "content": [
                    {"type": "tool_result", "call_id": "c1", "output": "missing", "is_error": True}
                ],
            },
        ],
        "tools": [
            {"name": "read", "description": "Read a file", "input_schema": {"type": "object"}}
        ],
        "max_output_tokens": 800,
        "temperature": 0,
    }


def event(value, kind=None):
    return SseEvent(kind, json.dumps(value))


def sse(*values):
    return b"".join(b"data: " + json.dumps(value).encode() + b"\n\n" for value in values)


def test_request_wire_formats_and_reasoning_replay():
    source = request()
    saved = copy.deepcopy(source)
    chat = chat_body(source, "max_completion_tokens")
    assert chat["messages"][0] == {"role": "system", "content": "be brief"}
    assert chat["messages"][2]["tool_calls"][0]["function"]["arguments"] == '{"path":"a.py"}'
    assert chat["messages"][-1] == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": "ERROR: missing",
    }
    assert chat["max_completion_tokens"] == 800
    assert chat["stream_options"] == {"include_usage": True}
    anthropic = anthropic_body(source)
    assert anthropic["messages"][1]["content"][0] == source["messages"][1]["content"][0]
    assert anthropic["messages"][-1]["content"][-1]["cache_control"] == {"type": "ephemeral"}
    assert anthropic["system"][0]["cache_control"] == anthropic["tools"][-1]["cache_control"]
    responses = responses_body(source)
    assert responses["store"] is False
    assert responses["include"] == ["reasoning.encrypted_content"]
    assert responses["input"][1] == {
        "type": "reasoning",
        "summary": [{"type": "summary_text", "text": "reason"}],
        "encrypted_content": "opaque",
    }
    assert responses["tools"][0]["strict"] is False
    assert responses["input"][-1]["output"] == "ERROR: missing"
    assert source == saved
    later = copy.deepcopy(source)
    later["messages"].append({"role": "assistant", "content": [{"type": "text", "text": "done"}]})
    assert responses_body(later)["prompt_cache_key"] == responses["prompt_cache_key"]
    later["system"] = "changed"
    assert responses_body(later)["prompt_cache_key"] != responses["prompt_cache_key"]


@pytest.mark.parametrize(
    "text,expected",
    [("", {}), (" \n", {}), ('{"x":1}', {"x": 1}), ('{"a":', '{"a":'), ("NaN", "NaN")],
)
def test_tool_argument_decoding(text, expected):
    assert tool_arguments(text) == expected


def test_deep_argument_bounds_and_invalid_replay():
    def nested(n):
        return '{"x":' + "[" * n + "0" + "]" * n + "}"

    assert isinstance(tool_arguments(nested(63)), dict)
    assert isinstance(tool_arguments(nested(64)), str)
    assert isinstance(tool_arguments(nested(2000)), str)
    assert replayed_arguments([1, 2]) == {"INVALID_JSON": "[1,2]"}
    assert replayed_arguments("broken") == {"INVALID_JSON": "broken"}


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://evil.example",
        "https://u:secret@example.org",
        "https://example.org?",
        "https://example.org#",
        "http://localhost.evil.org",
        "http://127.0.0.1.nip.io",
        "file:///tmp/a",
        "https://example.org\n",
        "https://example.org\\@127.0.0.1",
    ],
)
def test_unsafe_endpoint_rejected_without_echoing_credentials(endpoint):
    with pytest.raises(GearFifthError) as caught:
        check_base_url(endpoint)
    assert "secret" not in caught.value.message


@pytest.mark.parametrize(
    "source,normal",
    [
        ("HTTP://LOCALHOST:11434/v1/", "http://localhost:11434/v1"),
        ("HTTPS://Api.Example.com:443/v1", "https://api.example.com/v1"),
        ("http://127.1.2.3:8080/v1", "http://127.1.2.3:8080/v1"),
        ("http://[::1]:8080", "http://[::1]:8080"),
    ],
)
def test_endpoint_normalization(source, normal):
    assert check_base_url(source) == normal


def test_error_redaction_including_cut_key():
    key = "sk-test-0123456789"
    error = status_error(400, "x" * 490 + key)
    redacted = redact_error(error, key)
    assert "sk-test" not in redacted.message
    assert redacted.message.endswith("<redacted>…")
    assert (
        redact_error(GearFifthError("provider_auth", "bad key k9"), "k9").message
        == "bad key <redacted>"
    )


def test_context_and_thinking_recovery_are_specific():
    assert context_overflow("context_length_exceeded", "other")
    assert not context_overflow(None, "quoted text: prompt is too long")
    message = (
        "Invalid `signature` in `thinking` block. The block is bound to a different conversation."
    )
    assert thinking_mismatch("messages.1.content.2: " + message)
    assert not thinking_mismatch("tools.0: " + message)
    assert (
        status_error(400, json.dumps({"error": {"message": message}})).code
        == "provider_thinking_mismatch"
    )
    assert status_error(500, "prompt is too long").code == "provider_overloaded"


def test_sse_handles_every_byte_boundary_and_crlf():
    raw = "\ufeffevent: message\r\ndata: héllo\rdata: world\r\n\r\n: ping\n\ndata:\n\n".encode()
    expected = [SseEvent("message", "héllo\nworld"), SseEvent(None, "")]
    for boundary in range(len(raw) + 1):
        parser = SseParser()
        assert (
            parser.push(raw[:boundary]) + parser.push(raw[boundary:]) + parser.finish() == expected
        )
    parser = SseParser()
    result = []
    for byte in raw:
        result.extend(parser.push(bytes([byte])))
    assert result + parser.finish() == expected


def test_sse_yields_earlier_events_before_limit_error():
    parser = SseParser(max_line=10)
    assert parser.push(b"data: ok\n\ndata: this line is too long\n\n") == [SseEvent(None, "ok")]
    with pytest.raises(GearFifthError, match="10 bytes"):
        parser.finish()


def test_chat_handles_unindexed_parallel_calls_and_usage_snapshots():
    mapper = ChatStream()
    chunks = [
        {"id": "one", "function": {"name": "read", "arguments": '{"a":'}},
        {"function": {"arguments": "1}"}},
        {"id": "two", "function": {"name": "read", "arguments": "{}"}},
    ]
    for chunk in chunks:
        assert mapper.on_event(event({"choices": [{"delta": {"tool_calls": [chunk]}}]})) == []
    usage = {
        "prompt_tokens": 12,
        "completion_tokens": 3,
        "prompt_tokens_details": {"cached_tokens": 4},
    }
    assert mapper.on_event(event({"choices": [], "usage": usage}))[0]["usage"] == {
        "input_tokens": 12,
        "output_tokens": 3,
        "cache_read_tokens": 4,
    }
    assert mapper.on_event(event({"choices": [], "usage": usage})) == []
    output = mapper.on_event(SseEvent(None, "[DONE]"))
    assert [item["call"]["id"] for item in output[:-1]] == ["one", "two"]
    assert output[0]["call"]["arguments"] == {"a": 1}
    assert output[-1]["stop"] == {"kind": "tool_use"}


def test_chat_detects_truncation_but_accepts_explicit_finish():
    mapper = ChatStream()
    with pytest.raises(GearFifthError, match="before the model finished"):
        mapper.on_end()
    mapper.on_event(event({"choices": [{"delta": {}, "finish_reason": "length"}]}))
    assert mapper.on_end()[-1]["stop"] == {"kind": "max_tokens"}


def test_anthropic_ordered_content_and_cache_inclusive_usage():
    mapper = AnthropicStream()
    initial = mapper.on_event(
        event(
            {
                "type": "message_start",
                "message": {
                    "usage": {
                        "input_tokens": 10,
                        "output_tokens": 0,
                        "cache_read_input_tokens": 20,
                        "cache_creation_input_tokens": 3,
                    }
                },
            }
        )
    )
    assert initial[0]["usage"]["input_tokens"] == 33
    blocks = [
        {"type": "thinking", "thinking": "", "signature": "sig"},
        {"type": "text", "text": "hello"},
        {"type": "tool_use", "id": "c1", "name": "read", "input": {}},
    ]
    for index, block in enumerate(blocks):
        mapper.on_event(
            event({"type": "content_block_start", "index": index, "content_block": block})
        )
        mapper.on_event(event({"type": "content_block_stop", "index": index}))
    used = mapper.on_event(
        event(
            {
                "type": "message_delta",
                "usage": {"output_tokens": 12},
                "delta": {"stop_reason": "tool_use"},
            }
        )
    )
    assert used[0]["usage"] == {
        "input_tokens": 33,
        "output_tokens": 12,
        "cache_read_tokens": 20,
        "cache_write_tokens": 3,
    }
    result = mapper.on_event(event({"type": "message_stop"}))
    assert [block["type"] for block in result[0]["blocks"]] == ["thinking", "text", "tool_use"]
    assert result[0]["blocks"][-1]["arguments"] == {}


def test_responses_completed_fills_missing_items_without_repeating_text():
    mapper = ResponsesStream()
    assert mapper.on_event(event({"type": "response.output_text.delta", "delta": "hel"})) == [
        {"type": "text_delta", "text": "hel"}
    ]
    result = mapper.on_event(
        event(
            {
                "type": "response.completed",
                "response": {
                    "output": [
                        {"type": "message", "content": [{"type": "output_text", "text": "hello"}]},
                        {
                            "type": "function_call",
                            "call_id": "c1",
                            "name": "read",
                            "arguments": "{}",
                        },
                        {"type": "reasoning", "summary": [], "encrypted_content": "secret-state"},
                    ],
                    "usage": {
                        "input_tokens": 25,
                        "output_tokens": 8,
                        "input_tokens_details": {"cached_tokens": 10},
                    },
                },
            }
        )
    )
    assert result[0]["usage"] == {"input_tokens": 25, "output_tokens": 8, "cache_read_tokens": 10}
    assert result[1] == {"type": "text_delta", "text": "lo"}
    assert result[2]["call"]["id"] == "c1"
    assert result[-2]["blocks"][-1]["signature"] == "secret-state"
    assert result[-1]["stop"]["kind"] == "tool_use"


def test_responses_failed_reports_usage_before_error():
    mapper = ResponsesStream()
    result = mapper.on_event(
        event(
            {
                "type": "response.failed",
                "response": {
                    "error": {"code": "server_error", "message": "busy"},
                    "usage": {"input_tokens": 99, "output_tokens": 1},
                },
            }
        )
    )
    assert result[0]["usage"] == {"input_tokens": 99, "output_tokens": 1}
    with pytest.raises(GearFifthError) as caught:
        mapper.on_end()
    assert caught.value.code == "provider_overloaded"


@pytest.mark.parametrize(
    "mapper,event_value",
    [
        (
            ChatStream,
            {"choices": [{"delta": {"tool_calls": [{"function": {"arguments": "12345"}}]}}]},
        ),
        (
            ResponsesStream,
            {"type": "response.function_call_arguments.delta", "output_index": 0, "delta": "12345"},
        ),
    ],
)
def test_tool_argument_stream_limits(mapper, event_value):
    with pytest.raises(GearFifthError, match="4 bytes"):
        mapper(max_tool_arguments=4).on_event(event(event_value))


@pytest.mark.asyncio
async def test_scripted_provider_records_and_respects_cancellation():
    provider = ScriptedProvider([tool_reply("c1", "read", {}), text_reply("done")])
    assert [e async for e in provider.stream(request())][0]["type"] == "tool_call"
    cancel = asyncio.Event()
    stream = provider.stream(request(), cancel)
    assert (await anext(stream))["text"] == "done"
    cancel.set()
    with pytest.raises(GearFifthError) as caught:
        await anext(stream)
    assert caught.value.code == "cancelled"
    assert len(provider.requests()) == 2


def test_factory_credential_scope_and_effort():
    def config(provider, endpoint=None, key=None):
        return {
            "model": {
                "provider": provider,
                "model": "m",
                **({"endpoint": endpoint} if endpoint else {}),
            },
            **({"api_key_env": key} if key else {}),
        }

    looked_up = []

    def env(name):
        looked_up.append(name)
        return "private-key"

    for provider in ("ollama", "openai-compatible", "openai-responses"):
        instance = create_provider(config(provider, "http://127.0.0.1:8000"), env=env, effort="low")
        assert instance.info()["provider"] == provider
    assert looked_up == []
    instance = create_provider(config("openai-responses"), env=env, effort="low")
    assert looked_up == ["OPENAI_API_KEY"]
    assert "private-key" not in repr(instance) + repr(instance.info())
    assert instance.body(request())["reasoning"] == {"effort": "low"}
    create_provider(config("openai-compatible", "http://127.0.0.1:8000", "CUSTOM_KEY"), env=env)
    assert looked_up[-1] == "CUSTOM_KEY"


@pytest.mark.asyncio
async def test_startup_retry_counts_failed_native_usage_once():
    attempts = []

    async def respond(req):
        attempts.append(req)
        if len(attempts) == 1:
            return httpx.Response(
                200,
                content=sse(
                    {
                        "type": "message_start",
                        "message": {"usage": {"input_tokens": 999, "output_tokens": 0}},
                    },
                    {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}},
                ),
            )
        return httpx.Response(
            200,
            content=sse(
                {
                    "type": "message_start",
                    "message": {"usage": {"input_tokens": 90, "output_tokens": 0}},
                },
                {
                    "type": "content_block_start",
                    "index": 0,
                    "content_block": {"type": "text", "text": "ok"},
                },
                {"type": "content_block_stop", "index": 0},
                {"type": "message_delta", "usage": {"output_tokens": 10}},
                {"type": "message_stop"},
            ),
        )

    provider = AnthropicProvider(
        "key",
        "m",
        base_url="http://127.0.0.1",
        retry=RetryPolicy(base_delay=0),
        transport=httpx.MockTransport(respond),
    )
    events = [e async for e in provider.stream(request())]
    assert len(attempts) == 2
    # The retry is announced while it waits; the usage of the failed attempt follows.
    assert events.pop(0) == {
        "type": "retrying",
        "attempt": 2,
        "of": 3,
        "reason": "the server reported it is busy",
    }
    assert events[0] == {
        "type": "retry_usage",
        "usage": {
            "input_tokens": 999,
            "output_tokens": 0,
            "coverage": {"attempts": 1, "incomplete_attempts": 1},
        },
    }
    assert events[1]["usage"] == {"input_tokens": 90, "output_tokens": 0}
    assert [e["usage"] for e in events if e["type"] == "usage"][-1] == {
        "input_tokens": 90,
        "output_tokens": 10,
    }
    assert attempts[0].headers["x-api-key"] == "key"


@pytest.mark.asyncio
async def test_missing_retry_usage_is_incomplete_and_never_zero():
    count = 0

    async def respond(req):
        nonlocal count
        count += 1
        return (
            httpx.Response(503, content=b"busy")
            if count == 1
            else httpx.Response(200, content=b"data: [DONE]\n\n")
        )

    provider = OpenAiCompatProvider(
        "openai-compatible",
        "http://127.0.0.1",
        None,
        "m",
        retry=RetryPolicy(base_delay=0),
        transport=httpx.MockTransport(respond),
    )
    result = [e async for e in provider.stream(request())]
    assert result.pop(0) == {"type": "retrying", "attempt": 2, "of": 3, "reason": "HTTP 503"}
    assert result[0] == {
        "type": "retry_usage",
        "usage": {"coverage": {"attempts": 1, "incomplete_attempts": 1}},
    }
    assert result[-1]["type"] == "done"


@pytest.mark.asyncio
async def test_no_retry_after_response_text_and_error_is_redacted():
    calls = []

    async def respond(req):
        calls.append(req)
        return httpx.Response(
            200,
            content=sse(
                {"type": "response.output_text.delta", "delta": "started"},
                {"type": "error", "error": {"code": "server_error", "message": "private-key"}},
            ),
        )

    provider = ResponsesProvider(
        "openai-responses",
        "http://127.0.0.1",
        "private-key",
        "m",
        retry=RetryPolicy(base_delay=0),
        transport=httpx.MockTransport(respond),
    )
    result = []
    with pytest.raises(GearFifthError) as caught:
        async for item in provider.stream(request()):
            result.append(item)
    assert result == [{"type": "text_delta", "text": "started"}]
    assert len(calls) == 1
    assert "private-key" not in caught.value.message
    assert caught.value.retryable is False


@pytest.mark.asyncio
async def test_redirect_never_forwards_key():
    calls = []

    async def respond(req):
        calls.append(req)
        return httpx.Response(307, headers={"location": "https://elsewhere.example/private-key"})

    provider = OpenAiCompatProvider(
        "openai",
        "https://api.example.org",
        "private-key",
        "m",
        transport=httpx.MockTransport(respond),
    )
    with pytest.raises(GearFifthError) as caught:
        _ = [e async for e in provider.stream(request())]
    assert len(calls) == 1
    assert "private-key" not in caught.value.message
    assert caught.value.code == "provider_protocol"


@pytest.mark.asyncio
async def test_ollama_loaded_context_is_discovered():
    async def respond(req):
        if req.url.path == "/api/ps":
            return httpx.Response(
                200, json={"models": [{"name": "qwen:latest", "context_length": 16384}]}
            )
        return httpx.Response(200, content=b"data: [DONE]\n\n")

    provider = OpenAiCompatProvider(
        "ollama", "http://127.0.0.1/v1", None, "qwen", transport=httpx.MockTransport(respond)
    )
    _ = [item async for item in provider.stream(request())]
    assert provider.capabilities()["context_window"] == 16384


@pytest.mark.asyncio
async def test_loopback_cancellation_preserves_buffered_usage_and_closes_socket(monkeypatch):
    usage_received, socket_closed = asyncio.Event(), asyncio.Event()
    handlers = set()
    original_on_event = AnthropicStream.on_event

    def observe_received_usage(mapper, event):
        items = original_on_event(mapper, event)
        if any(item["type"] == "usage" for item in items):
            usage_received.set()
        return items

    monkeypatch.setattr(AnthropicStream, "on_event", observe_received_usage)

    async def serve(reader, writer):
        task = asyncio.current_task()
        handlers.add(task)
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            length = int(
                next(
                    line.split(b":", 1)[1]
                    for line in headers.split(b"\r\n")
                    if line.lower().startswith(b"content-length:")
                )
            )
            await reader.readexactly(length)
            body = sse(
                {
                    "type": "message_start",
                    "message": {"usage": {"input_tokens": 88, "output_tokens": 0}},
                }
            )
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n"
            )
            writer.write(f"{len(body):x}\r\n".encode() + body + b"\r\n")
            await writer.drain()
            await reader.read()
            socket_closed.set()
        finally:
            writer.close()
            await writer.wait_closed()
            handlers.discard(task)

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    cancel = asyncio.Event()
    provider = AnthropicProvider(
        "key", "m", base_url=f"http://127.0.0.1:{server.sockets[0].getsockname()[1]}"
    )
    events = []

    async def consume():
        with pytest.raises(GearFifthError) as caught:
            async for item in provider.stream(request(), cancel):
                events.append(item)
        assert caught.value.code == "cancelled"

    task = asyncio.create_task(consume())
    try:
        # A server write does not prove the client parsed native usage. The real
        # mapper signals receipt; streaming buffers it before the next I/O wait.
        await asyncio.wait_for(usage_received.wait(), 2)
        cancel.set()
        await asyncio.wait_for(task, 2)
        await asyncio.wait_for(socket_closed.wait(), 2)
        assert events == [{"type": "usage", "usage": {"input_tokens": 88, "output_tokens": 0}}]
    finally:
        cancel.set()
        await asyncio.gather(task, return_exceptions=True)
        server.close()
        await server.wait_closed()
        for handler in list(handlers):
            handler.cancel()
        await asyncio.gather(*handlers, return_exceptions=True)


# Settings, compatibility switches, reasoning and errors for open-model servers.


def chat_request(**extra):
    return {
        "model": "m",
        "system": "be brief",
        "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
        "tools": [{"name": "read", "description": "Read", "input_schema": {"type": "object"}}],
        **extra,
    }


def test_declared_limits_and_sampling_fill_only_what_the_request_leaves_out():
    options = ModelOptions(context_window=65536, max_output_tokens=8192, temperature=0.3)
    provider = OpenAiCompatProvider(
        "openai-compatible", "http://127.0.0.1", None, "m", options=options
    )
    body = provider.body(chat_request())
    assert body["max_tokens"] == 8192 and body["temperature"] == 0.3
    assert provider.capabilities()["context_window"] == 65536
    explicit = provider.body(chat_request(max_output_tokens=100, temperature=0))
    assert explicit["max_tokens"] == 100 and explicit["temperature"] == 0
    responses = ResponsesProvider(
        "openai-responses", "http://127.0.0.1", None, "m", options=options
    )
    assert responses.body(chat_request())["max_output_tokens"] == 8192
    anthropic = AnthropicProvider(None, "local", base_url="http://127.0.0.1", options=options)
    assert anthropic.body(chat_request())["max_tokens"] == 8192
    assert anthropic.capabilities()["context_window"] == 65536


@pytest.mark.parametrize(
    "options,present,absent",
    [
        (ModelOptions(), {"stream_options": {"include_usage": True}}, ["parallel_tool_calls"]),
        (ModelOptions(stream_usage=False), {}, ["stream_options"]),
        (ModelOptions(max_output_tokens=9), {"max_tokens": 9}, ["max_completion_tokens"]),
        (
            ModelOptions(max_output_tokens=9, max_tokens_field="max_completion_tokens"),
            {"max_completion_tokens": 9},
            ["max_tokens"],
        ),
        (ModelOptions(parallel_tool_calls=False), {"parallel_tool_calls": False}, []),
        (ModelOptions(send_effort=False), {}, ["reasoning_effort"]),
    ],
)
def test_each_compatibility_switch_changes_only_its_field(options, present, absent):
    provider = OpenAiCompatProvider(
        "openai-compatible", "http://127.0.0.1", None, "m", effort="high", options=options
    )
    body = provider.body(chat_request())
    for key, value in present.items():
        assert body[key] == value
    for key in absent:
        assert key not in body
    if options.send_effort:
        assert body["reasoning_effort"] == "high"


def test_chat_only_models_receive_no_tool_schemas_from_any_adapter():
    options = ModelOptions(tools=False, parallel_tool_calls=True)
    for provider in (
        OpenAiCompatProvider("openai-compatible", "http://127.0.0.1", None, "m", options=options),
        ResponsesProvider("openai-responses", "http://127.0.0.1", None, "m", options=options),
        AnthropicProvider(None, "m", base_url="http://127.0.0.1", options=options),
    ):
        body = provider.body(chat_request())
        assert "tools" not in body and "parallel_tool_calls" not in body
        assert provider.capabilities()["tool_calls"] is False


@pytest.mark.parametrize("field", ["reasoning_content", "reasoning"])
def test_chat_reasoning_is_kept_as_an_unsigned_thinking_block(field):
    mapper = ChatStream()
    for chunk in chat_chunks(
        reasoning="think first", field=field, text="ok", calls=[("read", "{}")]
    ):
        mapper.on_event(event(chunk))
    output = mapper.on_event(SseEvent(None, "[DONE]"))
    content = next(item for item in output if item["type"] == "content")["blocks"]
    assert content[0] == {
        "type": "thinking",
        "thinking": "think first",
        "signature": "",
        "field": field,
    }
    assert [block["type"] for block in content] == ["thinking", "text", "tool_use"]
    assert output[-1]["stop"] == {"kind": "tool_use"}
    # Without reasoning the reply carries no content event, as before.
    plain = ChatStream()
    plain.on_event(event({"choices": [{"delta": {"content": "x"}, "finish_reason": "stop"}]}))
    assert [item["type"] for item in plain.on_event(SseEvent(None, "[DONE]"))] == ["done"]


def test_reasoning_replay_uses_the_servers_field_and_never_reaches_anthropic():
    history = chat_request()
    history["messages"] += [
        {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "plan", "signature": "", "field": "reasoning"},
                {"type": "tool_use", "id": "c1", "name": "read", "arguments": {}},
            ],
        },
        {"role": "user", "content": [{"type": "tool_result", "call_id": "c1", "output": "x"}]},
    ]
    assert "reasoning" not in chat_body(history)["messages"][2]
    replayed = chat_body(history, replay_reasoning=True)["messages"][2]
    assert replayed["reasoning"] == "plan" and replayed["tool_calls"][0]["id"] == "c1"
    assert all(
        block["type"] != "thinking" for block in anthropic_body(history)["messages"][1]["content"]
    )


def deepseek_style_server(requests):
    """Answers with reasoning and a tool call, then insists on getting the reasoning back."""

    def handle(seen):
        requests.append(seen.body)
        assistant = [m for m in seen.body["messages"] if m["role"] == "assistant"]
        if not assistant:
            return 200, chat_chunks(reasoning="look at a.py", calls=[("read", '{"path":"a.py"}')])
        if seen.body.get("tools") and "reasoning_content" not in assistant[-1]:
            return 400, {
                "error": {
                    "message": "The reasoning_content in the thinking mode must be passed back "
                    "to the API.",
                    "type": "invalid_request_error",
                }
            }
        return 200, chat_chunks(text="done")

    return handle


async def run_tool_round(provider, request):
    first = [item async for item in provider.stream(request)]
    blocks = next(item for item in first if item["type"] == "content")["blocks"]
    following = copy.deepcopy(request)
    following["messages"] += [
        {"role": "assistant", "content": blocks},
        {
            "role": "user",
            "content": [{"type": "tool_result", "call_id": "call_0", "output": "contents"}],
        },
    ]
    return [item async for item in provider.stream(following)]


async def test_deepseek_style_reasoning_round_trip_needs_replay():
    requests = []
    async with ModelServer(
        {("POST", "/v1/chat/completions"): deepseek_style_server(requests)}
    ) as server:
        replaying = OpenAiCompatProvider(
            "deepseek",
            server.url + "/v1",
            None,
            "m",
            options=ModelOptions(replay_reasoning=True),
        )
        second = await run_tool_round(replaying, chat_request())
        assert "".join(e["text"] for e in second if e["type"] == "text_delta") == "done"
        assert requests[-1]["messages"][2]["reasoning_content"] == "look at a.py"
        dropping = OpenAiCompatProvider(
            "openai-compatible", server.url + "/v1", None, "m", retry=RetryPolicy(max_attempts=1)
        )
        with pytest.raises(GearFifthError) as caught:
            await run_tool_round(dropping, chat_request())
    assert caught.value.code == "provider_bad_request"
    assert "set replay_reasoning = true for this model" in caught.value.message


@pytest.mark.parametrize("finish", ["length", "stop"])
async def test_a_reply_with_only_reasoning_keeps_the_turns_alternating(tmp_path, finish):
    """A reply cut off while reasoning still counts as an assistant turn, as in 0.3.0."""
    from gearfifth.config import load_config
    from gearfifth.core.history import rebuild_conversation
    from gearfifth.runtime import open_runtime

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    replies = [
        [
            {"choices": [{"delta": {"reasoning_content": "thinking at length"}}]},
            {"choices": [{"delta": {}, "finish_reason": finish}]},
        ],
        chat_chunks(text="second answer"),
        chat_chunks(text="third answer"),
    ]

    def handle(_seen):
        return 200, replies.pop(0)

    async with ModelServer({("POST", "/v1/chat/completions"): handle}) as server:
        (home / ".gearfifth/config.toml").write_text(
            f'provider = "openai-compatible"\nendpoint = "{server.url}/v1"\nmodel = "m"\n'
            'mode = "plan"\n'
        )
        runtime = await open_runtime(load_config(workspace, home=home), workspace, home=home)
        try:
            first = await runtime.send("first question")
            await runtime.send("second question")
            events = list(runtime.session.events)
        finally:
            await runtime.close()
    assert first["stop"] == ("output_limit" if finish == "length" else "completed")
    assert first["final_text"] == ""
    messages = server.requests[1].body["messages"]
    assert [item["role"] for item in messages] == ["system", "user", "assistant", "user"]
    assert messages[2] == {"role": "assistant", "content": "(no answer)"}
    # The saved session rebuilds the same turns, with the reasoning kept for replay.
    rebuilt = rebuild_conversation(events)
    assert [item["role"] for item in rebuilt] == ["user", "assistant", "user", "assistant"]
    assert [block["type"] for block in rebuilt[1]["content"]] == ["thinking", "text"]
    replayed = chat_body({"model": "m", "messages": rebuilt}, replay_reasoning=True)
    assert replayed["messages"][1] == {
        "role": "assistant",
        "content": "(no answer)",
        "reasoning_content": "thinking at length",
    }


@pytest.mark.parametrize("stop", ["response.incomplete", "response.completed"])
async def test_a_responses_reply_with_only_reasoning_is_followed_by_the_same_turn(tmp_path, stop):
    """As on the Chat Completions path, the turn gets "(no answer)" after its reasoning."""
    from gearfifth.config import load_config
    from gearfifth.core.history import NO_REPLY_TEXT, rebuild_conversation
    from gearfifth.providers.responses import NO_ANSWER
    from gearfifth.runtime import open_runtime

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    reasoning = {"type": "reasoning", "id": "rs_1", "summary": [], "encrypted_content": "ENC=="}
    ended = {"output": [reasoning], "usage": {"input_tokens": 10, "output_tokens": 50}}
    if stop == "response.incomplete":
        ended["incomplete_details"] = {"reason": "max_output_tokens"}
    message = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": "second"}],
    }
    replies = [
        [
            {"type": "response.output_item.done", "output_index": 0, "item": reasoning},
            {"type": stop, "response": ended},
        ],
        [
            {"type": "response.output_text.delta", "output_index": 0, "delta": "second"},
            {
                "type": "response.completed",
                "response": {
                    "output": [message],
                    "usage": {"input_tokens": 10, "output_tokens": 1},
                },
            },
        ],
    ]
    async with ModelServer(
        {("POST", "/v1/responses"): lambda _seen: (200, replies.pop(0))}
    ) as server:
        (home / ".gearfifth/config.toml").write_text(
            'model = "r/m"\nmode = "plan"\n[providers.r]\napi = "responses"\n'
            f'endpoint = "{server.url}/v1"\n'
        )
        runtime = await open_runtime(load_config(workspace, home=home), workspace, home=home)
        try:
            first = await runtime.send("first")
            await runtime.send("second")
            events = list(runtime.session.events)
        finally:
            await runtime.close()
    assert first["stop"] == ("output_limit" if stop == "response.incomplete" else "completed")
    assert NO_ANSWER == NO_REPLY_TEXT
    answer = {
        "type": "message",
        "role": "assistant",
        "content": [{"type": "output_text", "text": NO_ANSWER}],
    }
    sent = server.requests[1].body["input"]
    assert [(item["type"], item.get("role")) for item in sent] == [
        ("message", "user"),
        ("reasoning", None),
        ("message", "assistant"),
        ("message", "user"),
    ]
    assert sent[1]["encrypted_content"] == "ENC==" and sent[2] == answer
    # A resumed session sends the same turns.
    rebuilt = rebuild_conversation(events)
    assert responses_body({"model": "m", "messages": rebuilt[:3]})["input"] == sent


async def test_values_a_header_cannot_carry_are_refused_by_name_before_any_request(tmp_path):
    from gearfifth.config import load_config

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    async with ModelServer(
        {("POST", "/v1/chat/completions"): reply(200, chat_chunks(text="hi"))}
    ) as server:
        endpoint = server.url + "/v1"
        base = (
            f'model = "local/m"\n[providers.local]\nendpoint = "{endpoint}"\n'
            'api_key_env = "LOCAL_KEY"\nheaders_env = {{ X-Tenant = "TENANT" }}\n'
        )
        for value in ("Café notes", " padded"):
            (home / ".gearfifth/config.toml").write_text(
                base.replace("{{", "{").replace("}}", "}")
                + f'headers = {{ X-Title = "{value}" }}\n'
            )
            with pytest.raises(GearFifthError, match='headers."X-Title"') as caught:
                load_config(workspace, home=home)
            assert value.strip() not in caught.value.message
        (home / ".gearfifth/config.toml").write_text(base.replace("{{", "{").replace("}}", "}"))
        config = load_config(workspace, home=home)
        # A line ending from a file with Windows line endings is removed.
        provider = create_provider(
            config, env={"LOCAL_KEY": "sk-local\r\n", "TENANT": "tenant-1\r"}.get
        )
        assert [item async for item in provider.stream(chat_request())][-1]["type"] == "done"
        assert server.requests[-1].headers["authorization"] == "Bearer sk-local"
        assert server.requests[-1].headers["x-tenant"] == "tenant-1"
        for variables, named in (
            ({"LOCAL_KEY": "sk-lo\u200bcal", "TENANT": "t"}, "LOCAL_KEY"),
            ({"LOCAL_KEY": "sk-local", "TENANT": "t\x00x"}, "TENANT"),
        ):
            with pytest.raises(GearFifthError, match=f"variable {named}, which holds") as caught:
                create_provider(config, env=variables.get)
            assert variables[named] not in caught.value.message
        # Built without the configuration checks, the request is still refused by name.
        requests = len(server.requests)
        direct = OpenAiCompatProvider(
            "local",
            endpoint,
            "sk-se\u00e7ret",
            "m",
            options=ModelOptions(headers=(("X-Title", "Gear Fifth"),), key_variable="LOCAL_KEY"),
        )
        with pytest.raises(GearFifthError) as caught:
            [item async for item in direct.stream(chat_request())]
        assert caught.value.code == "invalid_arguments"
        assert caught.value.message.startswith(
            "the header Authorization, which comes from the environment variable LOCAL_KEY,"
        )
        assert "se\u00e7ret" not in caught.value.message
        plain = OpenAiCompatProvider(
            "local", endpoint, None, "m", options=ModelOptions(headers=(("X-Title", "Caf\u00e9"),))
        )
        with pytest.raises(GearFifthError, match="the header X-Title holds characters"):
            [item async for item in plain.stream(chat_request())]
        assert len(server.requests) == requests


async def test_a_server_without_usage_or_stream_options_still_completes():
    seen_bodies = []

    def handle(seen):
        seen_bodies.append(seen.body)
        if "stream_options" in seen.body:
            return 400, {"error": {"message": "Unrecognized request argument: stream_options"}}
        return 200, chat_chunks(text="hello", usage=False)

    async with ModelServer({("POST", "/v1/chat/completions"): handle}) as server:
        provider = OpenAiCompatProvider(
            "openai-compatible",
            server.url + "/v1",
            None,
            "m",
            options=ModelOptions(stream_usage=False),
        )
        events = [item async for item in provider.stream(chat_request())]
    assert "stream_options" not in seen_bodies[0]
    assert not any(item["type"] == "usage" for item in events)
    assert events[-1] == {"type": "done", "stop": {"kind": "end_turn"}}


async def test_a_short_server_default_output_is_lifted_by_the_declared_limit():
    def handle(seen):
        if seen.body.get("max_tokens", 512) <= 512:
            chunks = [{"choices": [{"delta": {"content": "cut"}, "finish_reason": "length"}]}]
            return 200, chunks
        return 200, chat_chunks(text="complete")

    async with ModelServer({("POST", "/v1/chat/completions"): handle}) as server:
        short = OpenAiCompatProvider("openai-compatible", server.url + "/v1", None, "m")
        assert [e async for e in short.stream(chat_request())][-1]["stop"] == {"kind": "max_tokens"}
        lifted = OpenAiCompatProvider(
            "openai-compatible",
            server.url + "/v1",
            None,
            "m",
            options=ModelOptions(max_output_tokens=8192),
        )
        assert [e async for e in lifted.stream(chat_request())][-1]["stop"] == {"kind": "end_turn"}


async def test_declared_context_window_wins_and_stops_the_ollama_probe():
    async with ModelServer(
        {
            ("POST", "/v1/chat/completions"): reply(200, chat_chunks(text="ok")),
            ("GET", "/api/ps"): reply(200, {"models": [{"name": "m", "context_length": 4096}]}),
        }
    ) as server:
        probing = OpenAiCompatProvider("ollama", server.url + "/v1", None, "m")
        _ = [e async for e in probing.stream(chat_request())]
        assert probing.capabilities()["context_window"] == 4096
        declared = OpenAiCompatProvider(
            "ollama", server.url + "/v1", None, "m", options=ModelOptions(context_window=32768)
        )
        _ = [e async for e in declared.stream(chat_request())]
        assert declared.capabilities()["context_window"] == 32768
    assert server.paths().count("GET /api/ps") == 1


async def test_a_refused_header_credential_names_its_variable_not_a_missing_key(tmp_path):
    from gearfifth.config import load_config

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    async with ModelServer(
        {("POST", "/v1/chat/completions"): reply(401, {"error": {"message": "bad token"}})}
    ) as server:
        (home / ".gearfifth/config.toml").write_text(
            f'model = "gw/m"\n[providers.gw]\nendpoint = "{server.url}/v1"\n'
            '[providers.gw.headers_env]\nAuthorization = "GATEWAY_TOKEN"\n'
        )
        endpoint = server.url + "/v1"
        provider = create_provider(
            load_config(workspace, home=home), env={"GATEWAY_TOKEN": "Bearer gw-123"}.get
        )
        with pytest.raises(GearFifthError) as caught:
            _ = [item async for item in provider.stream(chat_request())]
    assert server.requests[-1].headers["authorization"] == "Bearer gw-123"
    assert caught.value.message == (
        f"the provider at {endpoint} rejected the credentials in GATEWAY_TOKEN "
        "(HTTP 401): bad token"
    )


@pytest.mark.parametrize(
    "header,variable,meaning",
    [
        (
            "X-Title",
            "APP_TITLE",
            "asks for an API key, but this connection sends none; set api_key_env",
        ),
        (
            "HTTP-Referer",
            "APP_URL",
            "asks for an API key, but this connection sends none; set api_key_env",
        ),
        ("X-Portkey-Api-Key", "PORTKEY_KEY", "rejected the credentials in PORTKEY_KEY"),
        ("Helicone-Auth", "HELICONE", "rejected the credentials in HELICONE"),
    ],
)
async def test_a_refused_request_names_only_headers_that_carry_a_credential(
    tmp_path, header, variable, meaning
):
    from gearfifth.config import load_config

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    async with ModelServer(
        {("POST", "/v1/chat/completions"): reply(401, {"error": {"message": "missing api key"}})}
    ) as server:
        endpoint = server.url + "/v1"
        (home / ".gearfifth/config.toml").write_text(
            f'model = "gw/m"\n[providers.gw]\nendpoint = "{endpoint}"\n'
            f'[providers.gw.headers_env]\n"{header}" = "{variable}"\n'
        )
        provider = create_provider(
            load_config(workspace, home=home), env={variable: "header-value"}.get
        )
        with pytest.raises(GearFifthError) as caught:
            _ = [item async for item in provider.stream(chat_request())]
    assert server.requests[-1].headers[header.lower()] == "header-value"
    assert caught.value.message == (
        f"the provider at {endpoint} {meaning}"
        + (" to the name of the variable that holds the key" if "sends none" in meaning else "")
        + " (HTTP 401): missing api key"
    )
    assert "header-value" not in caught.value.message


async def test_a_tab_inside_a_header_value_is_sent_as_http_allows(tmp_path):
    from pathlib import Path

    from gearfifth.config import check_user_config, load_config

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    async with ModelServer(
        {("POST", "/v1/chat/completions"): reply(200, chat_chunks(text="ok"))}
    ) as server:
        (home / ".gearfifth/config.toml").write_text(
            f'model = "gw/m"\n[providers.gw]\nendpoint = "{server.url}/v1"\n'
            '[providers.gw.headers]\n"X-Note" = "a\\tb"\n'
            '[providers.gw.headers_env]\n"X-Tenant" = "TENANT"\n'
        )
        provider = create_provider(
            load_config(workspace, home=home), env={"TENANT": "\tt1\tt2 \r\n"}.get
        )
        _ = [item async for item in provider.stream(chat_request())]
    assert server.requests[-1].headers["x-note"] == "a\tb"
    assert server.requests[-1].headers["x-tenant"] == "t1\tt2"
    # At either end of a value in the file, a tab or a space is still refused.
    for value in ("a\\t", " a", "caf\u00e9"):
        with pytest.raises(GearFifthError, match="printable ASCII text and tabs"):
            check_user_config(
                '[providers.x]\nendpoint = "http://127.0.0.1:9/v1"\n'
                f'[providers.x.headers]\n"X-Note" = "{value}"\n',
                Path("config.toml"),
            )


async def test_errors_name_the_endpoint_and_the_key_variable_but_never_the_key():
    async with ModelServer(
        {("POST", "/v1/chat/completions"): reply(401, {"error": {"message": "bad key"}})}
    ) as server:
        endpoint = server.url + "/v1"
        keyed = OpenAiCompatProvider(
            "openai-compatible",
            endpoint,
            "private-key",
            "m",
            options=ModelOptions(key_variable="MY_LLM_KEY"),
        )
        with pytest.raises(GearFifthError) as caught:
            _ = [e async for e in keyed.stream(chat_request())]
        assert caught.value.code == "provider_auth"
        assert f"the provider at {endpoint} rejected the key in MY_LLM_KEY (HTTP 401)" in (
            caught.value.message
        )
        keyless = OpenAiCompatProvider("openai-compatible", endpoint, None, "m")
        with pytest.raises(GearFifthError, match="sends none; set api_key_env"):
            _ = [e async for e in keyless.stream(chat_request())]
        port = server.port
    closed = OpenAiCompatProvider(
        "openai-compatible",
        f"http://127.0.0.1:{port}/v1",
        None,
        "m",
        retry=RetryPolicy(max_attempts=1),
    )
    with pytest.raises(GearFifthError) as caught:
        _ = [e async for e in closed.stream(chat_request())]
    assert caught.value.code == "provider_network"
    assert f"model connection to http://127.0.0.1:{port}/v1 failed" in caught.value.message
    assert caught.value.message.endswith("is the model server running?")


async def test_header_secrets_are_sent_but_hidden_from_errors():
    async with ModelServer(
        {
            ("POST", "/v1/chat/completions"): reply(
                400, {"error": {"message": "tenant tenant-secret is unknown"}}
            )
        }
    ) as server:
        provider = OpenAiCompatProvider(
            "openai-compatible",
            server.url + "/v1",
            None,
            "m",
            options=ModelOptions(
                headers=(("X-Tenant", "tenant-secret"), ("X-Title", "Gear Fifth")),
                secrets=("tenant-secret",),
            ),
        )
        with pytest.raises(GearFifthError) as caught:
            _ = [e async for e in provider.stream(chat_request(tools=[]))]
    assert server.requests[0].headers["x-tenant"] == "tenant-secret"
    assert server.requests[0].headers["x-title"] == "Gear Fifth"
    assert "tenant-secret" not in caught.value.message


async def test_a_tool_refusal_names_the_server_setting_to_check():
    refusal = {"error": {"message": '"auto" tool choice requires --enable-auto-tool-choice'}}
    async with ModelServer({("POST", "/v1/chat/completions"): reply(400, refusal)}) as server:
        provider = OpenAiCompatProvider(
            "vllm",
            server.url + "/v1",
            None,
            "m",
            options=ModelOptions(tool_hint=PRESETS["vllm"].tool_hint),
        )
        with pytest.raises(GearFifthError) as caught:
            _ = [e async for e in provider.stream(chat_request())]
    assert "This server may lack tool calls for this model: start vLLM with" in (
        caught.value.message
    )
    unrelated = {"error": {"message": "tool_call_id c9 has no matching tool call"}}
    async with ModelServer({("POST", "/v1/chat/completions"): reply(400, unrelated)}) as server:
        provider = OpenAiCompatProvider("vllm", server.url + "/v1", None, "m")
        with pytest.raises(GearFifthError) as caught:
            _ = [e async for e in provider.stream(chat_request())]
    assert "may lack tool calls" not in caught.value.message
    ollama = {"error": {"message": "registry.ollama.ai/library/gemma:2b does not support tools"}}
    async with ModelServer({("POST", "/v1/chat/completions"): reply(400, ollama)}) as server:
        provider = OpenAiCompatProvider("ollama", server.url + "/v1", None, "gemma:2b")
        with pytest.raises(GearFifthError) as caught:
            _ = [e async for e in provider.stream(chat_request())]
    assert "may lack tool calls" in caught.value.message


async def test_anthropic_compatible_servers_without_a_key_or_with_bearer():
    seen = []

    def handle(request):
        seen.append(request.headers)
        return 200, {}

    async with ModelServer({("POST", "/v1/messages"): handle}) as server:
        for key, auth in ((None, None), ("local-key", "bearer"), ("local-key", None)):
            provider = AnthropicProvider(
                key,
                "m",
                base_url=server.url,
                retry=RetryPolicy(max_attempts=1),
                options=ModelOptions(auth=auth),
            )
            with pytest.raises(GearFifthError):
                _ = [e async for e in provider.stream(chat_request())]
    assert "x-api-key" not in seen[0] and "authorization" not in seen[0]
    assert seen[1]["authorization"] == "Bearer local-key" and "x-api-key" not in seen[1]
    assert seen[2]["x-api-key"] == "local-key"


@pytest.mark.parametrize(
    "text,expected",
    [
        ('<tool_call>\n{"name": "read", "arguments": {"path": "a"}}\n</tool_call>', True),
        ('[TOOL_REQUEST]{"name": "read", "arguments": {}}[END_TOOL_REQUEST]', True),
        ("<|python_tag|>read.call(path='a')", True),
        ('{"name": "read", "parameters": {"path": "a"}}', True),
        ("<function=read>{}</function>", True),
        ("Here is the answer: the file has 3 lines.", False),
        ('Use JSON like {"path": "a"} for the input.', False),
    ],
)
def test_tool_markup_in_text_is_recognised(text, expected):
    assert looks_like_tool_markup(text) is expected


def test_a_json_example_in_an_answer_is_tool_markup_only_for_an_offered_tool():
    example = (
        "To call a function with the OpenAI format, the model returns JSON like this:\n\n"
        '```json\n{"name": "get_weather", "arguments": {"city": "Paris"}}\n```\n'
    )
    assert looks_like_tool_markup(example, {"read", "edit"}) is False
    assert looks_like_tool_markup(example.replace("get_weather", "read"), {"read", "edit"})
    # Chat-template tokens count whatever tool they name.
    assert looks_like_tool_markup('<tool_call>{"name": "x"}</tool_call>', {"read"})


async def test_ollama_is_said_to_be_stopped_only_when_its_port_refuses_the_connection():
    async def cut_off(reader, writer):
        # Read the whole request, so that closing sends no reset in place of the reply.
        head = await reader.readuntil(b"\r\n\r\n")
        length = next(
            (
                int(line.split(b":", 1)[1])
                for line in head.split(b"\r\n")
                if line.lower().startswith(b"content-length:")
            ),
            0,
        )
        await reader.readexactly(length)
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
            b'data: {"choices":[{"delta":{"content":"Partial ans"}}]}\n\n'
        )
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(cut_off, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        answering = OpenAiCompatProvider(
            "ollama", f"http://127.0.0.1:{port}/v1", None, "m", retry=RetryPolicy(max_attempts=1)
        )
        with pytest.raises(GearFifthError) as caught:
            _ = [item async for item in answering.stream(chat_request())]
        assert caught.value.message.startswith(
            f"the reply from http://127.0.0.1:{port}/v1 was cut off after part of it arrived "
            "(the reply ended before the model finished)."
        )
        assert "ollama serve" not in caught.value.message
    finally:
        server.close()
        await server.wait_closed()
    stopped = OpenAiCompatProvider(
        "ollama", f"http://127.0.0.1:{port}/v1", None, "m", retry=RetryPolicy(max_attempts=1)
    )
    with pytest.raises(GearFifthError) as caught:
        _ = [item async for item in stopped.stream(chat_request())]
    assert caught.value.message.startswith(
        "Ollama does not answer; start it with `ollama serve`. Model connection to "
    )
    retried = OpenAiCompatProvider(
        "ollama",
        f"http://127.0.0.1:{port}/v1",
        None,
        "m",
        retry=RetryPolicy(max_attempts=2, base_delay=0, max_delay=0),
    )
    with pytest.raises(GearFifthError) as caught:
        _ = [item async for item in retried.stream(chat_request())]
    assert caught.value.message.startswith(
        "Ollama does not answer; start it with `ollama serve`. After 2 attempts, model "
    )


PAGE_501 = (
    b"<!DOCTYPE HTML>\n<html><head><title>501 Unsupported method ('POST')</title></head>"
    b"<body><h1>Error response</h1><p>Error code: 501</p></body></html>\n"
)


@pytest.mark.parametrize(
    "body,shown",
    [
        (PAGE_501, "501 Unsupported method ('POST')"),
        (
            b"<html><body><h1>Bad gateway</h1>\n<p>try later</p></body></html>",
            "Bad gateway try later",
        ),
    ],
)
@pytest.mark.asyncio
async def test_an_error_page_is_one_plain_line_and_501_is_not_sent_again(body, shown):
    """Found live: a server that answered 501 with an HTML page was asked three times,
    and the page's markup was printed whole."""
    sent = []

    async def respond(req):
        sent.append(req)
        return httpx.Response(501, content=body, headers={"content-type": "text/html"})

    provider = OpenAiCompatProvider(
        "openai-compatible",
        "http://127.0.0.1",
        None,
        "m",
        retry=RetryPolicy(base_delay=0),
        transport=httpx.MockTransport(respond),
    )
    with pytest.raises(GearFifthError) as caught:
        [event async for event in provider.stream(request())]
    assert len(sent) == 1  # a method the server does not implement stays so
    message = caught.value.message
    assert "<" not in message and "\n" not in message and shown in message
    assert "(HTTP 501)" in message and "after" not in message
    assert caught.value.code == "provider_bad_request"


def test_a_busy_server_page_is_still_sent_again_and_shown_as_its_title():
    from gearfifth.providers.common import status_error

    error = status_error(503, "<html><title>Service Unavailable</title><p>x</p></html>")
    assert error.code == "provider_overloaded"
    assert error.message.endswith("(HTTP 503): Service Unavailable")


@pytest.mark.parametrize("whole", [False, True])
@pytest.mark.parametrize("conflict", [False, True])
async def test_chat_duplicate_explicit_call_id_is_checked_before_dispatch(whole, conflict):
    first = {"path": "one", "start_line": 1}
    second = {"start_line": 2 if conflict else 1, "path": "one"}
    slots = [
        {
            "index": index,
            "id": "one_call",
            "type": "function",
            "function": {"name": "read", "arguments": json.dumps(arguments)},
        }
        for index, arguments in enumerate((first, second))
    ]
    usage = {"prompt_tokens": 7, "completion_tokens": 3}
    chunk = {
        "choices": [
            {
                "message" if whole else "delta": {"tool_calls": slots},
                "finish_reason": "tool_calls",
            }
        ],
        "usage": usage,
    }
    if whole:
        response = httpx.Response(200, json=chunk)
    else:
        response = httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n".encode(),
        )
    provider = OpenAiCompatProvider(
        "openai-compatible",
        "https://model.invalid/v1",
        None,
        "model",
        transport=httpx.MockTransport(lambda _: response),
    )
    events = []
    if conflict:
        with pytest.raises(GearFifthError, match="reused a tool call ID") as failure:
            async for item in provider.stream(request()):
                events.append(item)
        assert failure.value.code == "provider_protocol"
        assert not any(item["type"] == "tool_call" for item in events)
    else:
        events = [item async for item in provider.stream(request())]
        assert [item["call"] for item in events if item["type"] == "tool_call"] == [
            {"id": "one_call", "name": "read", "arguments": first}
        ]
    assert [item["usage"] for item in events if item["type"] == "usage"] == [
        {"input_tokens": 7, "output_tokens": 3}
    ]


def test_chat_complete_returns_the_finished_list_to_direct_callers():
    mapper = ChatStream()
    events = mapper.complete(
        {
            "choices": [
                {
                    "message": {
                        "tool_calls": [
                            {"id": "c", "function": {"name": "read", "arguments": '{"path":"a"}'}}
                        ]
                    }
                }
            ]
        }
    )
    assert isinstance(events, list) and mapper.done
    assert events == [
        {"type": "tool_call", "call": {"id": "c", "name": "read", "arguments": {"path": "a"}}},
        {"type": "done", "stop": {"kind": "tool_use"}},
    ]
    assert mapper.on_end() == []
    assert ChatStream().complete({}) is None


@pytest.mark.parametrize(
    "prior, repeated",
    [
        ("invalid", '"invalid"'),
        ("{", "{"),
        ("[]", "[]"),
        ('{"opts":{"line":1,"line":2}}', '{"opts":{"line":2}}'),
        ('{"line":false}', '{"line":0}'),
        ('{"line":1e999}', '{"line":1e999}'),
    ],
)
def test_reused_id_needs_unambiguous_object_arguments(prior, repeated):
    calls = [
        {"id": "c", "function": {"name": "read", "arguments": raw}} for raw in (prior, repeated)
    ]
    with pytest.raises(GearFifthError, match="ambiguous inputs") as failure:
        ChatStream().complete({"choices": [{"message": {"tool_calls": calls}}]})
    assert failure.value.code == "provider_protocol"


@pytest.mark.parametrize("reason,kind", [("length", "max_tokens"), ("content_filter", "refusal")])
def test_chat_finish_trailer_preserves_a_truncated_or_filtered_choice(reason, kind):
    mapper = ChatStream()
    call = {"index": 0, "id": "wanted", "function": {"name": "read", "arguments": "{}"}}
    mapper.on_event(event({"choices": [{"delta": {"tool_calls": [call]}}]}))
    mapper.on_event(event({"choices": [{"finish_reason": reason}]}))
    mapper.on_event(event({"choices": [{"finish_reason": "tool_calls"}]}))
    assert mapper.on_event(event({"choices": [], "usage": {"completion_tokens": 7}})) == [
        {"type": "usage", "usage": {"output_tokens": 7}}
    ]
    assert mapper.on_end()[-1] == {"type": "done", "stop": {"kind": kind}}


def test_chat_late_call_rejects_the_entire_batch_after_reading_usage():
    mapper = ChatStream()
    call = {"index": 0, "id": "a", "function": {"name": "read", "arguments": "{}"}}
    mapper.on_event(
        event({"choices": [{"delta": {"tool_calls": [call]}, "finish_reason": "tool_calls"}]})
    )
    assert (
        mapper.on_event(
            event({"choices": [{"delta": {"tool_calls": [{**call, "index": 1, "id": "b"}]}}]})
        )
        == []
    )
    assert mapper.on_event(event({"choices": [], "usage": {"prompt_tokens": 6}})) == [
        {"type": "usage", "usage": {"input_tokens": 6}}
    ]
    with pytest.raises(GearFifthError, match="after the choice had finished") as failure:
        mapper.on_event(SseEvent(None, "[DONE]"))
    assert failure.value.code == "provider_protocol"


def test_chat_reads_only_the_requested_choice_across_interleaved_chunks():
    mapper = ChatStream()
    alternate = {
        "index": 1,
        "delta": {"content": "other", "tool_calls": [{"function": {"name": "write"}}]},
    }
    selected = {"index": 0, "delta": {"content": "selected"}, "finish_reason": "stop"}
    assert mapper.on_event(event({"choices": [alternate]})) == []
    assert mapper.on_event(event({"choices": [alternate, selected]})) == [
        {"type": "text_delta", "text": "selected"}
    ]
    assert mapper.on_event(event({"choices": [{"index": 1, "finish_reason": "tool_calls"}]})) == []
    assert mapper.on_event(SseEvent(None, "[DONE]")) == [
        {"type": "done", "stop": {"kind": "end_turn"}}
    ]


def test_chat_explains_when_only_an_unrequested_choice_was_sent():
    mapper = ChatStream()
    assert (
        mapper.on_event(
            event(
                {"choices": [{"index": 1, "delta": {"content": "other"}, "finish_reason": "stop"}]}
            )
        )
        == []
    )
    with pytest.raises(GearFifthError, match="omitted the requested first choice"):
        mapper.on_event(SseEvent(None, "[DONE]"))


def test_chat_an_empty_finish_placeholder_does_not_end_argument_collection():
    mapper = ChatStream()
    first = {"index": 0, "id": "a", "function": {"name": "read", "arguments": '{"path":'}}
    last = {"index": 0, "function": {"arguments": '"a.py"}'}}
    mapper.on_event(event({"choices": [{"delta": {"tool_calls": [first]}, "finish_reason": ""}]}))
    mapper.on_event(
        event({"choices": [{"delta": {"tool_calls": [last]}, "finish_reason": "stop"}]})
    )
    assert mapper.on_end()[0] == {
        "type": "tool_call",
        "call": {"id": "a", "name": "read", "arguments": {"path": "a.py"}},
    }


def test_chat_whole_reply_uses_the_same_choice_as_streaming():
    raw = {
        "choices": [
            {
                "index": 1,
                "message": {"tool_calls": [{"function": {"name": "write"}}]},
                "finish_reason": "tool_calls",
            },
            {"index": 0, "message": {"content": "selected"}, "finish_reason": "stop"},
        ]
    }
    assert ChatStream().complete(raw) == [
        {"type": "text_delta", "text": "selected"},
        {"type": "done", "stop": {"kind": "end_turn"}},
    ]
