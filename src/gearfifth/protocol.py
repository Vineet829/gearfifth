"""Provider-independent JSON contracts shared by Gear Fifth components.

Wire values remain ordinary dictionaries so session logs and fixtures are
readable without an adaptation layer. Unknown usage is never zero.
"""

from __future__ import annotations

import copy
from typing import Any

TEAM_STATES = frozenset(
    {
        "preparing",
        "running",
        "ready",
        "partial",
        "cancelled",
        "failed",
        "conflicted",
        "integrating",
        "integrated",
    }
)


# What a client says on resume about an action whose outcome is unknown and about a
# damaged last log line; the terminal prints the same words (cli.py).
UNKNOWN_OUTCOME = "Action outcome unknown; not run again: "
PARTIAL_TAIL = (
    "The last line of the session log was incomplete or damaged; loaded the "
    "session up to it and saved its bytes to "
)

# Shown where a task stopped before it finished: in the history a client shows, and
# by the terminal when it resumes such a session.
STOPPED_TASK = "Stopped before the task finished"


def resume_notices(status: dict) -> list[dict]:
    """What a resume found, in the words and escapes the terminal prints (cli.py).

    One entry per action whose outcome is unknown (with its ``call_id``, which the
    client reports with ``acknowledge`` once the line is in view) and one for a
    damaged last log line. ``text`` is shown as it is.
    """
    from .presentation import sanitize

    notices = []
    for action in status.get("uncertain") or []:
        if not isinstance(action, dict):
            continue
        label = action.get("summary") or action.get("call_id") or "Unknown action"
        notices.append(
            {"text": sanitize(UNKNOWN_OUTCOME + str(label)), "call_id": action.get("call_id")}
        )
    if status.get("partial_tail_saved_to"):
        notices.append({"text": sanitize(PARTIAL_TAIL + str(status["partial_tail_saved_to"]))})
    return notices


class GearFifthError(Exception):
    """A stable error with explicit uncertainty about external side effects."""

    def __init__(
        self,
        code: str,
        message: str,
        retryable: bool | None = None,
        details: Any = None,
        *,
        side_effect: str = "none",
        retry_after_ms: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = (
            code in {"provider_rate_limited", "provider_overloaded", "provider_network"}
            if retryable is None
            else retryable
        )
        self.details = details
        self.side_effect = side_effect
        self.retry_after_ms = retry_after_ms

    def __str__(self) -> str:
        # Callers may extend ``message`` after the error is raised, for example with
        # advice or the number of attempts; ``str(error)`` always shows the current text.
        return self.message

    def to_dict(self) -> dict[str, Any]:
        result = {
            "code": self.code,
            "message": self.message,
            "retryable": self.retryable,
            "side_effect": self.side_effect,
        }
        if self.retry_after_ms is not None:
            result["retry_after_ms"] = self.retry_after_ms
        return result

    @classmethod
    def from_dict(cls, error: dict[str, Any]) -> GearFifthError:
        return cls(
            error["code"],
            error["message"],
            error.get("retryable"),
            side_effect=error.get("side_effect", "none"),
            retry_after_ms=error.get("retry_after_ms"),
        )


def recorded_attempt(native: dict | None, completed: bool) -> dict:
    usage = copy.deepcopy(native or {})
    usage["coverage"] = {
        "attempts": 1,
        "incomplete_attempts": int(
            not completed or usage.get("input_tokens") is None or usage.get("output_tokens") is None
        ),
    }
    return usage


def add_usage(total: dict | None, more: dict | None) -> dict:
    """Sum known observations while retaining missing/legacy coverage."""
    total, more = copy.deepcopy(total or {}), more or {}
    first, second = total.get("coverage"), more.get("coverage")
    coverage = None
    if first is not None and second is not None:
        coverage = {
            key: min(2**32 - 1, first[key] + second[key])
            for key in ("attempts", "incomplete_attempts")
        }
    elif not total:
        coverage = copy.deepcopy(second)
    elif not more:
        coverage = copy.deepcopy(first)
    total.pop("coverage", None)
    if coverage is not None:
        total["coverage"] = coverage
    for key in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens"):
        if more.get(key) is not None:
            total[key] = min(2**64 - 1, (total.get(key) or 0) + more[key])
    return total


def message(role: str, text: str) -> dict:
    return {"role": role, "content": [{"type": "text", "text": text}]}


def tool_result(
    call_id: str,
    output: str,
    *,
    status: str = "success",
    error: GearFifthError | dict | None = None,
    **extra: Any,
) -> dict:
    result = {
        "call_id": call_id,
        "status": status,
        "output": output,
        "truncated": False,
        "changed_paths": [],
        "observed": [],
    }
    if error is not None:
        result["error"] = error.to_dict() if isinstance(error, GearFifthError) else error
    result.update(extra)
    return result
