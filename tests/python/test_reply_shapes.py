"""Every field of every reply event, of every server adapter, set to every wrong kind.

The user must never see a Python exception's name: a field of the wrong kind is
either one Gear Fifth does not need, or the reply fails with the one plain
message that the server sent something Gear Fifth could not read, naming the field.
The same holds for whole replies that a server sent without streaming.
"""

import asyncio
import copy
import json

import httpx
import pytest
from test_stream_endings import (
    ANTHROPIC,
    CHAT,
    CONTENT_TYPES,
    OLLAMA,
    RESPONSES,
    encode_chat,
    encode_named,
    encode_ndjson,
    provider,
)

from gearfifth.protocol import GearFifthError

UNREADABLE = "the server sent a reply Gear Fifth could not read"


def kind_of(value):
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true or false"
    if isinstance(value, (int, float)):
        return "a number"
    return {str: "text", list: "a list", dict: "an object"}[type(value)]


WRONG = [None, True, 7, 1.5, "x", [], {}, [1], {"x": 1}]
RAW_WORDS = ("Error", "Exception", "NoneType", "attribute", "subscriptable", "Traceback")

WHOLE = {
    "chat": {
        "object": "chat.completion",
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": "Let me look.",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {"name": "read", "arguments": '{"path": "value.txt"}'},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 10, "completion_tokens": 5},
    },
    "anthropic": {
        "type": "message",
        "content": [
            {"type": "text", "text": "Let me look."},
            {"type": "tool_use", "id": "t1", "name": "read", "input": {"path": "value.txt"}},
        ],
        "stop_reason": "tool_use",
        "usage": {"input_tokens": 10, "output_tokens": 5},
    },
    "responses": {
        "object": "response",
        "status": "completed",
        "output": copy.deepcopy(RESPONSES[-1]["response"]["output"]),
        "usage": {"input_tokens": 10, "output_tokens": 5},
    },
    # Ollama's reply without streaming is the one line a stream ends with.
    "ollama": {
        "model": "m",
        "message": {
            "role": "assistant",
            "content": "Let me look.",
            "tool_calls": [
                {"function": {"index": 0, "name": "read", "arguments": {"path": "value.txt"}}}
            ],
        },
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 10,
        "eval_count": 5,
    },
}
STREAMS = {
    "chat": (CHAT, encode_chat),
    "anthropic": (ANTHROPIC, encode_named),
    "responses": (RESPONSES, encode_named),
    "ollama": (OLLAMA, encode_ndjson),
}
# The adapters whose stream events carry their type as the SSE event name.
NAMED = ("anthropic", "responses")


def paths(value, prefix=()):
    """Every place in a JSON value, the value itself first."""
    yield prefix
    if isinstance(value, dict):
        for key, inner in value.items():
            yield from paths(inner, (*prefix, key))
    elif isinstance(value, list):
        for index, inner in enumerate(value):
            yield from paths(inner, (*prefix, index))


def replaced(value, path, new):
    if not path:
        return new
    value = copy.deepcopy(value)
    target = value
    for step in path[:-1]:
        target = target[step]
    target[path[-1]] = new
    return value


def field_name(path):
    text = ""
    for step in path:
        text += f"[{step}]" if isinstance(step, int) else (f".{step}" if text else str(step))
    return text


def outcome(name, body, content_type):
    def respond(_request):
        return httpx.Response(200, headers={"content-type": content_type}, content=body)

    async def collect():
        stream = provider(name, httpx.MockTransport(respond)).stream(
            {"model": "m", "system": "", "messages": [], "tools": []}
        )
        return [item async for item in stream]

    try:
        return asyncio.run(collect()), None
    except GearFifthError as error:
        return None, error


CHECKED = {"count": 0}


def check(name, mutated_body, content_type, path, wrong, problems):
    CHECKED["count"] += 1
    items, error = outcome(name, mutated_body, content_type)
    if error is None:
        return
    message = error.message
    where = f"{name} {field_name(path) or '(whole event)'} = {json.dumps(wrong)}"
    if any(word in message for word in RAW_WORDS):
        problems.append(f"{where}: raw message {message!r}")
    elif message.startswith(UNREADABLE):
        if " at http" in message:
            problems.append(f"{where}: the last-resort message, without the field: {message!r}")
        elif path and field_name(path) not in message and "event is" not in message:
            # A wrong kind deeper down may be reported at the first wrong field above it.
            named = [field_name(path[:depth]) for depth in range(len(path), 0, -1)]
            if not any(part and part in message for part in named):
                problems.append(f"{where}: the field is not named: {message!r}")


