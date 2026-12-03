"""Malformed stream endings, for every server adapter, through the real agent.

Each adapter's valid reply (text, then one tool call) is changed one event at a
time: the event left out, sent twice, swapped with the next one, or the stream
cut after it. Whatever the reply, the text the user was shown is the text that
is saved, and a tool call the server began is never dropped without an error
the user sees, nor run with other arguments than the server finished sending.
"""

import asyncio
import json

import httpx
import pytest

from gearfifth.config import default_config
from gearfifth.core import Agent
from gearfifth.providers.anthropic import AnthropicProvider
from gearfifth.providers.common import RetryPolicy
from gearfifth.providers.ollama import OllamaProvider
from gearfifth.providers.openai import OpenAiCompatProvider
from gearfifth.providers.responses import ResponsesProvider
from gearfifth.session import Session
from gearfifth.tools import ToolRegistry

ARGUMENTS = {"path": "value.txt"}
EXCEPTION_NAMES = ("Error:", "Exception", "NoneType", "object has no attribute", "subscriptable")


def chat(*parts, finish=None):
    choice = {"index": 0, "delta": parts[0] if parts else {}}
    if finish:
        choice["finish_reason"] = finish
    return {"choices": [choice]}


def tool_part(**fields):
    return {"tool_calls": [{"index": 0, **fields}]}


