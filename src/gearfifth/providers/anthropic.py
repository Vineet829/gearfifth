"""Anthropic Messages wire adapter, including exact ordered thinking replay."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator
from contextlib import aclosing

import httpx

from gearfifth.protocol import GearFifthError
from gearfifth.providers.common import (
    ANY,
    MAX_TOOL_ARGUMENTS_BYTES,
    ModelOptions,
    Opt,
    RetryPolicy,
    check_base_url,
    check_effort,
    check_shape,
    context_overflow,
    dumps,
    integer,
    option_capabilities,
    parse_event,
    protocol_error,
    replayed_arguments,
    request_tools,
    shorten,
    stop,
    text_of,
    too_large,
    tool_arguments,
    unreadable,
)
from gearfifth.providers.http import open_stream
from gearfifth.providers.presets import GENERIC_TOOL_HINT
from gearfifth.providers.sse import SseEvent

DEFAULT_BASE_URL = "https://api.anthropic.com"
_MILLION_MODELS = {
    "claude-fable-5-1",
    "claude-mythos-5-1",
    "claude-opus-5-5",
    "claude-sonnet-5",
    "claude-fable-5",
    "claude-mythos-5",
    "claude-opus-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
    "claude-opus-4-6",
    "claude-sonnet-4-6",
}


def context_window(model: str) -> int | None:
    # Preserve the source implementation's verified model table; unknown aliases
    # remain unknown instead of making early compaction depend on a guess.
    base = re.sub(r"[-@][0-9]{8}$", "", model)
    if base in _MILLION_MODELS:
        return 1_000_000
    if base in {"claude-haiku-4-5", "claude-sonnet-4-5", "claude-opus-4-5"}:
        return 200_000
    return None


def request_body(request: dict, default_max_tokens: int = 8192) -> dict:
    cache = {"type": "ephemeral"}
    body = {
        "model": request["model"],
        "max_tokens": request.get("max_output_tokens") or default_max_tokens,
        "stream": True,
    }
    if request.get("system"):
        body["system"] = [
            {"type": "text", "text": request["system"], "cache_control": cache.copy()}
        ]
    messages = []
    for message in request.get("messages", []):
        content = []
        for block in message["content"]:
            kind = block["type"]
            if kind == "text" and block["text"]:
                content.append({"type": "text", "text": block["text"]})
            elif kind == "tool_use":
                content.append(
                    {
                        "type": "tool_use",
                        "id": block["id"],
                        "name": block["name"],
                        "input": replayed_arguments(block["arguments"]),
                    }
                )
            elif kind == "tool_result":
                content.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block["call_id"],
                        "content": block["output"],
                        "is_error": block.get("is_error", False),
                    }
                )
            elif kind == "thinking" and block.get("signature"):
                # Unsigned reasoning from another API cannot be verified here.
                content.append(
                    {
                        "type": "thinking",
                        "thinking": block["thinking"],
                        "signature": block["signature"],
                    }
                )
            elif kind == "redacted_thinking":
                content.append({"type": "redacted_thinking", "data": block["data"]})
        if content:
            messages.append({"role": message["role"], "content": content})
    if messages:
        messages[-1]["content"][-1]["cache_control"] = cache.copy()
    body["messages"] = messages
    if request.get("tools"):
        body["tools"] = [
            {key: tool[key] for key in ("name", "description", "input_schema")}
            for tool in request["tools"]
        ]
        body["tools"][-1]["cache_control"] = cache.copy()
    if request.get("temperature") is not None:
        body["temperature"] = request["temperature"]
    return body


_COUNTS = Opt(
    {
        "input_tokens": ANY,
        "output_tokens": ANY,
        "cache_read_input_tokens": ANY,
        "cache_creation_input_tokens": ANY,
    }
)
_BLOCK = {
    "type": Opt(str),
    "text": Opt(str),
    "thinking": Opt(str),
    "signature": Opt(str),
    "data": Opt(str),
    "id": Opt(str),
    "name": Opt(str),
}
# The fields of each stream event that Gear Fifth reads; usage counts are checked one by one.
ANTHROPIC_EVENTS = {
    "message_start": {"message": Opt({"usage": _COUNTS})},
    "content_block_start": {"index": Opt(int), "content_block": Opt(_BLOCK)},
    "content_block_delta": {
        "index": Opt(int),
        "delta": Opt(
            {
                "type": Opt(str),
                "text": Opt(str),
                "thinking": Opt(str),
                "signature": Opt(str),
                "partial_json": Opt(str),
            }
        ),
    },
    "content_block_stop": {"index": Opt(int)},
    "message_delta": {"delta": Opt({"stop_reason": Opt(str)}), "usage": _COUNTS},
    "message_stop": {},
    "error": {"error": Opt({"type": Opt(str), "message": ANY})},
}
# A whole reply, from a server that answered without streaming.
ANTHROPIC_REPLY = {
    "content": [{**_BLOCK, "input": ANY}],
    "stop_reason": Opt(str),
    "usage": _COUNTS,
}
ANTHROPIC_STOPS = {
    "end_turn": "end_turn",
    "stop_sequence": "end_turn",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "model_context_window_exceeded": "max_tokens",
    "refusal": "refusal",
}


def _restarts(open_block: dict, block: dict) -> bool:
    """Whether a second start of an open block repeats it, with no content of its own."""
    kind = block.get("type")
    if kind != open_block["type"] or block.get("text") or block.get("thinking"):
        return False
    if block.get("signature") or block.get("data") or block.get("input") not in (None, {}):
        return False
    if kind == "tool_use":
        return (block.get("id") or "") == open_block["id"] and (
            block.get("name") or ""
        ) == open_block["name"]
    return kind in {"text", "thinking"}


class AnthropicStream:
    event_limit = 1024 * 1024
    source = "Anthropic event"

    def __init__(self, max_tool_arguments: int = MAX_TOOL_ARGUMENTS_BYTES):
        self.blocks: dict[int, dict] = {}
        self.content: dict[int, dict] = {}
        self.usage: dict = {}
        self.stop = None
        self.done = False
        self.max_tool_arguments = max_tool_arguments

    def _usage(self, usage: dict) -> dict:
        for native, key in (
            ("input_tokens", "input_tokens"),
            ("output_tokens", "output_tokens"),
            ("cache_read_input_tokens", "cache_read_tokens"),
            ("cache_creation_input_tokens", "cache_write_tokens"),
        ):
            value = integer(usage.get(native))
            if value is not None:
                self.usage[key] = value
        result = self.usage.copy()
        if "input_tokens" in result:
            result["input_tokens"] = min(
                2**64 - 1,
                result["input_tokens"]
                + result.get("cache_read_tokens", 0)
                + result.get("cache_write_tokens", 0),
            )
        return {"type": "usage", "usage": result}

    def on_event(self, event: SseEvent) -> list[dict]:
        data = parse_event(event.data, "Anthropic")
        kind = data.get("type")
        if kind is not None and not isinstance(kind, str):
            raise unreadable(self.source, "type", kind, "text")
        check_shape(data, ANTHROPIC_EVENTS.get(kind, {}), f"Anthropic {kind or 'stream'} event")
        index = data.get("index")
        index = 0 if index is None else index
        out = []
        if kind == "message_start":
            usage = (data.get("message") or {}).get("usage")
            if isinstance(usage, dict):
                out.append(self._usage(usage))
        elif kind == "content_block_start":
            block = data.get("content_block") or {}
            block_type = block.get("type")
            if index in self.blocks and _restarts(self.blocks[index], block):
                # llama.cpp's last chunk starts its open blocks again, empty: nothing new.
                return out
            if index in self.blocks or index in self.content:
                # A second start would replace a block whose text was already shown.
                raise protocol_error(f"the server started content block {index} twice")
            if block_type == "text":
                text = block.get("text") or ""
                self.blocks[index] = {"type": "text", "text": text}
                if text:
                    out.append({"type": "text_delta", "text": text})
            elif block_type == "thinking":
                self.blocks[index] = {
                    "type": "thinking",
                    "thinking": block.get("thinking") or "",
                    "signature": block.get("signature") or "",
                }
            elif block_type == "redacted_thinking":
                self.blocks[index] = {"type": "redacted_thinking", "data": block.get("data") or ""}
            elif block_type == "tool_use":
                self.blocks[index] = {
                    "type": "tool_use",
                    "id": block.get("id") or "",
                    "name": block.get("name") or "",
                    "json": "",
                }
            else:
                self.blocks[index] = {"type": "other"}
        elif kind == "content_block_delta":
            delta, block = data.get("delta") or {}, self.blocks.get(index)
            if block is None:
                # Text or tool input for a block that is not open would be lost.
                raise protocol_error(
                    f"the server sent more of content block {index}, which is not open"
                )
            pair = delta.get("type"), block["type"]
            if pair == ("text_delta", "text"):
                text = delta.get("text") or ""
                block["text"] += text
                if text:
                    out.append({"type": "text_delta", "text": text})
            elif pair == ("thinking_delta", "thinking"):
                block["thinking"] += delta.get("thinking") or ""
            elif pair == ("signature_delta", "thinking"):
                block["signature"] += delta.get("signature") or ""
            elif pair == ("input_json_delta", "tool_use"):
                part = delta.get("partial_json") or ""
                if len(block["json"].encode()) + len(part.encode()) > self.max_tool_arguments:
                    raise too_large("the JSON input of a tool call", self.max_tool_arguments)
                block["json"] += part
        elif kind == "content_block_stop":
            block = self.blocks.pop(index, None)
            if block is not None and block["type"] != "other":
                if block["type"] == "tool_use":
                    block["arguments"] = tool_arguments(block.pop("json"))
                    out.append(
                        {
                            "type": "tool_call",
                            "call": {key: value for key, value in block.items() if key != "type"},
                        }
                    )
                self.content[index] = block
        elif kind == "message_delta":
            reason = (data.get("delta") or {}).get("stop_reason")
            if reason is not None:
                self.stop = stop(reason, ANTHROPIC_STOPS)
            if isinstance(data.get("usage"), dict):
                out.append(self._usage(data["usage"]))
        elif kind == "message_stop":
            unfinished = sorted(
                key for key, block in self.blocks.items() if block["type"] != "other"
            )
            if unfinished:
                # The text of an open block was shown; its tool input may be incomplete.
                raise protocol_error(
                    "the reply ended before the server finished content block "
                    + ", ".join(str(key) for key in unfinished)
                )
            blocks = [self.content[key] for key in sorted(self.content)]
            reason = self.stop or {"kind": "end_turn"}
            if reason["kind"] == "tool_use" and not any(
                block["type"] == "tool_use" for block in blocks
            ):
                raise protocol_error(
                    "the server ended the reply with a tool call (stop_reason tool_use) "
                    "but sent no tool call"
                )
            out.append({"type": "content", "blocks": blocks})
            out.append({"type": "done", "stop": reason})
            self.content.clear()
            self.done = True
        elif kind == "error":
            error = data.get("error") or {}
            error_type = error.get("type") or "error"
            message = text_of(error.get("message")) or "no details"
            code = {
                "overloaded_error": "provider_overloaded",
                "api_error": "provider_overloaded",
                "rate_limit_error": "provider_rate_limited",
                "authentication_error": "provider_auth",
                "permission_error": "provider_auth",
                "invalid_request_error": "provider_bad_request",
                "not_found_error": "provider_bad_request",
                "request_too_large": "provider_bad_request",
            }.get(error_type, "provider_protocol")
            if context_overflow(None, message):
                code = "provider_context_too_long"
            raise GearFifthError(code, shorten(f"{error_type}: {message}"), False)
        return out

    def complete(self, data: dict) -> list[dict] | None:
        """Items for a whole reply sent without streaming; None when it is not a reply."""
        if not isinstance(data.get("content"), list) or data.get("type") not in (None, "message"):
            return None
        check_shape(data, ANTHROPIC_REPLY, "Anthropic reply")
        events = [{"type": "message_start", "message": {"usage": data.get("usage")}}]
        for index, block in enumerate(data["content"]):
            kind = block.get("type")
            start = {key: value for key, value in block.items() if key not in ("text", "input")}
            events.append({"type": "content_block_start", "index": index, "content_block": start})
            if kind == "text":
                delta = {"type": "text_delta", "text": block.get("text") or ""}
                events.append({"type": "content_block_delta", "index": index, "delta": delta})
            elif kind == "tool_use":
                arguments = block.get("input")
                part = dumps(arguments) if isinstance(arguments, dict) else text_of(arguments)
                delta = {"type": "input_json_delta", "partial_json": part}
                events.append({"type": "content_block_delta", "index": index, "delta": delta})
            events.append({"type": "content_block_stop", "index": index})
        events.append({"type": "message_delta", "delta": {"stop_reason": data.get("stop_reason")}})
        events.append({"type": "message_stop"})
        out = []
        for item in events:
            out.extend(self.on_event(SseEvent(item["type"], json.dumps(item))))
        return out

    def on_end(self) -> list[dict]:
        if self.done:
            return []
        raise GearFifthError(
            "provider_network", "the reply ended before Anthropic sent message_stop", False
        )


class AnthropicProvider:
    def __init__(
        self,
        api_key: str | None,
        model: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        effort: str | None = None,
        max_output_tokens: int | None = None,
        retry: RetryPolicy | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        options: ModelOptions | None = None,
        provider_name: str = "anthropic",
    ):
        self._api_key = api_key
        self.provider_name = provider_name
        self.options = options or ModelOptions()
        self.model, self.base_url = model, check_base_url(base_url)
        self.max_output_tokens = (
            max_output_tokens
            or self.options.max_output_tokens
            or (32_000 if self._context_window() == 1_000_000 else 8192)
        )
        self.effort = (
            check_effort(effort) if effort is not None and self.options.send_effort else None
        )
        self.retry, self.transport = retry or RetryPolicy(), transport

    def _context_window(self) -> int | None:
        return self.options.context_window or context_window(self.model)

    def tool_call_hint(self) -> str:
        return self.options.tool_hint or GENERIC_TOOL_HINT

    def _headers(self) -> dict:
        headers = dict(self.options.headers)
        headers["anthropic-version"] = "2023-06-01"
        if self._api_key and self.options.auth == "bearer":
            headers["Authorization"] = f"Bearer {self._api_key}"
        elif self._api_key:
            headers["x-api-key"] = self._api_key
        return headers

    def info(self) -> dict:
        info = {"provider": self.provider_name, "model": self.model}
        if self.base_url != DEFAULT_BASE_URL:
            info["endpoint"] = self.base_url
        return info

    def capabilities(self) -> dict:
        caps = {
            "tool_calls": True,
            "streaming": True,
            "parallel_tool_calls": True,
            "images": False,
            "max_output_tokens": self.max_output_tokens,
        }
        if self._context_window() is not None:
            caps["context_window"] = self._context_window()
        return option_capabilities(caps, self.options)

    def body(self, request: dict) -> dict:
        request = request_tools(request, self.options)
        if request.get("temperature") is None and self.options.temperature is not None:
            request = {**request, "temperature": self.options.temperature}
        body = request_body(request, self.max_output_tokens)
        if self.effort is not None:
            body["output_config"] = {"effort": self.effort}
        return body

    async def stream(
        self, request: dict, cancel: asyncio.Event | None = None
    ) -> AsyncIterator[dict]:
        async with aclosing(
            open_stream(
                url=self.base_url + "/v1/messages",
                body=self.body(request),
                headers=self._headers(),
                mapper_factory=AnthropicStream,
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
