"""Deterministic provider fixtures; absent token usage remains absent."""

from __future__ import annotations

import asyncio
import copy
import json
from collections import deque
from collections.abc import AsyncIterator, Iterable
from pathlib import Path

from gearfifth.protocol import GearFifthError
from gearfifth.providers.common import cancelled


def text_reply(text: str) -> list[dict]:
    return [{"type": "text_delta", "text": text}, {"type": "done", "stop": {"kind": "end_turn"}}]


def tool_reply(identifier: str, name: str, arguments: dict) -> list[dict]:
    return [
        {"type": "tool_call", "call": {"id": identifier, "name": name, "arguments": arguments}},
        {"type": "done", "stop": {"kind": "tool_use"}},
    ]


class ScriptedProvider:
    def __init__(self, replies: Iterable, *, capabilities: dict | None = None):
        self.replies = deque(
            GearFifthError.from_dict(reply.to_dict())
            if isinstance(reply, GearFifthError)
            else copy.deepcopy(reply)
            for reply in replies
        )
        self._requests: list[dict] = []
        self._caps = capabilities or {
            "tool_calls": True,
            "streaming": True,
            "parallel_tool_calls": True,
            "images": False,
            "context_window": 200_000,
            "max_output_tokens": 8192,
        }

    @classmethod
    def from_file(cls, path: Path) -> ScriptedProvider:
        with Path(path).open("rb") as source:
            raw = source.read(16 * 1024 * 1024 + 1)
        if len(raw) > 16 * 1024 * 1024:
            raise GearFifthError("invalid_arguments", "Script fixture exceeds 16 MiB")
        try:
            fixture = json.loads(raw)
        except (ValueError, RecursionError):
            raise GearFifthError("invalid_arguments", "Script fixture must be JSON") from None
        if isinstance(fixture, dict):
            return cls(fixture["replies"], capabilities=fixture.get("capabilities"))
        return cls(fixture)

    def info(self) -> dict:
        return {"provider": "scripted", "model": "scripted-model"}

    def capabilities(self) -> dict:
        return copy.deepcopy(self._caps)

    def requests(self) -> list[dict]:
        return copy.deepcopy(self._requests)

    def remaining(self) -> int:
        return len(self.replies)

    async def stream(
        self, request: dict, cancel: asyncio.Event | None = None
    ) -> AsyncIterator[dict]:
        self._requests.append(copy.deepcopy(request))
        if cancel is not None and cancel.is_set():
            raise cancelled()
        if not self.replies:
            raise GearFifthError("internal", "the scripted provider has no replies left")
        reply = self.replies.popleft()
        if isinstance(reply, GearFifthError):
            raise reply
        if isinstance(reply, str):
            reply = text_reply(reply)
        tail_error = None
        if isinstance(reply, dict):
            if "fail" in reply:
                raise GearFifthError.from_dict(reply["fail"])
            tail_error = reply.get("error")
            reply = reply.get("events", [])
        for event in reply:
            if cancel is not None and cancel.is_set():
                raise cancelled()
            yield event
            await asyncio.sleep(0)
        if tail_error:
            raise GearFifthError.from_dict(tail_error)
