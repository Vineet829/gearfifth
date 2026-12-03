"""Human-authored corrections for the current bounded team run.

Parent journal acceptance reserves every recipient synchronously. A worker then
journals that exact message before consuming it; receipt is not proof of model
understanding. Interrupted workers are never restarted to deliver old messages.
"""

from __future__ import annotations

import re

from gearfifth.protocol import GearFifthError

from .steering import MAX_MESSAGES, MAX_TASK_BYTES, validate_text


class TeamMailbox:
    def __init__(self):
        self.manifest: dict | None = None
        self.children: dict = {}
        self.waiting: dict[str, list] = {}
        self.started: set[str] = set()
        self.size = 0

    def start(self, manifest: dict) -> None:
        if self.manifest is not None:
            raise GearFifthError("busy", "A team mailbox is already active")
        self.manifest = manifest
        self.children, self.waiting, self.started, self.size = {}, {}, set(), 0

    def address(self, kind: dict, worker: str | None = None) -> dict:
        validate_text(kind["text"])
        if worker is not None and (
            not isinstance(worker, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", worker)
        ):
            raise GearFifthError("invalid_arguments", "Invalid team subagent name")
        if self.manifest is None:
            raise GearFifthError("busy", "No active team can receive a correction")
        recipients = [
            row["name"]
            for row in self.manifest["workers"]
            if row["state"] in {"pending", "running"}
            and (
                row["name"] not in self.started
                or self.children.get(row["name"]) is not None
                and self.children[row["name"]]._busy
            )
            and (worker is None or row["name"] == worker)
        ]
        if not recipients:
            if worker is None and kind["type"] == "user_steering":
                return kind
            raise GearFifthError("busy", "The addressed subagents have finished or are unavailable")
        if (
            len(self.manifest.get("messages", [])) >= MAX_MESSAGES
            or self.size + len(kind["text"].encode()) > MAX_TASK_BYTES
        ):
            raise GearFifthError(
                "output_limit", "Team correction allowance reached; stop and start a new task"
            )
        return {**kind, "team": self.manifest["id"], "workers": recipients}

    def observe(self, event: dict) -> None:
        kind = event["kind"]
        if (
            self.manifest is None
            or kind["type"] not in {"user_steering", "team_message"}
            or kind.get("team") != self.manifest["id"]
        ):
            return
        row = {"seq": event["seq"], "delivery": {name: "queued" for name in kind["workers"]}}
        self.manifest.setdefault("messages", []).append(row)
        self.size += len(kind["text"].encode())
        for name in kind["workers"]:
            if name in self.children:
                self._deliver(self.children[name], event)
            else:
                self.waiting.setdefault(name, []).append(event)

    def _deliver(self, child, event: dict) -> None:
        child.steering.deliver(
            event["kind"]["text"], {"team": event["kind"]["team"], "message": event["seq"]}
        )

    def bind(self, name: str, child) -> None:
        self.children[name] = child
        for event in self.waiting.pop(name, []):
            self._deliver(child, event)

    def applied(self, name: str, seq: int) -> None:
        if self.manifest is not None:
            for row in self.manifest.get("messages", []):
                if row["seq"] == seq and name in row["delivery"]:
                    row["delivery"][name] = "applied"

    def finish_worker(self, name: str) -> None:
        self.children.pop(name, None)
        self.waiting.pop(name, None)
        if self.manifest is not None:
            for row in self.manifest.get("messages", []):
                if row["delivery"].get(name) == "queued":
                    row["delivery"][name] = "undelivered"

    def finish(self) -> None:
        if self.manifest is not None:
            for worker in self.manifest["workers"]:
                self.finish_worker(worker["name"])
        self.manifest = None
        self.children, self.waiting, self.started = {}, {}, set()

    @staticmethod
    def receipts(events, identifier: str, stored: list, state: str) -> list:
        """Recover acceptance even if the subsequent manifest update was interrupted."""
        rows = {}
        for event in events:
            kind = event["kind"]
            if kind.get("team") != identifier:
                continue
            if kind["type"] in {"user_steering", "team_message"} and len(rows) < MAX_MESSAGES:
                rows[event["seq"]] = {
                    "seq": event["seq"],
                    "delivery": {name: "queued" for name in kind["workers"]},
                }
            elif kind["type"] == "team_message_applied" and kind["message"] in rows:
                delivery = rows[kind["message"]]["delivery"]
                if kind["worker"] in delivery:
                    delivery[kind["worker"]] = "applied"
        for item in stored:
            if item["seq"] in rows:
                for name, value in item["delivery"].items():
                    if (
                        rows[item["seq"]]["delivery"].get(name) == "queued"
                        and value == "undelivered"
                    ):
                        rows[item["seq"]]["delivery"][name] = value
        if state == "interrupted":
            for row in rows.values():
                row["delivery"] = {
                    name: "unknown" if value == "queued" else value
                    for name, value in row["delivery"].items()
                }
        return list(rows.values())
