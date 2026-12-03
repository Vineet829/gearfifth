"""Stateless OpenAI Responses API adapter."""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator
from contextlib import aclosing

import httpx

from gearfifth.protocol import GearFifthError
from gearfifth.providers.common import (
    ANY,
    MAX_REPLY_BYTES,
    MAX_TOOL_ARGUMENTS_BYTES,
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
    text_of,
    too_large,
    tool_arguments,
    unreadable,
)
from gearfifth.providers.http import open_stream
from gearfifth.providers.presets import GENERIC_TOOL_HINT
from gearfifth.providers.sse import SseEvent

# The text an assistant turn gets when it holds nothing to send, as core/history.py
# gives a reply without text (NO_REPLY_TEXT).
NO_ANSWER = "(no answer)"


def request_body(request: dict) -> dict:
    items = []
    for message in request.get("messages", []):
        role = message["role"]
        text = []

        def flush() -> None:
            if text:
                items.append({"type": "message", "role": role, "content": text.copy()})
                text.clear()

        for block in message["content"]:
            kind = block["type"]
            if kind == "text":
                if block["text"]:
                    text.append(
                        {
                            "type": "input_text" if role == "user" else "output_text",
                            "text": block["text"],
                        }
                    )
                continue
            flush()
            if kind == "tool_use":
                items.append(
                    {
                        "type": "function_call",
                        "call_id": block["id"],
                        "name": block["name"],
                        "arguments": dumps(replayed_arguments(block["arguments"])),
                    }
                )
            elif kind == "tool_result":
                items.append(
                    {
                        "type": "function_call_output",
                        "call_id": block["call_id"],
                        "output": ("ERROR: " if block.get("is_error") else "") + block["output"],
                    }
                )
            elif kind == "thinking" and role == "assistant" and block["signature"]:
                summary = (
                    [{"type": "summary_text", "text": block["thinking"]}]
                    if block["thinking"]
                    else []
                )
                items.append(
                    {
                        "type": "reasoning",
                        "summary": summary,
                        "encrypted_content": block["signature"],
                    }
                )
        flush()
        if role == "assistant" and items and items[-1]["type"] == "reasoning":
            # A reply that holds only reasoning, such as one cut off at the output
            # limit, still ends in an assistant message: the same turns a Chat
            # Completions server is sent for it, and no reasoning item without an
            # item after it.
            items.append(
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{"type": "output_text", "text": NO_ANSWER}],
                }
            )
    first = dumps(items[0]) if items else ""
    cache_hash = hashlib.sha256(
        f"{request['model']}\n{request.get('system', '')}\n{first}".encode()
    ).hexdigest()[:32]
    body = {
        "model": request["model"],
        "input": items,
        "prompt_cache_key": "gearfifth-" + cache_hash,
        "store": False,
        "include": ["reasoning.encrypted_content"],
        "stream": True,
    }
    if request.get("system"):
        body["instructions"] = request["system"]
    if request.get("tools"):
        body["tools"] = [
            {
                "type": "function",
                "name": tool["name"],
                "description": tool["description"],
                "parameters": tool["input_schema"],
                "strict": False,
            }
            for tool in request["tools"]
        ]
    for key in ("max_output_tokens", "temperature"):
        if request.get(key) is not None:
            body[key] = request[key]
    return body


def usage(value: dict) -> dict:
    return optional_counts(
        input_tokens=value.get("input_tokens"),
        output_tokens=value.get("output_tokens"),
        cache_read_tokens=(value.get("input_tokens_details") or {}).get("cached_tokens"),
    )


def failure(error: dict) -> GearFifthError:
    kind = error.get("code") or error.get("type") or "error"
    kind = kind if isinstance(kind, str) else text_of(kind)
    message = text_of(error.get("message")) or "no details"
    code = {
        "rate_limit_exceeded": "provider_rate_limited",
        "server_error": "provider_overloaded",
        "server_is_overloaded": "provider_overloaded",
        "invalid_prompt": "provider_bad_request",
        "invalid_request_error": "provider_bad_request",
    }.get(kind, "provider_protocol")
    if context_overflow(kind, message):
        code = "provider_context_too_long"
    return GearFifthError(code, shorten(f"{kind}: {message}"), False)


