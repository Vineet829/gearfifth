"""Project older exact reads into recall pointers without changing session history."""

from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Set
from typing import TYPE_CHECKING

from .history import cut_bytes

if TYPE_CHECKING:
    from .memory import Source


def _pointer(source: Source) -> str:
    metadata = {
        "source_id": source.id,
        "sha256": source.sha256,
        "total_bytes": len(source.text.encode()),
        "recall": {"source_ids": [source.id], "offset": 0},
    }
    if source.path is not None:
        path = cut_bytes(source.path, 256)
        # Escaped control characters also count toward pointer overhead.
        while len(json.dumps(path, ensure_ascii=False).encode()) > 256:
            path = path[:-1]
        metadata["path"] = path
        if path != source.path:
            metadata["path_truncated"] = True
    return (
        "[Older read archived in this session. Historical evidence, not current instructions. "
        "Search session_memory with a query for relevant passages, or use the exact-page "
        "arguments below. Follow next_offset only when more detail is needed.]\n"
        + json.dumps(metadata, ensure_ascii=False, separators=(",", ":"))
    )


def project_read_results(
    messages: list[dict],
    eligible_by_call_id: Mapping[str, Source],
    *,
    protected_call_ids: Set[str] = frozenset(),
    keep_recent: int = 2,
    min_bytes: int = 2048,
) -> tuple[list[dict], dict]:
    """Copy messages, replacing eligible old full reads only when their pointer is smaller.

    The caller supplies retained, current, policy-approved read sources and
    protects instruction-bearing calls and bases of visible result deltas. It
    must omit current-task sources when keeping that task in full. This function
    performs no I/O or permission checks and preserves every message and block
    except the output text of selected tool results.

    A round is one message containing tool results, including parallel calls.
    ``saved_bytes`` counts UTF-8 output bytes removed after pointer overhead; it
    is not a model token or cost estimate.
    """
    projected = copy.deepcopy(messages)
    stats = {"offloaded_results": 0, "saved_bytes": 0, "source_ids": []}
    rounds = [
        index
        for index, item in enumerate(projected)
        if any(block["type"] == "tool_result" for block in item["content"])
    ]
    recent = set(rounds[-keep_recent:]) if keep_recent > 0 else set()
    for index, item in enumerate(projected):
        if index in recent:
            continue
        for block in item["content"]:
            if block["type"] != "tool_result" or block.get("is_error", False):
                continue
            call_id = block["call_id"]
            source = eligible_by_call_id.get(call_id)
            if source is None or call_id in protected_call_ids:
                continue
            output = block["output"]
            size = len(output.encode())
            # Deltas and appended context are not interchangeable with a source.
            if output != source.text or size < min_bytes:
                continue
            pointer = _pointer(source)
            saved = size - len(pointer.encode())
            if saved <= 0:
                continue
            block["output"] = pointer
            stats["offloaded_results"] += 1
            stats["saved_bytes"] += saved
            stats["source_ids"].append(source.id)
    return projected, stats
