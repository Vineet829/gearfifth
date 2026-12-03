"""Bounded, attributable user corrections for an already running task."""

from __future__ import annotations

import asyncio

from gearfifth.protocol import GearFifthError

MAX_MESSAGE_BYTES = 8192
MAX_TASK_BYTES = 65536
MAX_MESSAGES = 16


def validate_text(text: str) -> None:
    if (
        not isinstance(text, str)
        or not text.strip()
        or "\0" in text
        or len(text.encode()) > MAX_MESSAGE_BYTES
    ):
        raise GearFifthError("invalid_arguments", "A correction needs 1–8192 UTF-8 bytes of text")


def correction_text(text: str) -> str:
    return "[User correction during this task]\n" + text


class SteeringInbox:
    def __init__(self):
        self.task: int | None = None
        self.pending: list[dict] = []
        self.incoming: list[dict] = []
        self.count = self.size = 0
        self.changed = asyncio.Event()

    @property
    def has_pending(self) -> bool:
        return bool(self.pending or self.incoming)

    def deliver(self, text: str, origin: dict) -> None:
        """Reserve a coordinator-validated message before any async publication."""
        self.incoming.append({"text": text, "origin": origin})
        self.changed.set()

    def materialize(self) -> dict:
        message = self.incoming[0]
        kind = {**self.prepare(message["text"]), "origin": message["origin"]}
        self.incoming.pop(0)
        return kind

    def _update_signal(self) -> None:
        if self.has_pending:
            self.changed.set()
        else:
            self.changed.clear()

    def prepare(self, text: str) -> dict:
        validate_text(text)
        if self.task is None:
            raise GearFifthError("busy", "No active task can receive a correction")
        if self.count >= MAX_MESSAGES or self.size + len(text.encode()) > MAX_TASK_BYTES:
            raise GearFifthError(
                "output_limit", "Correction allowance reached; stop and start a new task"
            )
        return {"type": "user_steering", "task": self.task, "text": text, "by": "user"}

    def observe(self, event: dict) -> None:
        kind = event["kind"]
        if kind["type"] == "user_message":
            self.task = event["seq"]
            self.pending.clear()
            self.count = self.size = 0
            self._update_signal()
        elif kind["type"] == "user_steering" and kind["task"] == self.task:
            self.pending.append(event)
            self.count += 1
            self.size += len(kind["text"].encode())
            self.changed.set()

    def take(self) -> list[dict]:
        messages, self.pending = self.pending, []
        self._update_signal()
        return messages

    def check_action(self) -> None:
        if self.has_pending:
            raise GearFifthError(
                "task_updated",
                "The user corrected this task. Read the correction before choosing another action.",
            )
