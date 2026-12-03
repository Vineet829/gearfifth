"""Incremental SSE parser with byte limits and stable event-before-error ordering."""

from __future__ import annotations

import re
from dataclasses import dataclass

from gearfifth.protocol import GearFifthError
from gearfifth.providers.common import too_large


@dataclass(frozen=True)
class SseEvent:
    event: str | None
    data: str


class SseParser:
    def __init__(self, max_line: int = 1024 * 1024, max_event: int = 1024 * 1024):
        self.max_line, self.max_event = max_line, max_event
        self.line = bytearray()
        self.after_cr = False
        self.at_start = True
        self.event = None
        self.data: list[str] = []
        self.data_size = 0
        self.failed: GearFifthError | None = None

    def _add_line(self, piece: bytes) -> None:
        if len(self.line) + len(piece) > self.max_line:
            raise too_large("a line in the reply stream", self.max_line)
        self.line.extend(piece)

    def _dispatch(self, out: list[SseEvent]) -> None:
        if self.data:
            out.append(SseEvent(self.event, "\n".join(self.data)))
        self.event, self.data, self.data_size = None, [], 0

    def _handle_line(self, out: list[SseEvent]) -> None:
        line = self.line.decode("utf-8", errors="replace")
        self.line.clear()
        if self.at_start:
            line, self.at_start = line.removeprefix("\ufeff"), False
        if not line:
            self._dispatch(out)
            return
        if line.startswith(":"):
            return
        field, separator, value = line.partition(":")
        value = value.removeprefix(" ") if separator else ""
        if field == "event":
            self.event = value
        elif field == "data":
            size = self.data_size + len(value.encode()) + bool(self.data)
            if size > self.max_event:
                raise too_large("an event in the reply stream", self.max_event)
            self.data.append(value)
            self.data_size = size

    def push(self, chunk: bytes) -> list[SseEvent]:
        if self.failed is not None:
            raise self.failed
        out: list[SseEvent] = []
        if self.after_cr and chunk:
            chunk = chunk.removeprefix(b"\n")
            self.after_cr = False
        cursor = 0
        try:
            for match in re.finditer(rb"\r\n|\r|\n", chunk):
                self._add_line(chunk[cursor : match.start()])
                self._handle_line(out)
                cursor = match.end()
                if match.group() == b"\r" and cursor == len(chunk):
                    self.after_cr = True
            self._add_line(chunk[cursor:])
        except GearFifthError as error:
            self.failed = error
            if not out:
                raise
        return out

    def finish(self) -> list[SseEvent]:
        if self.failed is not None:
            raise self.failed
        out: list[SseEvent] = []
        if self.line:
            self._handle_line(out)
        self._dispatch(out)
        return out
