"""Ollama's own chat route, ``/api/chat``, which sets the window a model runs with.

Ollama's OpenAI-compatible route "does not have a way of setting the context
size", and below 24 GiB of video memory Ollama loads a model with a 4,096-token
window. Over the window it drops the oldest messages without an error. This
route sends the window with every request (``options.num_ctx``), always the
same value, so the model is loaded once with a window Gear Fifth knows.

The shapes follow Ollama's API documentation at docs.ollama.com (``api/chat``,
``capabilities/tool-calling``, ``capabilities/thinking``,
``capabilities/streaming``, ``api/usage``, ``api/errors``,
``api-reference/show-model-details``, ``api/ps`` and ``openapi.yaml``), read on
2026-11-21:

- Messages are ``system``, ``user``, ``assistant`` (``content``, ``thinking``
  and ``tool_calls``, each ``{"type": "function", "function": {"index",
  "name", "arguments"}}`` with the arguments as an object) and ``tool``
  (``tool_name`` and ``content``).
- The reply streams as newline-delimited JSON. Each line holds ``message``
  with partial ``content`` and ``thinking`` and any ``tool_calls``; the line
  with ``done: true`` has ``done_reason`` and the counts ``prompt_eval_count``,
  ``prompt_eval_cached_count`` and ``eval_count``.
- An error is ``{"error": "..."}``: the body of an error status, or the last
  line of a stream that has already started.
- ``think`` is true, false or a level the model lists under ``thinking.values``
  in ``/api/show``; ``keep_alive`` is a duration such as ``"10m"`` or seconds.

The documentation shows no ID for a tool call; an ``id`` is used when a reply
has one, and calls are otherwise numbered as the Chat Completions adapter
numbers calls without one.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import aclosing

import httpx

from gearfifth.protocol import GearFifthError
from gearfifth.providers.common import (
    ANY,
    EFFORT_LEVELS,
    MAX_TOOL_ARGUMENTS_BYTES,
    Either,
    ModelOptions,
    Opt,
    RetryPolicy,
    check_base_url,
    check_effort,
    check_shape,
    context_overflow,
    option_capabilities,
    optional_counts,
    parse_event,
    replayed_arguments,
    request_tools,
    shorten,
    text_of,
    too_large,
    tool_arguments,
)
from gearfifth.providers.http import NOT_RUNNING, open_stream, whole_reply
from gearfifth.providers.openai import TOOL_REFUSAL, captured_reasoning, current_turn
from gearfifth.providers.presets import GENERIC_TOOL_HINT
from gearfifth.providers.sse import SseEvent
from gearfifth.providers.window import (
    SUGGESTED_WINDOW,
    ollama_loaded,
    positive,
    probe_client,
    read_json,
    root_url,
    small_window_notice,
    tools_capability,
)

# The window Gear Fifth asks for when the user declares none: the model's own
# maximum, capped here. It is Ollama's own default for 24-48 GiB of video memory
# and twice the 16,000 a Build-mode task needs; on a 16 GB machine the models
# that fit at all also fit with it, where 64k would push the cache onto the CPU.
DEFAULT_WINDOW = SUGGESTED_WINDOW
# A line holds a whole tool call, and Go's JSON escapes can make it several times
# the size of the arguments themselves.
LINE_LIMIT = 8 * 1024 * 1024


class NdjsonParser:
    """Newline-delimited JSON framing with the ``SseParser`` interface.

    Each nonblank line is one event; a line longer than the limit fails after the
    events before it were returned, as SSE framing does.
    """

    def __init__(self, max_line: int = LINE_LIMIT):
        self.max_line = max_line
        self.line = bytearray()
        self.failed: GearFifthError | None = None

    def push(self, chunk: bytes) -> list[SseEvent]:
        if self.failed is not None:
            raise self.failed
        out: list[SseEvent] = []
        *complete, rest = chunk.split(b"\n")
        try:
            for piece in complete:
                self._add(piece)
                self._emit(out)
            self._add(rest)
        except GearFifthError as error:
            self.failed = error
            if not out:
                raise
        return out

    def finish(self) -> list[SseEvent]:
        if self.failed is not None:
            raise self.failed
        out: list[SseEvent] = []
        self._emit(out)
        return out

    def _add(self, piece: bytes) -> None:
        if len(self.line) + len(piece) > self.max_line:
            raise too_large("a line in the reply stream", self.max_line)
        self.line.extend(piece)

    def _emit(self, out: list[SseEvent]) -> None:
        text = self.line.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
        self.line.clear()
        if text:
            out.append(SseEvent(None, text))


def stream_error(message: object) -> GearFifthError:
    text = text_of(message.get("message") if isinstance(message, dict) else message)
    kind = "provider_context_too_long" if context_overflow(None, text) else "provider_protocol"
    return GearFifthError(kind, shorten(f"provider error: {text or 'no details'}"), False)


# The fields of a reply line that Gear Fifth reads; counts are checked one by one.
OLLAMA_EVENT = {
    "message": Opt(
        {
            "content": Opt(str),
            "thinking": Opt(str),
            "tool_calls": Opt(
                [
                    {
                        "id": Opt(str),
                        "function": Opt({"name": Opt(str), "arguments": Opt(Either(dict, str))}),
                    }
                ]
            ),
        }
    ),
    "done": Opt(bool),
    "done_reason": Opt(str),
    "prompt_eval_count": ANY,
    "eval_count": ANY,
}


def _reply_line(text: str) -> bool:
    """Whether a first line is one of Ollama's reply lines rather than a whole body."""
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return False
    return isinstance(data, dict) and (isinstance(data.get("message"), dict) or "done" in data)


