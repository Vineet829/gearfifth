"""Bounded inspection of saved tool evidence, without replay or workspace reads."""

from __future__ import annotations

import re
from dataclasses import dataclass

from .protocol import GearFifthError
from .providers.common import redact_records
from .runner_reports import valid_counts, without_report

PAGE_BYTES = 16 * 1024
PAGE_RECORDS = 20
# The recorded action shown with a record's first page: an edit's diff preview fits.
ACTION_CHARACTERS = 4096
MAX_COUNTER = 2**53 - 1
EVENTS = {"tool_finished", "helper_tool_finished"}
NOTICE = "Saved tool evidence. Inspecting it makes no model request and does not reread files."


@dataclass(frozen=True)
class DetailsSnapshot:
    id: str
    events: tuple[dict, ...]


def capture_details(session) -> DetailsSnapshot:
    """Detach the journal prefix before crossing threads.

    Session owns append-only event dictionaries and never changes existing entries.
    Copy references once, without duplicating potentially large recorded text. The
    worker receives neither a live Session nor events appended after this snapshot.
    """
    return DetailsSnapshot(session.id, tuple(session.events))


def _counter(value, name, minimum=0):
    if type(value) is not int or not minimum <= value <= MAX_COUNTER:
        raise GearFifthError("invalid_arguments", f"Invalid details {name}")
    return value


def _text(value, maximum=512):
    if not isinstance(value, str):
        return ""
    return value if len(value) <= maximum else value[: maximum - 1] + "…"


def _utf8_chunks(text):
    for start in range(0, len(text), PAGE_BYTES):
        yield text[start : start + PAGE_BYTES].encode()


def _utf8_size(text):
    return sum(len(chunk) for chunk in _utf8_chunks(text))


def _page(text, offset):
    total, kept = 0, bytearray()
    for chunk in _utf8_chunks(text):
        start = max(0, offset - total)
        if start < len(chunk) and len(kept) < PAGE_BYTES:
            if chunk[start] & 0xC0 == 0x80:
                raise GearFifthError(
                    "invalid_arguments", "Use a details byte offset returned by next_offset"
                )
            kept.extend(chunk[start : start + PAGE_BYTES - len(kept)])
        total += len(chunk)
    if offset > total:
        raise GearFifthError(
            "invalid_arguments", "Use a details byte offset returned by next_offset"
        )
    return kept.decode(errors="ignore"), total


def _receipt_context(events, selected):
    """Join only the requested receipts, within the original task and call occurrence."""
    wanted = {event["seq"] for event in selected}
    identifiers = {event["kind"]["result"]["call_id"] for event in selected}
    requests, starts, waiting = {}, {}, {}
    recorded, helpers = {}, {}
    for event in events:
        kind, seq = event["kind"], event["seq"]
        name = kind["type"]
        if name in {"user_message", "turn_ended"}:
            requests.clear()
            starts.clear()
            waiting.clear()
        elif name == "tool_call_requested":
            call = kind.get("call")
            identifier = call.get("id") if isinstance(call, dict) else None
            if isinstance(identifier, str):
                if identifier in identifiers:
                    # Two outstanding legacy requests with the same ID have no
                    # unique owner. The start can still identify the tool itself.
                    requests[identifier] = None if identifier in requests else kind
                waiting.pop(identifier, None)
        elif name in {"tool_started", "tool_call_rejected"}:
            identifier = kind.get("call_id")
            if isinstance(identifier, str) and identifier in identifiers:
                if name == "tool_started":
                    starts[identifier] = kind.get("tool")
                else:
                    requests.pop(identifier, None)
                    starts.pop(identifier, None)
        elif name == "tool_finished":
            identifier = kind["result"]["call_id"]
            request = requests.pop(identifier, {})
            tool = starts.pop(identifier, "")
            if seq in wanted:
                recorded[seq] = request or {}, tool
        elif name == "helper_tool_finished" and seq in wanted:
            waiting.setdefault(kind["parent_call_id"], []).append(seq)
        elif name == "helper_finished" and isinstance(kind.get("call_id"), str):
            for receipt in waiting.pop(kind["call_id"], []):
                helpers[receipt] = kind
    return recorded, helpers


def _workflow_origin(value):
    if not isinstance(value, dict):
        return None
    parent, step = value.get("call_id"), value.get("step")
    if not isinstance(parent, str) or not 0 < len(parent) <= 64 or not parent.isprintable():
        return None
    if value.get("kind") not in (None, "tdd"):
        return None
    origin = {"call_id": parent}
    if isinstance(step, str) and 0 < len(step) <= 32 and step.isprintable():
        origin["step"] = step
    if value.get("kind") == "tdd":
        origin["kind"] = "tdd"
    return origin