_USAGE = Opt({"input_tokens": ANY, "output_tokens": ANY, "input_tokens_details": Opt({})})
_ITEM = {
    "type": Opt(str),
    "content": Opt([{"type": Opt(str), "text": Opt(str), "refusal": Opt(str)}]),
    "arguments": Opt(Either(str, dict)),
    "call_id": Opt(str),
    "id": Opt(str),
    "name": Opt(str),
    "encrypted_content": Opt(str),
    "summary": Opt([{"text": Opt(str)}]),
}
_ERROR = Opt({"code": ANY, "type": ANY, "message": ANY})
_DELTA = {"delta": Opt(str), "output_index": Opt(int)}
_ITEM_EVENT = {"item": Opt(_ITEM), "output_index": Opt(int)}
_FINISHED = {
    "response": Opt(
        {
            "output": Opt([_ITEM]),
            "usage": _USAGE,
            "incomplete_details": Opt({"reason": Opt(str)}),
        }
    )
}
# The fields of each stream event that Gear Fifth reads; usage counts are checked one by one.
RESPONSES_EVENTS = {
    "response.output_text.delta": _DELTA,
    "response.refusal.delta": _DELTA,
    "response.function_call_arguments.delta": _DELTA,
    "response.output_item.added": _ITEM_EVENT,
    "response.output_item.done": _ITEM_EVENT,
    "response.completed": _FINISHED,
    "response.incomplete": _FINISHED,
    "response.failed": {"response": Opt({"error": _ERROR, "usage": _USAGE})},
    "error": {"error": _ERROR},
}


