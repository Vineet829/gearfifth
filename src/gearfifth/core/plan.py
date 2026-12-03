"""Bounded task boards reconstructed from observations on the active timeline."""

from __future__ import annotations

import copy
import json
import re

from gearfifth.protocol import GearFifthError

MAX_STEPS = 30
MAX_PLAN_BYTES = 32 * 1024
NOTICE = (
    "Step status, ownership and text evidence are model-reported. Recorded tool outcomes "
    "are historical observations, not proof of task correctness or current file state."
)


def invalid(message: str) -> GearFifthError:
    return GearFifthError("invalid_arguments", message)


def text(value, maximum: int, label: str) -> str:
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= maximum or "\0" in value:
        raise invalid(f"{label} needs 1–{maximum} characters without NUL")
    return value.strip()


def identifier(value) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]{0,31}", value):
        raise invalid("Plan IDs use 1–32 letters, digits, _ or -, beginning with a letter")
    return value


def update_receipt(event: dict) -> str:
    version = event.get("version")
    return f"Plan updated.\nversion={version}" if version else "Plan updated."


class PlanBoard:
    """One latest board per user task; rewind restores the preceding board.

    Stored plans contain normalized model input. Read views annotate evidence
    from real tool results; neither a claim nor a done flag verifies tests.
    """

    def __init__(self, events=()):
        self.task = None
        self.versions: list[dict] = []
        self.observations: dict[str, dict] = {}
        for event in events:
            self.observe(event)

    @property
    def active_version(self) -> str | None:
        if self.versions and self.versions[-1]["task"] == self.task:
            return self.versions[-1].get("version")
        return None

    def check_version(self, arguments) -> None:
        if isinstance(arguments, dict) and "if_version" in arguments:
            version = arguments["if_version"]
            if not isinstance(version, str) or version != self.active_version:
                raise invalid(
                    "The plan version does not match this task's current board. "
                    "Review the latest plan before submitting a revision."
                )

    def parse(self, arguments: dict) -> list[dict]:
        if (
            not isinstance(arguments, dict)
            or "steps" not in arguments
            or arguments.keys() - {"steps", "if_version"}
        ):
            raise invalid("Expected steps and an optional if_version")
        self.check_version(arguments)
        steps = arguments["steps"]
        if not isinstance(steps, list) or len(steps) > MAX_STEPS:
            raise invalid(f"Expected steps: a list of at most {MAX_STEPS} steps")
        allowed = {"id", "text", "status", "depends_on", "owner", "evidence"}
        previous = self.versions[-1]["steps"] if self.versions else []
        explicit, normalized = set(), []
        for step in steps:
            if not isinstance(step, dict) or set(step) - allowed:
                raise invalid("Unknown plan step fields")
            status = step.get("status")
            if not isinstance(status, str) or status not in {"pending", "in_progress", "done"}:
                raise invalid("Plan status must be pending, in_progress or done")
            value = {"text": text(step.get("text"), 200, "Plan step"), "status": status}
            if "id" in step:
                key = identifier(step["id"])
                if key in explicit:
                    raise invalid("Plan step IDs must be unique")
                explicit.add(key)
                value["id"] = key
            dependencies = step.get("depends_on", [])
            if not isinstance(dependencies, list) or len(dependencies) > MAX_STEPS:
                raise invalid("depends_on must be a bounded list of plan IDs")
            dependencies = [identifier(item) for item in dependencies]
            if len(set(dependencies)) != len(dependencies):
                raise invalid("Dependencies must not repeat")
            value["depends_on"] = dependencies
            if step.get("owner") is not None:
                value["owner"] = text(step["owner"], 64, "Plan owner")
            value["evidence"] = self._evidence(step.get("evidence", []))
            normalized.append(value)
        used = set(explicit)
        old_ids = {step["id"] for step in previous}
        for step in normalized:
            if "id" in step:
                continue
            key = next(
                (
                    old["id"]
                    for old in previous
                    if old["text"] == step["text"] and old["id"] not in used
                ),
                None,
            )
            if key is None:
                number = 1
                while f"step-{number}" in used | old_ids:
                    number += 1
                key = f"step-{number}"
            step["id"] = key
            used.add(key)
        by_id = {step["id"]: step for step in normalized}
        visiting, visited = set(), set()

        def visit(key):
            if key in visiting:
                raise invalid("Plan dependencies must not form a cycle")
            if key in visited:
                return
            visiting.add(key)
            for dependency in by_id[key]["depends_on"]:
                if dependency not in by_id:
                    raise invalid(f"Unknown plan dependency: {dependency}")
                visit(dependency)
            visiting.remove(key)
            visited.add(key)

        for step in normalized:
            visit(step["id"])
            if step["status"] != "pending" and any(
                by_id[key]["status"] != "done" for key in step["depends_on"]
            ):
                raise invalid("A step may start or finish only after its dependencies are done")
        if len(json.dumps(normalized, ensure_ascii=False).encode()) > MAX_PLAN_BYTES:
            raise invalid("The complete plan exceeds 32 KiB")
        return normalized

    def _evidence(self, entries) -> list[dict]:
        if not isinstance(entries, list) or len(entries) > 4:
            raise invalid("Each step accepts at most four evidence entries")
        result = []
        for entry in entries:
            if not isinstance(entry, dict):
                raise invalid("Evidence needs either text or an observed tool call_id")
            if set(entry) == {"text"}:
                result.append({"text": text(entry["text"], 400, "Evidence claim")})
            elif set(entry) == {"call_id"} and isinstance(entry["call_id"], str):
                if entry["call_id"] not in self.observations:
                    raise invalid(
                        "Evidence call_id must name a completed tool on the active timeline"
                    )
                result.append({"call_id": entry["call_id"]})
            else:
                raise invalid("Evidence needs either text or an observed tool call_id")
        return result

    def observe(self, event: dict) -> None:
        kind, seq = event["kind"], event["seq"]
        if kind["type"] == "user_message":
            self.task = seq
        elif kind["type"] == "tool_finished":
            result = kind["result"]
            self.observations[result["call_id"]] = {
                "kind": "observed",
                "event_seq": seq,
                "call_id": result["call_id"],
                "status": result["status"],
                **({"exit_code": result["exit_code"]} if "exit_code" in result else {}),
            }
        elif kind["type"] == "plan_updated":
            try:
                steps = self.parse({"steps": kind["steps"]})
            except GearFifthError as error:
                raise GearFifthError(
                    "session_io", f"Saved plan is invalid: {error.message}"
                ) from error
            value = {"steps": steps, "revision": seq, "task": self.task}
            if "version" in kind:
                value["version"] = kind["version"]
            if self.versions and self.versions[-1]["task"] == self.task:
                self.versions[-1] = value
            else:
                self.versions.append(value)
        elif kind["type"] == "conversation_rewound":
            self.versions = [value for value in self.versions if value["revision"] < kind["task"]]
            self.observations = {
                key: value
                for key, value in self.observations.items()
                if value["event_seq"] < kind["task"]
            }
            self.task = None

    def status(self) -> dict:
        value = (
            copy.deepcopy(self.versions[-1])
            if self.versions
            else {
                "steps": [],
                "revision": None,
                "task": None,
            }
        )
        for step in value["steps"]:
            step.setdefault("owner", None)
            step["evidence"] = [
                {"kind": "model_reported", "text": entry["text"]}
                if "text" in entry
                else copy.deepcopy(self.observations[entry["call_id"]])
                for entry in step["evidence"]
            ]
        return {**value, "notice": NOTICE}