class OllamaStream:
    event_limit = LINE_LIMIT
    # Newline-delimited JSON: each line is one object.
    stream_type = "application/x-ndjson"
    stream_starts = (b"{",)
    source = "streamed Ollama event"

    def __init__(self, max_tool_arguments: int = MAX_TOOL_ARGUMENTS_BYTES):
        self.text = ""
        self.reasoning = ""
        self.calls: list[dict] = []
        self.done = False
        self.max_tool_arguments = max_tool_arguments
        self.lines = 0
        self.content_type = ""

    def parser(self, content_type: str = "") -> NdjsonParser:
        self.content_type = content_type
        return NdjsonParser(LINE_LIMIT)

    def _add_call(self, part: object) -> None:
        if not isinstance(part, dict):
            return
        function = part.get("function") if isinstance(part.get("function"), dict) else {}
        arguments = function.get("arguments")
        # The documented form is an object; text is read as JSON, as other adapters do.
        text = arguments if isinstance(arguments, str) else json.dumps(arguments or {})
        if len(text.encode()) > self.max_tool_arguments:
            raise too_large("the argument text of a tool call", self.max_tool_arguments)
        identifier = part.get("id") if isinstance(part.get("id"), str) and part["id"] else None
        name = function.get("name")
        self.calls.append(
            {
                "id": identifier or f"call_{len(self.calls)}",
                "name": name if isinstance(name, str) else "",
                "arguments": tool_arguments(text),
            }
        )

    def _finish(self, reason: object) -> list[dict]:
        out = [{"type": "tool_call", "call": call} for call in self.calls]
        if reason in (None, "", "stop"):
            stop = {"kind": "tool_use" if self.calls else "end_turn"}
        elif reason == "length":
            stop = {"kind": "max_tokens"}
        else:
            stop = {"kind": "other", "reason": str(reason)[:200]}
        if self.reasoning:
            # Kept as an unsigned thinking block ahead of the reply, so that it can
            # be sent back within the task (``replay_task_reasoning``).
            blocks = [
                {
                    "type": "thinking",
                    "thinking": self.reasoning,
                    "signature": "",
                    "field": "thinking",
                }
            ]
            if self.text:
                blocks.append({"type": "text", "text": self.text})
            blocks.extend({"type": "tool_use", **call} for call in self.calls)
            out.append({"type": "content", "blocks": blocks})
        out.append({"type": "done", "stop": stop})
        self.done = True
        return out

    def on_event(self, event: SseEvent) -> list[dict]:
        self.lines += 1
        if self.lines == 1 and not _reply_line(event.data):
            # Not Ollama's stream: an error body, or something a gateway sent instead,
            # explained as the other adapters explain a reply that is not a stream.
            return whole_reply(event.data.encode(), self.content_type, self)
        data = parse_event(event.data, "streamed Ollama")
        if data.get("error") is not None:
            raise stream_error(data["error"])
        check_shape(data, OLLAMA_EVENT, self.source)
        out = []
        message = data.get("message") if isinstance(data.get("message"), dict) else {}
        thinking, content = message.get("thinking"), message.get("content")
        if isinstance(thinking, str) and thinking:
            self.reasoning += thinking
        if isinstance(content, str) and content:
            self.text += content
            out.append({"type": "text_delta", "text": content})
        for part in message.get("tool_calls") or []:
            self._add_call(part)
        if data.get("done") is True:
            counts = optional_counts(
                input_tokens=data.get("prompt_eval_count"),
                output_tokens=data.get("eval_count"),
                cache_read_tokens=data.get("prompt_eval_cached_count"),
            )
            if counts:
                out.append({"type": "usage", "usage": counts})
            out.extend(self._finish(data.get("done_reason")))
        return out

    def on_end(self) -> list[dict]:
        if self.done:
            return []
        raise GearFifthError("provider_network", "the reply ended before the model finished", False)