def _rows(events, selected, *, known_sizes=None):
    if not selected:
        return []
    recorded, helpers = _receipt_context(events, selected)
    rows = []
    for event in selected:
        kind, result = event["kind"], event["kind"]["result"]
        identifier = result["call_id"]
        request, started_tool = recorded.get(event["seq"], ({}, ""))
        call = kind.get("call", request.get("call", {}))
        row = {
            "event_seq": event["seq"],
            "call_id": _text(identifier, 64),
            "tool": _text(call.get("name"), 64) or _text(started_tool, 64) or "tool",
            "status": result["status"],
            "bytes": (
                known_sizes[event["seq"]]
                if known_sizes is not None and event["seq"] in known_sizes
                else _utf8_size(redact_records(result["output"]))
            ),
            "capture_truncated": bool(result.get("truncated")),
        }
        if kind["type"] == "helper_tool_finished":
            parent = kind["parent_call_id"]
            row["parent_call_id"] = _text(parent, 64)
            finished = helpers.get(event["seq"])
            if finished is not None:
                if type(finished["requests"]) is int and 0 <= finished["requests"] <= MAX_COUNTER:
                    row["helper_requests"] = finished["requests"]
                if isinstance(finished.get("profile"), dict):
                    row["profile"] = {
                        key: _text(finished["profile"].get(key, ""), limit)
                        for key, limit in {
                            "name": 128,
                            "scope": 128,
                            "path": 512,
                            "sha256": 64,
                        }.items()
                    }
            if "model_output" in kind:
                row["model_bytes"] = _utf8_size(kind["model_output"])
                if "refers_to" in kind:
                    row["refers_to"] = _text(kind["refers_to"], 64)
        elif "workflow" in request:
            workflow = _workflow_origin(request["workflow"])
            if workflow is None:
                row["origin_unknown"] = True
            else:
                row["workflow"] = workflow
        elif not request:
            row["origin_unknown"] = True
        rows.append(row)
    return rows


def _browser_frames(value) -> list[dict]:
    """Accept only the bounded, ordered block fingerprints the host records."""
    if not isinstance(value, list) or len(value) > 4:
        return []
    frames = []
    previous = 0
    for item in value:
        if not isinstance(item, dict):
            return []
        block, digest = item.get("block"), item.get("sha256")
        if (
            type(block) is not int
            or not previous < block <= MAX_COUNTER
            or not isinstance(digest, str)
            or re.fullmatch(r"[a-f0-9]{64}", digest) is None
        ):
            return []
        frames.append({"block": block, "sha256": digest})
        previous = block
    return frames


def _failure_excerpt(result, output: str, tool: str) -> str:
    """A few lines of recorded output, never an inferred cause or a raw error payload."""
    code = result.get("exit_code")
    error = result.get("error") or {}
    if isinstance(error, dict) and error.get("code") == "cancelled":
        return ""
    if result.get("status") != "failed" and not error and not (type(code) is int and code):
        return ""
    from .presentation import sanitize

    # Redaction has already run on the complete output, before any clipping.
    # Only scan a bounded tail even when the saved record spans many pages.
    tail = output[-4096:]
    lines = sanitize(tail).splitlines()
    if len(output) > len(tail) and len(lines) > 1:
        lines.pop(0)  # the first line may start halfway through a word
    counts = result.get("test_counts")
    if tool == "shell" and not result.get("truncated") and valid_counts(counts, code):
        lines = without_report(lines, counts)
    excerpt = []
    for line in reversed(lines):
        text = line.strip()
        if not text or text == "[output truncated]":
            continue
        if tool == "shell" and (
            text == "stderr:"
            or text == (f"exit {code}" if type(code) is int else "exit unknown")
            or text.startswith(("[saved output id=", "[command log unavailable;"))
            or re.fullmatch(r"={3,} (?:short test summary info|FAILURES|ERRORS) ={3,}", text)
        ):
            continue
        excerpt.append(_text(line.rstrip().expandtabs(4), 120))
        if len(excerpt) == 3:
            break
    return "\n".join(reversed(excerpt))