CHAT = [
    chat({"content": "Let me "}),
    chat({"content": "look."}),
    chat(tool_part(id="c1", type="function", function={"name": "read", "arguments": ""})),
    chat(tool_part(function={"arguments": '{"path": '})),
    chat(tool_part(function={"arguments": '"value.txt"}'})),
    chat({}, finish="tool_calls"),
    {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5}},
    "[DONE]",
]
ANTHROPIC = [
    {"type": "message_start", "message": {"usage": {"input_tokens": 10, "output_tokens": 1}}},
    {"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Let me "}},
    {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "look."}},
    {"type": "content_block_stop", "index": 0},
    {
        "type": "content_block_start",
        "index": 1,
        "content_block": {"type": "tool_use", "id": "t1", "name": "read", "input": {}},
    },
    {
        "type": "content_block_delta",
        "index": 1,
        "delta": {"type": "input_json_delta", "partial_json": '{"path": '},
    },
    {
        "type": "content_block_delta",
        "index": 1,
        "delta": {"type": "input_json_delta", "partial_json": '"value.txt"}'},
    },
    {"type": "content_block_stop", "index": 1},
    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}, "usage": {"output_tokens": 5}},
    {"type": "message_stop"},
]
MESSAGE = {"type": "message", "content": [{"type": "output_text", "text": "Let me look."}]}
FUNCTION = {"type": "function_call", "call_id": "f1", "name": "read"}
RESPONSES = [
    {"type": "response.output_item.added", "output_index": 0, "item": {"type": "message"}},
    {"type": "response.output_text.delta", "output_index": 0, "delta": "Let me "},
    {"type": "response.output_text.delta", "output_index": 0, "delta": "look."},
    {"type": "response.output_item.done", "output_index": 0, "item": MESSAGE},
    {"type": "response.output_item.added", "output_index": 1, "item": FUNCTION},
    {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": '{"path": '},
    {"type": "response.function_call_arguments.delta", "output_index": 1, "delta": '"value.txt"}'},
    {
        "type": "response.output_item.done",
        "output_index": 1,
        "item": {**FUNCTION, "arguments": '{"path": "value.txt"}'},
    },
    {
        "type": "response.completed",
        "response": {
            "output": [MESSAGE, {**FUNCTION, "arguments": '{"path": "value.txt"}'}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    },
]


def ollama(**message):
    return {"model": "m", "message": {"role": "assistant", "content": "", **message}, "done": False}


OLLAMA = [
    ollama(content="Let me "),
    ollama(content="look."),
    ollama(tool_calls=[{"function": {"index": 0, "name": "read", "arguments": ARGUMENTS}}]),
    {
        "model": "m",
        "message": {"role": "assistant", "content": ""},
        "done": True,
        "done_reason": "stop",
        "prompt_eval_count": 10,
        "eval_count": 5,
    },
]


def encode_chat(events):
    return b"".join(
        b"data: " + (event if isinstance(event, str) else json.dumps(event)).encode() + b"\n\n"
        for event in events
    )


def encode_named(events):
    return b"".join(
        b"event: " + event["type"].encode() + b"\ndata: " + json.dumps(event).encode() + b"\n\n"
        for event in events
    )


def encode_ndjson(events):
    return b"".join(json.dumps(event).encode() + b"\n" for event in events)


def chat_begun(events):
    return any(isinstance(event, dict) and "tool_calls" in json.dumps(event) for event in events)


def anthropic_begun(events):
    return any(
        "tool_use" in json.dumps(event.get("content_block", {}))
        or event.get("delta", {}).get("type") == "input_json_delta"
        for event in events
    )


def responses_begun(events):
    return any("function_call" in json.dumps(event) for event in events)


def ollama_begun(events):
    """A tool call before the line that ends the reply; Ollama reads nothing after it."""
    for event in events:
        if event.get("done") is True:
            return False
        if "tool_calls" in event["message"]:
            return True
    return False


FOLLOW_UP = {
    "chat": encode_chat([chat({"content": "Finished."}), chat({}, finish="stop"), "[DONE]"]),
    "anthropic": encode_named(
        [
            ANTHROPIC[0],
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Finished."},
            },
            {"type": "content_block_stop", "index": 0},
            {"type": "message_delta", "delta": {"stop_reason": "end_turn"}},
            {"type": "message_stop"},
        ]
    ),
    "responses": encode_named(
        [
            {"type": "response.output_text.delta", "output_index": 0, "delta": "Finished."},
            {"type": "response.completed", "response": {"output": []}},
        ]
    ),
    "ollama": encode_ndjson([ollama(content="Finished."), {**ollama(), "done": True}]),
}
ADAPTERS = {
    "chat": (CHAT, encode_chat, chat_begun),
    "anthropic": (ANTHROPIC, encode_named, anthropic_begun),
    "responses": (RESPONSES, encode_named, responses_begun),
    "ollama": (OLLAMA, encode_ndjson, ollama_begun),
}
CONTENT_TYPES = {"ollama": "application/x-ndjson"}


class ChatOnly(httpx.AsyncBaseTransport):
    """Ollama's window reads (``/api/show``, ``/api/ps``) find nothing; the chat goes on."""

    def __init__(self, inner):
        self.inner = inner

    async def handle_async_request(self, request):
        if request.url.path in ("/api/show", "/api/ps"):
            return httpx.Response(404)
        return await self.inner.handle_async_request(request)


def provider(name, transport):
    retry = RetryPolicy(max_attempts=1)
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


def mutations(events):
    """Every stream with one event left out, doubled, swapped with the next, or cut after."""
    for index in range(len(events)):
        yield f"without {index}", events[:index] + events[index + 1 :], True
        yield f"twice {index}", events[: index + 1] + events[index:], True
        if index + 1 < len(events):
            swapped = events[:index] + [events[index + 1], events[index]] + events[index + 2 :]
            yield f"swapped {index}", swapped, True
        yield f"cut after {index}", events[: index + 1], False


def cases():
    for name, (events, _, _) in ADAPTERS.items():
        for label, changed, _ in mutations(events):
            yield pytest.param(name, changed, id=f"{name}: {label}")
        yield pytest.param(name, events, id=f"{name}: valid")


def run_agent(tmp_path, name, body):
    sent = []

    def respond(request):
        sent.append(request)
        content = body if len(sent) == 1 else FOLLOW_UP[name]
        kind = CONTENT_TYPES.get(name, "text/event-stream")
        return httpx.Response(200, headers={"content-type": kind}, content=content)

    workspace, home = tmp_path / "project", tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    (workspace / "value.txt").write_text("hello\n")
    config = default_config()
    config.update(mode="build", home=str(home))
    model = provider(name, httpx.MockTransport(respond))
    session = Session(home / "sessions")
    emitted = []
    agent = Agent(
        config,
        workspace,
        model,
        ToolRegistry(workspace, config),
        session,
        emitted.append,
        lambda request: True,
    )
    try:
        report = asyncio.run(agent.run_task("work"))
    finally:
        agent.close()
        session.close()
    return report, list(session.events), emitted


@pytest.mark.parametrize(("name", "events"), list(cases()))
def test_what_was_shown_is_saved_and_no_tool_call_is_lost(tmp_path, name, events):
    _, encode, begun = ADAPTERS[name]
    report, journal, emitted = run_agent(tmp_path, name, encode(events))
    shown = ""
    for item in emitted:
        if item.get("type") == "assistant_delta":
            shown += item["text"]
        elif item.get("kind", {}).get("type") in {"assistant_message", "error", "turn_ended"}:
            break  # Only the first reply's text.
    kinds = [event["kind"] for event in journal]
    replies = [kind for kind in kinds if kind["type"] == "assistant_message"]
    first = replies[0]["content"] if replies else []
    saved = "".join(block.get("text", "") for block in first if block["type"] == "text")
    assert saved.replace("(no answer)", "") == shown
    errors = [kind["error"]["message"] for kind in kinds if kind["type"] == "error"]
    for message in errors:
        assert not any(word in message for word in EXCEPTION_NAMES), message
    requested = {
        kind["call"]["id"]: kind["call"] for kind in kinds if kind["type"] == "tool_call_requested"
    }
    for kind in kinds:
        if kind["type"] == "tool_started":
            # A call runs only with the arguments the server finished sending.
            assert requested[kind["call_id"]]["arguments"] == ARGUMENTS
    if begun(events):
        offered = any(block["type"] == "tool_use" for block in first)
        assert offered or errors, "a tool call the server began disappeared without an error"
    if not errors:
        assert report["stop"] == "completed"
