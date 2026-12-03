"""OpenAI Chat Completions and compatible endpoints, including Ollama."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Iterator
from contextlib import aclosing

import httpx

from gearfifth.protocol import GearFifthError
from gearfifth.providers.common import (
    ANY,
    MAX_TOOL_ARGUMENTS_BYTES,
    UNREADABLE,
    Either,
    ModelOptions,
    Opt,
    RetryPolicy,
    apply_options,
    check_base_url,
    check_effort,
    check_shape,
    context_overflow,
    dumps,
    option_capabilities,
    optional_counts,
    parse_event,
    protocol_error,
    replayed_arguments,
    request_tools,
    shorten,
    stop,
    text_of,
    too_large,
    tool_arguments,
)
from gearfifth.providers.http import NOT_RUNNING, open_stream
from gearfifth.providers.presets import GENERIC_TOOL_HINT
from gearfifth.providers.sse import SseEvent
from gearfifth.providers.window import PROBES, server_tools, small_window_notice, window_probe

OPENAI_BASE_URL = "https://api.openai.com/v1"
OLLAMA_BASE_URL = "http://localhost:11434/v1"


REASONING_FIELDS = ("reasoning_content", "reasoning")
# Refusals of tool definitions by servers or models without tool calls, for example
# vLLM without --enable-auto-tool-choice, Ollama's "does not support tools", or
# llama.cpp's "tools param requires --jinja flag".
TOOL_REFUSAL = re.compile(
    r"tool[^.]{0,80}(support|enable|requires|parser|jinja|not allowed)"
    r"|(support|enable)[^.]{0,40}tool"
)


def captured_reasoning(message: dict) -> list[dict]:
    """Unsigned thinking blocks: reasoning text a Chat Completions server sent separately."""
    return [
        block
        for block in message["content"]
        if block["type"] == "thinking" and not block.get("signature") and block.get("thinking")
    ]


def current_turn(messages: list[dict]) -> int:
    """The index of the last message that sends user text, or -1 when none does.

    The assistant turns after it answer that text: within a task, the tool
    rounds of one request. Chat templates such as Qwen's and gpt-oss's keep the
    reasoning of exactly these turns, so sending it back for them, and only for
    them, keeps each request of a task an extension of the one before.
    """
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if message["role"] == "user" and any(
            block["type"] == "text" and block["text"] for block in message["content"]
        ):
            return index
    return -1


def request_body(
    request: dict,
    max_tokens_field: str = "max_tokens",
    *,
    replay_reasoning: bool = False,
    task_reasoning: bool = False,
    stream_usage: bool = True,
) -> dict:
    """Chat Completions body.

    With ``replay_reasoning``, reasoning a server returned in a separate field is
    sent back on the same assistant message, in the field the server used; with
    ``task_reasoning``, only for the turns after the last user text
    (``current_turn``). Signed thinking from other APIs is never sent here.
    """
    messages = []
    if request.get("system"):
        messages.append({"role": "system", "content": request["system"]})
    start = current_turn(request.get("messages", []))
    for index, message in enumerate(request.get("messages", [])):
        text, calls = [], []
        kept = replay_reasoning or (task_reasoning and index > start)
        reasoning = captured_reasoning(message) if kept else []
        for block in message["content"]:
            if block["type"] == "text" and block["text"]:
                text.append(block["text"])
            elif block["type"] == "tool_use":
                calls.append(
                    {
                        "id": block["id"],
                        "type": "function",
                        "function": {
                            "name": block["name"],
                            "arguments": dumps(replayed_arguments(block["arguments"])),
                        },
                    }
                )
            elif block["type"] == "tool_result":
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": block["call_id"],
                        "content": ("ERROR: " if block.get("is_error") else "") + block["output"],
                    }
                )
        joined = "\n".join(text)
        if message["role"] == "user" and joined:
            messages.append({"role": "user", "content": joined})
        elif message["role"] == "assistant" and (joined or calls or reasoning):
            item = {"role": "assistant", "content": joined or None}
            if reasoning:
                field = reasoning[0].get("field")
                field = field if field in REASONING_FIELDS else REASONING_FIELDS[0]
                item[field] = "\n".join(block["thinking"] for block in reasoning)
            if calls:
                item["tool_calls"] = calls
            messages.append(item)
    body = {"model": request["model"], "messages": messages, "stream": True}
    if stream_usage:
        body["stream_options"] = {"include_usage": True}
    if request.get("tools"):
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": tool["name"],
                    "description": tool["description"],
                    "parameters": tool["input_schema"],
                },
            }
            for tool in request["tools"]
        ]
    if request.get("max_output_tokens") is not None:
        body[max_tokens_field] = request["max_output_tokens"]
    if request.get("temperature") is not None:
        body["temperature"] = request["temperature"]
    return body


_COUNTS = Opt({"prompt_tokens": ANY, "completion_tokens": ANY, "prompt_tokens_details": Opt({})})
_TOOL_CALL = {
    "index": Opt(int),
    "id": Opt(str),
    "function": Opt({"name": Opt(str), "arguments": Opt(Either(str, dict))}),
}
# Mistral's reasoning models send content as a list of parts: "thinking" (a list of
# text parts) and "text".
_PART = {
    "type": Opt(str),
    "text": Opt(str),
    "thinking": Opt(Either(str, [{"type": Opt(str), "text": Opt(str)}])),
}
_DELTA = {
    "content": Opt(Either(str, [_PART])),
    "refusal": Opt(str),
    **{field: Opt(str) for field in REASONING_FIELDS},
    "tool_calls": Opt([_TOOL_CALL]),
}
# The fields of a stream event that Gear Fifth reads; usage counts are checked one by one.
CHAT_EVENT = {
    "usage": _COUNTS,
    "choices": Opt([{"index": Opt(int), "delta": Opt(_DELTA), "finish_reason": Opt(str)}]),
}
# A whole reply, from a server that answered without streaming.
CHAT_REPLY = {
    "usage": _COUNTS,
    "choices": [{"index": Opt(int), "message": Opt(_DELTA), "finish_reason": Opt(str)}],
}
CHAT_STOPS = {
    "stop": "end_turn",
    "tool_calls": "tool_use",
    "function_call": "tool_use",
    "length": "max_tokens",
    "content_filter": "refusal",
}


def _argument_text(value) -> str:
    """Tool-call arguments as text; some servers send them as a JSON object."""
    if isinstance(value, dict):
        return dumps(value)
    return value or ""


def _unambiguous_object(text: str) -> str | None:
    """Compare repeated IDs only when their JSON has a single typed interpretation."""

    def unique(pairs):
        value = dict(pairs)
        if len(value) != len(pairs):
            raise ValueError("duplicate object key")
        return value

    try:
        value = json.loads(text if text.strip() else "{}", object_pairs_hook=unique)
        return dumps(value) if isinstance(value, dict) else None
    except (ValueError, RecursionError):
        return None


class ChatStream:
    event_limit = 1024 * 1024
    source = "Chat Completions event"

    def __init__(self, max_tool_arguments: int = MAX_TOOL_ARGUMENTS_BYTES):
        self.calls: list[dict] = []
        self.usage = None
        self.stop = None
        self.done = False
        self.saw_selected_choice = False
        self.saw_other_choice = False
        self.late_tool_input = False
        self.max_tool_arguments = max_tool_arguments
        self.text = ""
        self.reasoning = ""
        self.reasoning_field: str | None = None

    def _first_choice(self, choices: list[dict] | None) -> dict | None:
        # The request asks for one answer. Other choices have their own text,
        # tool calls and finish reasons, even when their chunks are interleaved.
        for position, choice in enumerate(choices or []):
            index = choice.get("index")
            if (position if index is None else index) == 0:
                self.saw_selected_choice = True
                return choice
            self.saw_other_choice = True
        return None

    def _call_for(self, part: dict) -> dict:
        index, identifier = part.get("index"), part.get("id") or None
        function = part.get("function") or {}
        position = None
        if index is not None:
            position = next(
                (i for i in reversed(range(len(self.calls))) if self.calls[i]["index"] == index),
                None,
            )
        elif identifier is not None:
            position = next(
                (i for i in reversed(range(len(self.calls))) if self.calls[i]["id"] == identifier),
                None,
            )
        elif "name" not in function and self.calls:
            position = len(self.calls) - 1
        if position is not None and (
            not identifier or self.calls[position]["id"] in (None, identifier)
        ):
            return self.calls[position]
        call = {"index": index, "id": None, "name": "", "arguments": ""}
        self.calls.append(call)
        return call

    def _finish(self) -> list[dict]:
        if self.saw_other_choice and not self.saw_selected_choice:
            raise protocol_error(
                "the server sent other choices but omitted the requested first choice"
            )
        if self.late_tool_input:
            raise protocol_error("the server sent tool-call input after the choice had finished")
        out = []
        explicit = {}
        for position, call in enumerate(self.calls):
            index = call["index"] if call["index"] is not None else position
            identifier = call["id"]
            arguments = tool_arguments(call["arguments"])
            tool = {
                "id": identifier or f"call_{index}",
                "name": call["name"],
                "arguments": arguments,
            }
            if identifier:
                # Slots in this reply share the provider's explicit identity. A label
                # reused on a later turn may represent a legitimately new invocation.
                earlier = explicit.get(identifier)
                if earlier is not None:
                    if earlier["name"] == call["name"] and isinstance(arguments, dict):
                        original = _unambiguous_object(earlier["arguments"])
                        if original is not None and original == _unambiguous_object(
                            call["arguments"]
                        ):
                            continue
                    raise protocol_error(
                        "the server reused a tool call ID for different or ambiguous inputs in one reply"
                    )
                explicit[identifier] = call
            out.append({"type": "tool_call", "call": tool})
        reason = self.stop or {"kind": "tool_use" if out else "end_turn"}
        if reason["kind"] == "tool_use" and not out:
            # The server says the reply ends in a tool call it never sent.
            raise protocol_error(
                "the server ended the reply with a tool call (finish_reason tool_calls) "
                "but sent no tool call"
            )
        if self.reasoning:
            # Keep the reasoning as an unsigned thinking block, ahead of the reply,
            # so that a server which needs it back can receive it on replay.
            blocks = [
                {
                    "type": "thinking",
                    "thinking": self.reasoning,
                    "signature": "",
                    "field": self.reasoning_field,
                }
            ]
            if self.text:
                blocks.append({"type": "text", "text": self.text})
            blocks.extend({"type": "tool_use", **item["call"]} for item in out)
            out.append({"type": "content", "blocks": blocks})
        out.append({"type": "done", "stop": reason})
        self.calls.clear()
        self.done = True
        return out

    def _usage(self, used) -> list[dict]:
        if not isinstance(used, dict):
            return []
        usage = optional_counts(
            input_tokens=used.get("prompt_tokens"),
            output_tokens=used.get("completion_tokens"),
            cache_read_tokens=(used.get("prompt_tokens_details") or {}).get("cached_tokens"),
        )
        if self.usage == usage:
            return []
        self.usage = usage
        return [{"type": "usage", "usage": usage}]

    def _delta(self, delta: dict) -> list[dict]:
        out = []
        for field in REASONING_FIELDS:
            part = delta.get(field)
            if part:
                # One server uses one field; the first one seen names it for replay.
                self.reasoning_field = self.reasoning_field or field
                if field == self.reasoning_field:
                    self.reasoning += part
        content = delta.get("content")
        if isinstance(content, list):
            content = self._parts(content)
        for text in (content, delta.get("refusal")):
            if text:
                self.text += text
                out.append({"type": "text_delta", "text": text})
        for part in delta.get("tool_calls") or []:
            call = self._call_for(part)
            if part.get("id"):
                call["id"] = part["id"]
            function = part.get("function") or {}
            name = function.get("name") or ""
            # Some servers split a name across chunks; others resend it whole in each one.
            if name != call["name"]:
                call["name"] += name
            arguments = _argument_text(function.get("arguments"))
            if len(call["arguments"].encode()) + len(arguments.encode()) > self.max_tool_arguments:
                raise too_large("the argument text of a tool call", self.max_tool_arguments)
            call["arguments"] += arguments
        return out

    def _parts(self, parts: list[dict]) -> str:
        """The text of a content list; its thinking parts go to the reasoning."""
        text = ""
        for number, part in enumerate(parts):
            kind = part.get("type")
            if kind == "text":
                text += part.get("text") or ""
            elif kind == "thinking":
                thinking = part.get("thinking") or ""
                if isinstance(thinking, list):
                    thinking = "".join(item.get("text") or "" for item in thinking)
                self.reasoning += thinking
            else:
                raise protocol_error(
                    f"{UNREADABLE}: content[{number}] in a {self.source} is a part of type "
                    f"{kind!r}, which Gear Fifth does not read"
                )
        return text

    def on_event(self, event: SseEvent) -> list[dict]:
        if event.data.strip() == "[DONE]":
            return self._finish()
        data = parse_event(event.data, "Chat Completions")
        error = data.get("error")
        if error is not None:
            message = text_of(error.get("message") if isinstance(error, dict) else error)
            code = error.get("code") if isinstance(error, dict) else None
            kind = (
                "provider_context_too_long"
                if context_overflow(code if isinstance(code, str) else None, message)
                else "provider_protocol"
            )
            raise GearFifthError(kind, shorten(f"provider error: {message or 'no details'}"), False)
        check_shape(data, CHAT_EVENT, self.source)
        out = self._usage(data.get("usage"))
        choice = self._first_choice(data.get("choices"))
        if choice is None:
            return out
        delta = choice.get("delta") or {}
        if self.stop is not None and self.stop["kind"] != "other" and delta.get("tool_calls"):
            # Finish reading usage and text before rejecting the entire batch.
            self.late_tool_input = True
            delta = {**delta, "tool_calls": []}
        out.extend(self._delta(delta))
        if choice.get("finish_reason") is not None and (
            self.stop is None or self.stop["kind"] not in {"max_tokens", "refusal"}
        ):
            # A trailing stop cannot complete a truncated or filtered reply.
            self.stop = stop(choice["finish_reason"], CHAT_STOPS)
        return out

    def complete(self, data: dict) -> list[dict] | None:
        """Items for a whole reply sent without streaming; None when it is not a reply."""
        events = self.complete_events(data)
        return list(events) if events is not None else None

    def complete_events(self, data: dict) -> Iterator[dict] | None:
        if not isinstance(data.get("choices"), list) or not data["choices"]:
            return None
        check_shape(data, CHAT_REPLY, "Chat Completions reply")
        return self._whole_events(data)

    def _whole_events(self, data: dict) -> Iterator[dict]:
        yield from self._usage(data.get("usage"))
        choice = self._first_choice(data["choices"])
        if choice is not None:
            message = dict(choice.get("message") or {})
            calls = message.get("tool_calls") or []
            message["tool_calls"] = [
                {**call, "index": call.get("index", position)}
                for position, call in enumerate(calls)
            ]
            yield from self._delta(message)
            if choice.get("finish_reason") is not None:
                self.stop = stop(choice["finish_reason"], CHAT_STOPS)
        yield from self._finish()

    def on_end(self) -> list[dict]:
        if self.done:
            return []
        if self.stop is not None:
            return self._finish()
        raise GearFifthError("provider_network", "the reply ended before the model finished", False)


class OpenAiCompatProvider:
    def __init__(
        self,
        provider: str,
        base_url: str,
        api_key: str | None,
        model: str,
        *,
        effort: str | None = None,
        retry: RetryPolicy | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        options: ModelOptions | None = None,
    ):
        self.provider_name, self.base_url, self.model = provider, check_base_url(base_url), model
        self._api_key = api_key
        self.options = options or ModelOptions()
        self.effort = (
            check_effort(effort) if effort is not None and self.options.send_effort else None
        )
        self.retry = retry or RetryPolicy()
        self.transport = transport
        self.runtime_context = None
        # llama-server in router mode, whose model was not loaded when its window was read.
        self._router_unloaded = False
        self._context_probed = False
        self._prepared = False
        self._tool_capability: list[bool | None] = []  # read once, when asked
        self.max_tokens_field = self.options.max_tokens_field or (
            "max_completion_tokens" if provider == "openai" else "max_tokens"
        )

    def info(self) -> dict:
        return {"provider": self.provider_name, "model": self.model, "endpoint": self.base_url}

    def capabilities(self) -> dict:
        caps = {"tool_calls": True, "streaming": True, "parallel_tool_calls": True, "images": False}
        if self.runtime_context is not None:
            caps["context_window"] = self.runtime_context
        # A declared value wins over one read from the server.
        return option_capabilities(caps, self.options)

    def tool_call_hint(self) -> str:
        """The server setting to check when a model writes tool calls as text."""
        return self.options.tool_hint or GENERIC_TOOL_HINT

    def body(self, request: dict) -> dict:
        request = request_tools(request, self.options)
        body = request_body(
            request,
            self.max_tokens_field,
            replay_reasoning=self.options.replay_reasoning,
            task_reasoning=self.options.replay_task_reasoning,
            stream_usage=self.options.stream_usage,
        )
        apply_options(body, request, self.options, self.max_tokens_field)
        if body.get("tools") and self.options.parallel_tool_calls is not None:
            body["parallel_tool_calls"] = self.options.parallel_tool_calls
        if self.effort is not None:
            body["reasoning_effort"] = self.effort
        return body

    def _runtime(self) -> str | None:
        """The local runtime whose own route reports the window, if any."""
        if self.options.preset in PROBES:
            return self.options.preset
        return "ollama" if self.provider_name == "ollama" else None

    def _probes_ollama(self) -> bool:
        return self._runtime() == "ollama"

    def _headers(self) -> dict:
        headers = dict(self.options.headers)
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    async def reports_tools(self, cancel: asyncio.Event | None = None) -> bool | None:
        """Whether the server reports tool calls for this model, read once when asked.

        Ollama, llama.cpp and LM Studio say so (``window.TOOL_PROBES``); None elsewhere.
        """
        if not self._tool_capability:
            self._tool_capability.append(
                await server_tools(
                    self._runtime(),
                    self.base_url,
                    self.model,
                    headers=self._headers(),
                    transport=self.transport,
                    cancel=cancel,
                )
            )
        return self._tool_capability[0]

    def window_status(self) -> dict:
        """The window Gear Fifth plans with, and where it comes from."""
        return {
            "runtime": self._runtime(),
            "label": f"{self.provider_name}/{self.model}",
            "window": self.capabilities().get("context_window"),
            "declared": self.options.context_window,
            "reported": self.runtime_context,
            "read": self._prepared or self._context_probed,
            # Router mode: the window is read again when the first reply starts.
            "router_unloaded": self._router_unloaded and not self._context_probed,
        }

    def window_notice(self) -> str | None:
        return small_window_notice(self.window_status())

    async def prepare(self, cancel: asyncio.Event | None = None) -> None:
        """Read the window the local runtime runs this model with, once; never raises.

        Nothing is read when the window is declared or the server is not a
        local runtime that reports it.
        """
        if self._prepared:
            return
        self._prepared = True
        await self._learn_context(cancel)

    def _explain(self, error: GearFifthError, request: dict, body: dict) -> None:
        """Add the likely server setting to a refusal the model cannot fix."""
        if error.code != "provider_bad_request":
            return
        lowered = error.message.lower()
        if body.get("tools") and TOOL_REFUSAL.search(lowered):
            error.message += (
                f". This server may lack tool calls for this model: {self.tool_call_hint()}"
            )
        elif (
            "reasoning" in lowered
            and not self.options.replay_reasoning
            and any(captured_reasoning(message) for message in request.get("messages", []))
        ):
            error.message += (
                ". This server may need earlier reasoning sent back: "
                "set replay_reasoning = true for this model"
            )

    async def _learn_context(self, cancel: asyncio.Event | None) -> None:
        if self.options.context_window is not None or self.runtime_context is not None:
            return
        self.runtime_context, router = await window_probe(
            self._runtime(),
            self.base_url,
            self.model,
            headers=self._headers(),
            transport=self.transport,
            cancel=cancel,
        )
        self._router_unloaded = router and self.runtime_context is None

    async def stream(
        self, request: dict, cancel: asyncio.Event | None = None
    ) -> AsyncIterator[dict]:
        headers = self._headers()
        body = self.body(request)
        try:
            async with aclosing(
                open_stream(
                    url=self.base_url + "/chat/completions",
                    body=body,
                    headers=headers,
                    mapper_factory=ChatStream,
                    retry=self.retry,
                    cancel=cancel,
                    api_key=self._api_key,
                    transport=self.transport,
                    endpoint=self.base_url,
                    key_variable=self.options.key_variable,
                    key_service=self.options.key_service,
                    secrets=self.options.secrets,
                    secret_variables=self.options.secret_variables,
                )
            ) as stream:
                async for item in stream:
                    # Ollama and LM Studio report the window only once the model is
                    # loaded, which it is when the reply starts.
                    if (
                        item["type"] != "retrying"
                        and self._runtime() is not None
                        and self.runtime_context is None
                        and self.options.context_window is None
                        and not self._context_probed
                    ):
                        self._context_probed = True
                        await self._learn_context(cancel)
                    yield item
        except GearFifthError as error:
            # Only a refused connection to this computer means Ollama is not running;
            # a reply cut off or a slow model load is reported as it is.
            if self._probes_ollama() and error.message.endswith(NOT_RUNNING):
                # The rest starts a sentence of its own, such as "After 3 attempts, ...".
                rest = error.message.removesuffix(NOT_RUNNING)
                error.message = "Ollama does not answer; start it with `ollama serve`. " + (
                    rest[:1].upper() + rest[1:]
                )
            self._explain(error, request, body)
            error.args = (error.message,)
            raise