def inspect_details(session, *, event_seq=None, offset=0, before_seq=None, **unknown):
    """Read immutable recorded output; offsets are UTF-8 bytes, not characters."""
    if unknown:
        raise GearFifthError("invalid_arguments", "Unknown details paging option")
    _counter(offset, "byte offset")
    if event_seq is not None:
        _counter(event_seq, "event number", 1)
    if before_seq is not None:
        _counter(before_seq, "catalogue cursor", 1)
    if event_seq is not None and before_seq is not None or event_seq is None and offset:
        raise GearFifthError("invalid_arguments", "Use an event with offset, or a catalogue cursor")
    selected = []
    more = False
    for event in reversed(session.events):
        if event["kind"]["type"] not in EVENTS:
            continue
        if event_seq is not None:
            if event["seq"] == event_seq:
                selected.append(event)
                break
        elif before_seq is None or event["seq"] < before_seq:
            if len(selected) == PAGE_RECORDS:
                more = True
                break
            selected.append(event)
    base = {"session_id": session.id, "notice": NOTICE}
    if event_seq is None:
        return {
            **base,
            "records": _rows(session.events, selected),
            "next_before": selected[-1]["seq"] if more else None,
        }
    if not selected:
        raise GearFifthError("invalid_arguments", "No recorded tool output at that event")
    # A live session keeps original values in memory. Use the persisted representation
    # before counting bytes so a credential cannot straddle two visible pages.
    result = selected[0]["kind"]["result"]
    output = redact_records(result["output"])
    text, size = _page(output, offset)
    end = offset + len(text.encode())
    page = {
        **base,
        "record": _rows(session.events, selected, known_sizes={event_seq: size})[0],
        "text": text,
        "offset": offset,
        "next_offset": end if end < size else None,
    }
    if offset == 0:
        excerpt = _failure_excerpt(result, output, page["record"]["tool"])
        if excerpt:
            page["failure_excerpt"] = excerpt
        if (
            selected[0]["kind"]["type"] == "tool_finished"
            and page["record"]["tool"] == "browser"
            and page["record"]["status"] == "success"
        ):
            frames = _browser_frames(selected[0]["kind"]["result"].get("browser_png_digests"))
            if frames:
                page["browser_png_digests"] = frames
        action = _action(session.events, selected[0])
        if action:
            page["action"] = action
    note = selected[0]["kind"]["result"].get("sandbox_note")
    if isinstance(note, str) and note.strip():
        # What the sandbox refused the command and what to do, kept apart from its output.
        page["sandbox_note"] = _text(note, ACTION_CHARACTERS)
    return page


def _action(events, finished):
    """The started action's summary for a parent tool record, such as an edit's diff."""
    if finished["kind"]["type"] != "tool_finished":
        return ""
    identifier = finished["kind"]["result"]["call_id"]
    for event in reversed(events):
        if event["seq"] >= finished["seq"]:
            continue
        kind = event["kind"]
        if kind["type"] in {"user_message", "turn_ended"}:
            break
        if kind["type"] == "tool_finished" and kind["result"].get("call_id") == identifier:
            break
        if kind["type"] == "tool_call_rejected" and kind.get("call_id") == identifier:
            break
        if kind["type"] == "tool_call_requested":
            call = kind.get("call")
            if isinstance(call, dict) and call.get("id") == identifier:
                break
        if kind["type"] == "tool_started" and kind.get("call_id") == identifier:
            return _text(redact_records(kind.get("summary")), ACTION_CHARACTERS)
    return ""


def record_label(row):
    if "parent_call_id" in row:
        scope = "subagent " + (row["parent_call_id"] or "(parent unrecorded)")
    elif row.get("workflow"):
        origin = row["workflow"]
        if origin.get("kind") == "tdd":
            scope = f"TDD run after call {origin['call_id']}"
        else:
            scope = f"workflow {origin['call_id']} · step {origin.get('step', '(unrecorded)')}"
    else:
        scope = "origin unrecorded" if row.get("origin_unknown") else "parent"
    if row.get("profile", {}).get("name"):
        scope += f" ({row['profile']['name']})"
    label = f"{row['event_seq']} · {scope} · {row['tool']} {row['call_id']} · {row['status']} · {row['bytes']} bytes"
    return label + (" · capture truncated" if row["capture_truncated"] else "")


def details_text(data):
    """Plain text for /details; callers sanitize for their surface."""
    lines = [data["notice"]]
    if "record" in data:
        row = data["record"]
        lines.append(record_label(row))
        if row.get("refers_to"):
            lines.append(
                f"The subagent saw a reference to {row['refers_to']}; full recorded output follows."
            )
        if row.get("capture_truncated"):
            lines.append(
                "The tool capture was truncated; omitted source content is not in this record."
            )
        for frame in data.get("browser_png_digests", []):
            lines.append(f"Returned PNG · block {frame['block']} · SHA-256 {frame['sha256']}")
        if data.get("action"):
            lines.extend(["Action", data["action"]])
        lines.extend(
            [f"Recorded output · byte offset {data['offset']}", data["text"] or "[Empty output]"]
        )
        if data["next_offset"] is not None:
            lines.append(f"Next page: /details {row['event_seq']} {data['next_offset']}")
        if data.get("sandbox_note"):
            lines.extend(["Sandbox", data["sandbox_note"]])
    else:
        rows = data["records"]
        lines.extend(record_label(row) for row in rows)
        lines.append(
            "Open recorded output: /details N [BYTE_OFFSET]"
            if rows
            else "No tool output recorded yet."
        )
        if data["next_before"] is not None:
            lines.append(f"Older records: /details before {data['next_before']}")
    return "\n".join(lines)
