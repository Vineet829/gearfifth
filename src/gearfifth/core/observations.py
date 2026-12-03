"""Choose lossless references only from observations visible to this conversation."""

from __future__ import annotations

from collections.abc import Iterable

from gearfifth.protocol import GearFifthError

from .delta import condensed

REUSABLE_TOOLS = frozenset(
    {"read", "list", "grep", "glob", "map", "shell", "output", "jobs", "memory"}
)


def protected_results(events: list[dict], visible: set[str], cancel=None) -> set[str]:
    """Keep instruction carriers and bases needed to interpret visible result deltas."""
    protected, dependencies = set(), {}
    for event in events:
        if cancel is not None and cancel.is_set():
            raise GearFifthError("cancelled", "Session recall stopped")
        kind = event["kind"]
        if kind["type"] == "instructions_loaded":
            protected.add(kind["call_id"])
        elif kind["type"] == "result_shortened":
            if kind.get("refers_to"):
                dependencies[kind["call_id"]] = kind["refers_to"]
            else:
                dependencies.pop(kind["call_id"], None)
    protected.update(base for call_id, base in dependencies.items() if call_id in visible)
    return protected


def shorten_observation(
    call: dict,
    result: dict,
    messages: list[dict],
    events: Iterable[dict],
    *,
    model_text: str | None = None,
) -> dict | None:
    """Return a presentation event; execution and durable full results stay with the caller."""
    if call["name"] not in REUSABLE_TOOLS or result["status"] != "success":
        return None
    full = model_text if model_text is not None else result["output"]
    calls, finished, shortened, instructed, shown = {}, {}, set(), set(), {}
    active_results = {
        block["call_id"]
        for item in messages
        for block in item["content"]
        if block["type"] == "tool_result"
    }
    current_calls = (
        {block["id"] for block in messages[-1]["content"] if block["type"] == "tool_use"}
        if messages
        else set()
    )
    active_results |= current_calls
    for kind in events:
        if kind["type"] == "tool_call_requested":
            calls[kind["call"]["id"]] = kind["call"]
        elif kind["type"] == "tool_finished":
            finished[kind["result"]["call_id"]] = kind["result"]
            shown[kind["result"]["call_id"]] = kind["result"]["output"]
        elif kind["type"] == "result_shortened":
            shown[kind["call_id"]] = kind["text"]
            if kind.get("refers_to"):
                shortened.add(kind["call_id"])
            else:
                shortened.discard(kind["call_id"])
        elif kind["type"] == "instructions_loaded":
            instructed.add(kind["call_id"])
    matching = [
        (call_id, previous)
        for call_id, previous in reversed(list(calls.items()))
        if call_id != call["id"]
        and call_id in active_results
        and call_id not in instructed
        and previous["name"] == call["name"]
        and previous["arguments"] == call["arguments"]
    ]
    latest_seen = next((call_id for call_id, _ in matching if call_id not in current_calls), None)
    has_current_full = any(
        call_id in current_calls
        and call_id not in shortened
        and finished.get(call_id, {}).get("output") == result["output"]
        for call_id, _ in matching
    )
    asked_again = (
        latest_seen in shortened
        and finished.get(latest_seen, {}).get("output") == result["output"]
        and not has_current_full
    )
    compared = 0
    for call_id, previous in matching:
        if asked_again:
            break
        if call_id not in active_results or call_id in shortened | instructed:
            continue
        if previous["name"] != call["name"] or previous["arguments"] != call["arguments"]:
            continue
        outcome = finished.get(call_id)
        if outcome is None or outcome["status"] != "success":
            continue
        compact = condensed(call_id, shown.get(call_id, outcome["output"]), full)
        if compact:
            return {
                "type": "result_shortened",
                "call_id": call["id"],
                "text": compact,
                "refers_to": call_id,
            }
        compared += 1
        if compared >= 3:
            break
    if model_text is not None:
        return {"type": "result_shortened", "call_id": call["id"], "text": model_text}
    return None
