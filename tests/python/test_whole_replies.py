"""Successful replies that are not an event stream, for every server adapter.

A server that ignores the request to stream, or a gateway in front of it, can
answer 200 with a whole JSON answer, a JSON error, a web page, or an event stream
under another content type. A whole answer is used; anything else is reported in
the server's own words; none of them is sent again. A reply that holds nothing,
or keep-alive comments only, delivered nothing: it is sent again, as after a
dropped connection.
"""

import asyncio
import json

import httpx
import pytest
from test_reply_shapes import WHOLE
from test_stream_endings import (
    ANTHROPIC,
    CHAT,
    OLLAMA,
    RESPONSES,
    ChatOnly,
    encode_chat,
    encode_named,
    encode_ndjson,
)

from gearfifth.protocol import GearFifthError
from gearfifth.providers.anthropic import AnthropicProvider
from gearfifth.providers.common import RetryPolicy
from gearfifth.providers.ollama import OllamaProvider
from gearfifth.providers.openai import OpenAiCompatProvider
from gearfifth.providers.responses import ResponsesProvider

STREAMS = {
    "chat": encode_chat(CHAT),
    "anthropic": encode_named(ANTHROPIC),
    "responses": encode_named(RESPONSES),
    "ollama": encode_ndjson(OLLAMA),
}
NAMES = ["chat", "anthropic", "responses", "ollama"]


def provider(name, transport):
    # Retries without waiting, so that a request sent again would be seen at once.
    retry = RetryPolicy(max_attempts=3, base_delay=0, max_delay=0)
    if name == "chat":
        return OpenAiCompatProvider(
            "openai-compatible",
            "http://127.0.0.1:9/v1",
            None,
            "m",
            retry=retry,
            transport=transport,
        )
    if name == "ollama":
        return OllamaProvider(
            "ollama", "http://127.0.0.1:9/v1", None, "m", retry=retry, transport=ChatOnly(transport)
        )
    if name == "anthropic":
        return AnthropicProvider(
            None, "m", base_url="http://127.0.0.1:9", retry=retry, transport=transport
        )
    return ResponsesProvider(
        "openai-responses", "http://127.0.0.1:9/v1", None, "m", retry=retry, transport=transport
    )


def run(name, body, content_type):
    sent = []

    def respond(request):
        sent.append(request)
        headers = {"content-type": content_type} if content_type else {}
        return httpx.Response(200, headers=headers, content=body)

    async def collect():
        stream = provider(name, httpx.MockTransport(respond)).stream(
            {"model": "m", "system": "", "messages": [], "tools": []}
        )
        return [item async for item in stream]

    try:
        return asyncio.run(collect()), None, len(sent)
    except GearFifthError as error:
        return None, error, len(sent)


def answer_of(items):
    text = "".join(item["text"] for item in items if item["type"] == "text_delta")
    calls = [item["call"] for item in items if item["type"] == "tool_call"]
    return text, calls, items[-1]


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    "content_type",
    [
        "application/json",
        "application/json; charset=utf-8",
        "text/event-stream",
        "text/plain",
        None,
    ],
)
def test_a_whole_answer_is_used_once(name, content_type):
    items, error, sent = run(name, json.dumps(WHOLE[name]).encode(), content_type)
    assert error is None, error
    text, calls, last = answer_of(items)
    assert text == "Let me look."
    assert [(call["name"], call["arguments"]) for call in calls] == [
        ("read", {"path": "value.txt"})
    ]
    assert last == {"type": "done", "stop": {"kind": "tool_use"}}
    assert {"type": "usage", "usage": {"input_tokens": 10, "output_tokens": 5}} in items
    assert sent == 1


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    "content_type", ["application/json", "text/plain", "application/octet-stream", None]
)
def test_a_stream_under_another_content_type_is_read_as_a_stream(name, content_type):
    items, error, sent = run(name, b"\n" + STREAMS[name], content_type)
    assert error is None, error
    text, calls, _ = answer_of(items)
    assert (text, [call["arguments"] for call in calls]) == (
        "Let me look.",
        [{"path": "value.txt"}],
    )
    assert sent == 1


