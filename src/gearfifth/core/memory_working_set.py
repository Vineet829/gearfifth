"""Prepare a bounded memory view off the event loop, leaving the audit history intact."""

from __future__ import annotations

import hashlib

from .history import cut_bytes
from .memory import SessionMemory
from .memory_context import project_read_results
from .observations import protected_results


def prepare_working_set(
    memory: SessionMemory,
    messages: list[dict],
    events: list[dict],
    query: str,
    task: int,
    cancel=None,
) -> tuple[list[dict], dict | None, dict]:
    """Project old reads, then retrieve evidence absent from the projected view.

    Call only while the session's serialized task owns its history. Source
    eligibility reuses memory's current hash and policy checks. Instruction
    carriers and bases of visible deltas retain their original representation.
    The returned view is ephemeral; no event or filesystem write is performed.
    """
    active = {
        block["call_id"]
        for item in messages
        for block in item["content"]
        if block["type"] == "tool_result"
    }
    protected = protected_results(events, active, cancel)
    eligible = memory.read_sources(active - protected, before_task=task, cancel=cancel)
    projected, stats = project_read_results(messages, eligible, protected_call_ids=protected)
    visible = {
        hashlib.sha256(block.get("text", block.get("output", "")).encode()).hexdigest()
        for item in projected
        for block in item["content"]
        if block["type"] in {"text", "tool_result"}
    }
    excluded = {source.id for source in memory.sources.values() if source.sha256 in visible}
    packet = memory.recall(
        cut_bytes(query, 4096), exclude=excluded, before_task=task, cancel=cancel
    )
    return projected, packet if packet["evidence"] else None, stats