def request_body(
    request: dict, *, replay_reasoning: bool = False, task_reasoning: bool = False
) -> dict:
    """The ``/api/chat`` body without the options the adapter adds.

    Reasoning goes back in ``thinking``: all of it with ``replay_reasoning``, and
    with ``task_reasoning`` only that of the turns after the last user text, so
    that within a task each request only adds to the end of the one before.
    """
    messages = []
    if request.get("system"):
        messages.append({"role": "system", "content": request["system"]})
    names: dict[str, str] = {}
    start = current_turn(request.get("messages", []))
    for index, message in enumerate(request.get("messages", [])):
        text, calls = [], []
        for block in message["content"]:
            if block["type"] == "text" and block["text"]:
                text.append(block["text"])
            elif block["type"] == "tool_use":
                names[block["id"]] = block["name"]
                calls.append(
                    {
                        "type": "function",
                        "function": {
                            "index": len(calls),
                            "name": block["name"],
                            "arguments": replayed_arguments(block["arguments"]),
                        },
                    }
                )
            elif block["type"] == "tool_result":
                item = {
                    "role": "tool",
                    "content": ("ERROR: " if block.get("is_error") else "") + block["output"],
                }
                if block["call_id"] in names:
                    item["tool_name"] = names[block["call_id"]]
                messages.append(item)
        joined = "\n".join(text)
        if message["role"] == "user" and joined:
            messages.append({"role": "user", "content": joined})
        elif message["role"] == "assistant":
            kept = replay_reasoning or (task_reasoning and index > start)
            reasoning = captured_reasoning(message) if kept else []
            if joined or calls or reasoning:
                item = {"role": "assistant", "content": joined}
                if reasoning:
                    item["thinking"] = "\n".join(block["thinking"] for block in reasoning)
                if calls:
                    item["tool_calls"] = calls
                messages.append(item)
    body = {"model": request["model"], "messages": messages, "stream": True}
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
    return body


def planned_window(declared: int | None, trained: int | None, loaded: int | None) -> int:
    """The window to ask Ollama for.

    A declared ``context_window`` wins. Otherwise the model's trained window,
    capped at ``DEFAULT_WINDOW``; a model already loaded with a larger window keeps
    it, because the runtime was set up for it and the memory is in use already.
    """
    if declared:
        return declared
    window = min(DEFAULT_WINDOW, trained) if trained else DEFAULT_WINDOW
    if loaded and loaded > window and (trained is None or loaded <= trained):
        window = loaded
    return window