ERRORS = [
    ({"error": {"message": "model is loading", "type": "server_error"}}, "model is loading"),
    ({"error": "upstream timed out"}, "upstream timed out"),
    ({"detail": "Not Found"}, "Not Found"),
    ({"message": "Internal Server Error"}, "Internal Server Error"),
]


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(("body", "words"), ERRORS)
@pytest.mark.parametrize("content_type", ["application/json", "text/event-stream"])
def test_an_error_body_is_reported_in_the_servers_words_and_not_sent_again(
    name, body, words, content_type
):
    _, error, sent = run(name, json.dumps(body).encode(), content_type)
    assert error.code == "provider_protocol" and not error.retryable
    assert error.message == f"the server answered with an error instead of a reply: {words}"
    assert sent == 1


@pytest.mark.parametrize("name", NAMES)
def test_a_context_overflow_error_body_keeps_its_meaning(name):
    body = {"error": {"message": "This model's maximum context length is 8192 tokens"}}
    _, error, sent = run(name, json.dumps(body).encode(), "application/json")
    assert error.code == "provider_context_too_long" and sent == 1


PAGE = b"<!DOCTYPE html><html><head><title>502 Bad Gateway</title></head><body><h1>502</h1></body></html>"


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(
    ("body", "content_type", "message"),
    [
        (
            PAGE,
            "text/html",
            "the server answered with a web page instead of a stream of events (text/html): 502 Bad Gateway",
        ),
        (
            b"<html><body>Please sign in</body></html>",
            None,
            "the server answered with a web page instead of a stream of events (no content type): Please sign in",
        ),
        (
            b"Service Unavailable",
            "text/plain",
            "the server answered with something that is not a stream of events (text/plain): Service Unavailable",
        ),
        (
            b'{"choices": [',
            "application/json",
            'the server answered with something that is not a stream of events (application/json): {"choices": [',
        ),
        (
            b'{"id": "x"}',
            "application/json",
            'the server answered with JSON that is not a model reply (application/json): {"id": "x"}',
        ),
    ],
)
def test_anything_else_is_named_for_what_it_is_and_not_sent_again(
    name, body, content_type, message
):
    _, error, sent = run(name, body, content_type)
    assert (error.code, error.message, error.retryable) == ("provider_protocol", message, False)
    assert sent == 1


@pytest.mark.parametrize("name", NAMES)
def test_a_whole_answer_that_says_error_null_is_used(name):
    body = json.dumps({**WHOLE[name], "error": None}).encode()
    items, error, sent = run(name, body, "application/json")
    assert error is None and answer_of(items)[0] == "Let me look." and sent == 1


NO_EVENT = "the server closed the stream before it sent any event"
NOTHING = [
    (b"", "text/event-stream", NO_EVENT),
    (b"", "application/json", "the server closed the connection without a reply"),
    (b"  \n", None, "the server closed the connection without a reply"),
    # DeepSeek's documented keep-alive comments, then a close (api-docs.deepseek.com/quick_start/rate_limit).
    (
        b": keep-alive\n\n: keep-alive\n\n",
        "text/event-stream",
        NO_EVENT + " (it sent only keep-alive comments)",
    ),
    # OpenRouter's comments (openrouter.ai/docs/api/reference/streaming), with no content type.
    (b": OPENROUTER PROCESSING\n\n", None, NO_EVENT + " (it sent only keep-alive comments)"),
]


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(("body", "content_type", "message"), NOTHING)
def test_a_reply_that_delivered_nothing_is_sent_again(name, body, content_type, message):
    _, error, sent = run(name, body, content_type)
    assert (error.code, error.message) == ("provider_network", f"after 3 attempts, {message}")
    assert sent == 3


@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize(("body", "content_type", "message"), NOTHING)
def test_a_reply_that_delivered_nothing_is_answered_on_the_next_attempt(
    name, body, content_type, message
):
    sent = []

    def respond(request):
        sent.append(request)
        if len(sent) == 1:
            headers = {"content-type": content_type} if content_type else {}
            return httpx.Response(200, headers=headers, content=body)
        return httpx.Response(
            200, headers={"content-type": "text/event-stream"}, content=STREAMS[name]
        )

    async def collect():
        stream = provider(name, httpx.MockTransport(respond)).stream(
            {"model": "m", "system": "", "messages": [], "tools": []}
        )
        return [item async for item in stream]

    items = asyncio.run(collect())
    assert answer_of(items)[0] == "Let me look." and len(sent) == 2
    assert {
        "type": "retrying",
        "attempt": 2,
        "of": 3,
        "reason": "a reply that ended early",
    } in items