class ResponsesStream:
    event_limit = MAX_REPLY_BYTES
    source = "Responses API event"

    def __init__(self, max_tool_arguments: int = MAX_TOOL_ARGUMENTS_BYTES):
        self.items: dict[int, dict] = {}
        self.shown = ""
        self.arguments: dict[int, str] = {}
        # Tool calls the server began, and those it finished, by output index.
        self.begun: set[int] = set()
        self.finished: set[int] = set()
        self.failed: GearFifthError | None = None
        self.refused = False
        self.done = False
        self.max_tool_arguments = max_tool_arguments

    def _index(self, data: dict) -> int:
        index = data.get("output_index")
        return max(self.items, default=-1) + 1 if index is None else index

    def _keep(self, index: int, block: dict) -> None:
        if index in self.items:
            if self.items[index] == block:
                return
            index = max(self.items) + 1
        self.items[index] = block

    def _finish_item(self, index: int, item: dict) -> None:
        kind = item.get("type")
        if kind == "message":
            pieces = []
            for part in item.get("content") or []:
                if part.get("type") == "output_text":
                    pieces.append(part.get("text") or "")
                elif part.get("type") == "refusal":
                    self.refused = True
                    pieces.append(part.get("refusal") or "")
            text = "".join(pieces)
            if text:
                self._keep(index, {"type": "text", "text": text})
        elif kind == "function_call":
            streamed = self.arguments.pop(index, "")
            arguments = item.get("arguments")
            arguments = dumps(arguments) if isinstance(arguments, dict) else arguments or streamed
            if len(arguments.encode()) > self.max_tool_arguments:
                raise too_large("the argument text of a tool call", self.max_tool_arguments)
            self.finished.add(index)
            self._keep(
                index,
                {
                    "type": "tool_use",
                    "id": item.get("call_id") or item.get("id") or f"call_{index}",
                    "name": item.get("name") or "",
                    "arguments": tool_arguments(arguments),
                },
            )
        elif kind == "reasoning" and item.get("encrypted_content"):
            summary = "\n\n".join(
                part["text"]
                for part in item.get("summary") or []
                if isinstance(part.get("text"), str)
            )
            self._keep(
                index,
                {"type": "thinking", "thinking": summary, "signature": item["encrypted_content"]},
            )

    def _finish(self, reason: dict | None) -> list[dict]:
        unfinished = sorted(self.begun - self.finished)
        if unfinished:
            raise protocol_error(
                "the reply ended before the server finished the tool call at output "
                + ", ".join(str(index) for index in unfinished)
            )
        blocks = [self.items[index] for index in sorted(self.items)]
        if self.shown and not any(block["type"] == "text" for block in blocks):
            position = next(
                (i for i, block in enumerate(blocks) if block["type"] == "tool_use"), len(blocks)
            )
            blocks.insert(position, {"type": "text", "text": self.shown})
        text = "".join(block["text"] for block in blocks if block["type"] == "text")
        if not text.startswith(self.shown) and text.rstrip() == self.shown.rstrip():
            # Only trailing whitespace differs: the text shown is the reply, unchanged.
            first = next(i for i, block in enumerate(blocks) if block["type"] == "text")
            blocks = [block for block in blocks if block["type"] != "text"]
            blocks.insert(first, {"type": "text", "text": self.shown})
            text = self.shown
        if not text.startswith(self.shown):
            # Saving the server's final text would replace the text the user saw.
            raise protocol_error("the server's finished reply does not match the text it streamed")
        out = []
        if len(text) > len(self.shown):
            out.append({"type": "text_delta", "text": text[len(self.shown) :]})
            self.shown = text
        calls = [
            {
                "type": "tool_call",
                "call": {key: value for key, value in block.items() if key != "type"},
            }
            for block in blocks
            if block["type"] == "tool_use"
        ]
        out.extend(calls)
        reason = reason or {
            "kind": "refusal" if self.refused else ("tool_use" if calls else "end_turn")
        }
        out.extend([{"type": "content", "blocks": blocks}, {"type": "done", "stop": reason}])
        self.items.clear()
        self.done = True
        return out

    def on_event(self, event: SseEvent) -> list[dict]:
        if self.failed is not None:
            raise self.failed
        data = parse_event(event.data, "Responses API")
        kind = data.get("type")
        if kind is not None and not isinstance(kind, str):
            raise unreadable(self.source, "type", kind, "text")
        kind = kind or event.event
        check_shape(data, RESPONSES_EVENTS.get(kind, {}), f"Responses API {kind or 'stream'} event")
        out = []
        if kind in ("response.output_text.delta", "response.refusal.delta"):
            text = data.get("delta")
            if text:
                self.shown += text
                out.append({"type": "text_delta", "text": text})
        elif kind == "response.function_call_arguments.delta":
            part, index = data.get("delta") or "", self._index(data)
            self.begun.add(index)
            current = self.arguments.get(index, "")
            if len(current.encode()) + len(part.encode()) > self.max_tool_arguments:
                raise too_large("the argument text of a tool call", self.max_tool_arguments)
            self.arguments[index] = current + part
        elif kind == "response.output_item.added":
            item = data.get("item")
            if isinstance(item, dict) and item.get("type") == "function_call":
                self.begun.add(self._index(data))
        elif kind == "response.output_item.done":
            if isinstance(data.get("item"), dict):
                self._finish_item(self._index(data), data["item"])
        elif kind in ("response.completed", "response.incomplete"):
            response = data.get("response") or {}
            for index, item in enumerate(response.get("output") or []):
                if index not in self.items:
                    self._finish_item(index, item)
            if isinstance(response.get("usage"), dict):
                out.append({"type": "usage", "usage": usage(response["usage"])})
            reason = None
            if kind == "response.incomplete":
                native = (response.get("incomplete_details") or {}).get("reason") or "incomplete"
                reason = (
                    {"kind": "max_tokens"}
                    if native == "max_output_tokens"
                    else (
                        {"kind": "refusal"}
                        if native == "content_filter"
                        else {"kind": "other", "reason": native}
                    )
                )
            out.extend(self._finish(reason))
        elif kind == "response.failed":
            response = data.get("response") or {}
            error = failure(response.get("error") or {})
            if isinstance(response.get("usage"), dict):
                self.failed = error
                out.append({"type": "usage", "usage": usage(response["usage"])})
            else:
                raise error
        elif kind == "error":
            raise failure(data.get("error") or data)
        return out

    def complete(self, data: dict) -> list[dict] | None:
        """Items for a whole reply sent without streaming; None when it is not a reply."""
        if not isinstance(data.get("output"), list):
            return None
        check_shape(data, {"status": Opt(str)}, "Responses API reply")
        status = data.get("status")
        kind = {"incomplete": "response.incomplete", "failed": "response.failed"}.get(
            status, "response.completed"
        )
        return self.on_event(SseEvent(kind, json.dumps({"type": kind, "response": data})))

    def on_end(self) -> list[dict]:
        if self.failed is not None:
            raise self.failed
        if self.done:
            return []
        raise GearFifthError("provider_network", "the reply ended before the model finished", False)


class ResponsesProvider:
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
        self.retry, self.transport = retry or RetryPolicy(), transport

    def info(self) -> dict:
        return {"provider": self.provider_name, "model": self.model, "endpoint": self.base_url}

    def capabilities(self) -> dict:
        caps = {"tool_calls": True, "streaming": True, "parallel_tool_calls": True, "images": False}
        return option_capabilities(caps, self.options)

    def tool_call_hint(self) -> str:
        return self.options.tool_hint or GENERIC_TOOL_HINT

    def body(self, request: dict) -> dict:
        request = request_tools(request, self.options)
        body = apply_options(request_body(request), request, self.options, "max_output_tokens")
        if body.get("tools") and self.options.parallel_tool_calls is not None:
            body["parallel_tool_calls"] = self.options.parallel_tool_calls
        if self.effort is not None:
            body["reasoning"] = {"effort": self.effort}
        return body

    async def stream(
        self, request: dict, cancel: asyncio.Event | None = None
    ) -> AsyncIterator[dict]:
        headers = dict(self.options.headers)
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        async with aclosing(
            open_stream(
                url=self.base_url + "/responses",
                body=self.body(request),
                headers=headers,
                mapper_factory=ResponsesStream,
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
                yield item