@pytest.mark.parametrize("name", ["chat", "anthropic", "responses", "ollama"])
def test_wrong_kinds_in_stream_events_get_one_plain_message(name):
    CHECKED["count"] = 0
    events, encode = STREAMS[name]
    problems = []
    for index, event in enumerate(events):
        if isinstance(event, str):
            continue
        for path in paths(event):
            original = replaced(event, (), event)
            current = original
            for step in path:
                current = current[step]
            for wrong in WRONG:
                if kind_of(wrong) == kind_of(current) and wrong == current:
                    continue
                if kind_of(wrong) == kind_of(current) and not isinstance(wrong, (dict, list)):
                    continue
                mutated = events[:index] + [replaced(event, path, wrong)] + events[index + 1 :]
                if name in NAMED and not isinstance(mutated[index], dict):
                    body = b"event: x\ndata: " + json.dumps(mutated[index]).encode() + b"\n\n"
                    body = encode(events[:index]) + body + encode(events[index + 1 :])
                elif name in NAMED and not isinstance(mutated[index].get("type"), str):
                    body = encode(events[:index])
                    body += b"data: " + json.dumps(mutated[index]).encode() + b"\n\n"
                    body += encode(events[index + 1 :])
                else:
                    body = encode(mutated)
                kind = CONTENT_TYPES.get(name, "text/event-stream")
                check(name, body, kind, (index, *path), wrong, problems)
    assert not problems, "\n".join(problems[:40])
    assert CHECKED["count"] > 200


@pytest.mark.parametrize("name", ["chat", "anthropic", "responses", "ollama"])
def test_wrong_kinds_in_whole_replies_get_one_plain_message(name):
    CHECKED["count"] = 0
    reply = WHOLE[name]
    problems = []
    items, error = outcome(name, json.dumps(reply).encode(), "application/json")
    assert error is None and items[-1]["type"] == "done", error
    for path in paths(reply):
        current = reply
        for step in path:
            current = current[step]
        for wrong in WRONG:
            if kind_of(wrong) == kind_of(current) and not isinstance(wrong, (dict, list)):
                continue
            body = json.dumps(replaced(reply, path, wrong)).encode()
            check(name, body, "application/json", path, wrong, problems)
    assert not problems, "\n".join(problems[:40])
    assert CHECKED["count"] > 100


FAILURES = [
    httpx.ConnectError("All connection attempts failed"),
    httpx.ConnectTimeout("timed out"),
    httpx.ReadTimeout("timed out"),
    httpx.WriteTimeout("timed out"),
    httpx.RemoteProtocolError("Server disconnected without sending a response."),
    httpx.ReadError("[Errno 54] Connection reset by peer"),
    httpx.WriteError("[Errno 32] Broken pipe"),
    httpx.ProxyError("407 Proxy Authentication Required"),
]


@pytest.mark.parametrize("name", ["chat", "anthropic", "responses", "ollama"])
@pytest.mark.parametrize("failure", FAILURES, ids=lambda failure: type(failure).__name__)
def test_a_failed_connection_is_told_in_words(name, failure):
    def respond(_request):
        raise failure

    async def collect():
        stream = provider(name, httpx.MockTransport(respond)).stream(
            {"model": "m", "system": "", "messages": [], "tools": []}
        )
        return [item async for item in stream]

    with pytest.raises(GearFifthError) as caught:
        asyncio.run(collect())
    message = caught.value.message
    assert caught.value.code == "provider_network"
    assert type(failure).__name__ not in message and "[Errno" not in message, message
    # For Ollama, a refused connection first says how to start it.
    message = message.removeprefix("Ollama does not answer; start it with `ollama serve`. M")
    assert message.removeprefix("m").startswith("odel connection to http://127.0.0.1:9")