def think_value(effort: str | None, values: list | None) -> bool | str | None:
    """Ollama's ``think`` for a Gear Fifth effort; None leaves the model's default.

    ``values`` is what ``/api/show`` lists under ``thinking.values``: a level the
    model names is sent as it is, the nearest named level otherwise, and true
    for a model that only turns thinking on and off. Without that list the
    levels Ollama's OpenAI-compatible route accepts are passed on, as before.
    """
    if effort is None:
        return None
    if effort == "none":
        return False
    if values is None:
        return effort if effort in ("low", "medium", "high") else True
    if effort in values:
        return effort
    named = [value for value in values if isinstance(value, str) and value in EFFORT_LEVELS]
    if named:
        rank = EFFORT_LEVELS.index
        return min(named, key=lambda value: (abs(rank(value) - rank(effort)), rank(value)))
    return True if True in values else None


class OllamaProvider:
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
        # The base URL keeps the "/v1" of the address sessions recorded before.
        self.provider_name, self.base_url, self.model = provider, check_base_url(base_url), model
        self.root = root_url(self.base_url)
        self._api_key = api_key
        self.options = options or ModelOptions()
        self.effort = (
            check_effort(effort) if effort is not None and self.options.send_effort else None
        )
        self.retry = retry or RetryPolicy()
        self.transport = transport
        self._prepared = False
        self._confirmed = False
        self.num_ctx: int | None = None
        self.trained: int | None = None
        self.think_values: list | None = None
        # Whether /api/show lists "tools" among the model's capabilities.
        self.tool_capability: bool | None = None
        # What Ollama reports for the loaded model after Gear Fifth's own request.
        self.reported: int | None = None
        self.memory: tuple[int, int] | None = None  # (bytes in video memory, total)

    def info(self) -> dict:
        return {"provider": self.provider_name, "model": self.model, "endpoint": self.base_url}

    def capabilities(self) -> dict:
        caps = {"tool_calls": True, "streaming": True, "parallel_tool_calls": True, "images": False}
        window = self.reported or self.num_ctx
        if window:
            caps["context_window"] = window
        # A declared value wins over one read from the server.
        return option_capabilities(caps, self.options)

    def tool_call_hint(self) -> str:
        return self.options.tool_hint or GENERIC_TOOL_HINT

    async def reports_tools(self, cancel: asyncio.Event | None = None) -> bool | None:
        """Whether Ollama lists tool calls among this model's capabilities; None when
        unknown. Read with the model's details before the first request."""
        return self.tool_capability

    def window_status(self) -> dict:
        """The window Gear Fifth plans with, what it asked for and what Ollama reports."""
        return {
            "runtime": "ollama",
            "label": f"{self.provider_name}/{self.model}",
            "window": self.capabilities().get("context_window"),
            "declared": self.options.context_window,
            "requested": self.num_ctx,
            "reported": self.reported,
            "trained": self.trained,
            "read": self._prepared,
            "memory": self.memory,
        }

    def window_notice(self) -> str | None:
        return small_window_notice(self.window_status()) if self._prepared else None

    def _headers(self) -> dict:
        headers = dict(self.options.headers)
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _note_loaded(self, row: dict | None) -> int | None:
        if row is None:
            return None
        size, vram = positive(row.get("size")), row.get("size_vram")
        if size and type(vram) is int and 0 <= vram <= size:
            self.memory = (vram, size)
        return positive(row.get("context_length"))

    async def prepare(self, cancel: asyncio.Event | None = None) -> None:
        """Read the model's trained window and thinking levels, and choose the window.

        Runs once. A read that fails leaves its value unknown; the window then
        falls back to ``DEFAULT_WINDOW``, which Ollama itself caps at the
        trained window.
        """
        if self._prepared:
            return
        self._prepared = True
        headers = self._headers()
        try:
            async with probe_client(self.root, self.transport) as client:
                shown = await read_json(
                    client,
                    "POST",
                    self.root + "/api/show",
                    headers=headers,
                    body={"model": self.model},
                    cancel=cancel,
                )
                running = await read_json(
                    client, "GET", self.root + "/api/ps", headers=headers, cancel=cancel
                )
        except GearFifthError:
            shown = running = None
        if isinstance(shown, dict):
            info = shown.get("model_info") if isinstance(shown.get("model_info"), dict) else {}
            architecture = info.get("general.architecture")
            own = info.get(f"{architecture}.context_length") if architecture else None
            self.trained = positive(own) or next(
                (
                    positive(value)
                    for key, value in info.items()
                    if isinstance(key, str) and key.endswith(".context_length") and positive(value)
                ),
                None,
            )
            thinking = shown.get("thinking")
            if isinstance(thinking, dict) and isinstance(thinking.get("values"), list):
                self.think_values = [
                    value for value in thinking["values"] if isinstance(value, (bool, str))
                ]
            self.tool_capability = tools_capability(shown)
        loaded = self._note_loaded(ollama_loaded(running, self.model))
        self.num_ctx = planned_window(self.options.context_window, self.trained, loaded)
        if loaded == self.num_ctx:
            # Already loaded with this window: no reload, and nothing to confirm.
            self.reported, self._confirmed = loaded, True

    async def _confirm(self, cancel: asyncio.Event | None) -> None:
        """Read the window Ollama loaded the model with for this route's request."""
        self._confirmed = True
        try:
            async with probe_client(self.root, self.transport) as client:
                running = await read_json(
                    client, "GET", self.root + "/api/ps", headers=self._headers(), cancel=cancel
                )
        except GearFifthError:
            return
        reported = self._note_loaded(ollama_loaded(running, self.model))
        if reported:
            self.reported = reported

    def body(self, request: dict) -> dict:
        request = request_tools(request, self.options)
        body = request_body(
            request,
            replay_reasoning=self.options.replay_reasoning,
            task_reasoning=self.options.replay_task_reasoning,
        )
        options = {
            "num_ctx": self.num_ctx or planned_window(self.options.context_window, None, None)
        }
        limit = request.get("max_output_tokens")
        limit = self.options.max_output_tokens if limit is None else limit
        if limit is not None:
            options["num_predict"] = limit
        temperature = request.get("temperature")
        temperature = self.options.temperature if temperature is None else temperature
        if temperature is not None:
            options["temperature"] = temperature
        body["options"] = options
        think = think_value(self.effort, self.think_values)
        if think is not None:
            body["think"] = think
        if self.options.keep_alive is not None:
            body["keep_alive"] = self.options.keep_alive
        return body

    def _explain(self, error: GearFifthError, body: dict) -> None:
        if error.message.endswith(NOT_RUNNING):
            # The rest starts a sentence of its own, such as "After 3 attempts, ...".
            rest = error.message.removesuffix(NOT_RUNNING)
            error.message = "Ollama does not answer; start it with `ollama serve`. " + (
                rest[:1].upper() + rest[1:]
            )
        elif (
            error.code == "provider_bad_request"
            and body.get("tools")
            and TOOL_REFUSAL.search(error.message.lower())
        ):
            error.message += (
                f". This server may lack tool calls for this model: {self.tool_call_hint()}"
            )
        error.args = (error.message,)

    async def stream(
        self, request: dict, cancel: asyncio.Event | None = None
    ) -> AsyncIterator[dict]:
        if not self._prepared:
            await self.prepare(cancel)
        body = self.body(request)
        try:
            async with aclosing(
                open_stream(
                    url=self.root + "/api/chat",
                    body=body,
                    headers=self._headers(),
                    mapper_factory=OllamaStream,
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
                    if item["type"] != "retrying" and not self._confirmed:
                        # The model is loaded once the reply starts.
                        await self._confirm(cancel)
                    yield item
        except GearFifthError as error:
            self._explain(error, body)
            raise
