"""Observed usage recorded by finished tasks and manual compactions in one workspace."""

from __future__ import annotations

import calendar
from datetime import date
from pathlib import Path

from .protocol import GearFifthError
from .session import load, read_start

DAY_MS = 86_400_000


def _period_bounds(period: str) -> tuple[int, int] | None:
    if period == "all":
        return None
    month = len(period) == 7
    first = period + "-01" if month else period
    try:
        start = date.fromisoformat(first)
        if start.isoformat() != first:
            raise ValueError
    except ValueError:
        raise GearFifthError(
            "invalid_arguments", "Use --usage all, a UTC month YYYY-MM, or a UTC day YYYY-MM-DD"
        ) from None
    days = calendar.monthrange(start.year, start.month)[1] if month else 1
    since = (start - date(1970, 1, 1)).days * DAY_MS
    return since, since + days * DAY_MS


def _add_record(report: dict, usage) -> None:
    usage = usage if isinstance(usage, dict) else {}
    coverage = usage.get("coverage")
    complete = (
        isinstance(coverage, dict)
        and type(coverage.get("attempts")) is int
        and coverage["attempts"] >= 0
        and type(coverage.get("incomplete_attempts")) is int
        and coverage["incomplete_attempts"] == 0
    )
    for field in ("input_tokens", "output_tokens"):
        value = usage.get(field)
        if type(value) is int and value >= 0:
            report[field] = (report[field] or 0) + value
        else:
            complete = False
    if not complete:
        report["partial_records"] += 1


def project_usage(directory: Path, workspace: Path, period: str) -> dict:
    """Attribute each saved aggregate to its UTC completion time and original session."""
    bounds = _period_bounds(period)
    report = {
        "workspace": str(workspace),
        "period_utc": period,
        "tasks": 0,
        "manual_compactions": 0,
        "input_tokens": None,
        "output_tokens": None,
        "partial_records": 0,
        "unreadable_sessions": 0,
        "partial_tails": 0,
    }
    for path in directory.glob("*.jsonl"):
        start = read_start(path)
        if start and start["kind"]["workspace"] != str(workspace):
            continue
        try:
            journal = load(path)
        except GearFifthError:
            if start:
                report["unreadable_sessions"] += 1
            continue
        events = journal["events"]
        if not events or events[0]["kind"].get("workspace") != str(workspace):
            continue
        if events[0]["kind"]["type"] != "session_started" or events[0]["session"] != path.stem:
            report["unreadable_sessions"] += 1
            continue
        if journal["partial_tail"]:
            report["partial_tails"] += 1
        for event in reversed(events):
            kind = event["kind"]
            if kind["type"] == "session_forked":
                # All earlier events in this copy were inherited, including earlier forks.
                break
            if bounds and not bounds[0] <= event["ts_ms"] < bounds[1]:
                continue
            if kind["type"] == "turn_ended":
                report["tasks"] += 1
            elif (
                kind["type"] in {"conversation_compacted", "compaction_failed"}
                and kind.get("by") == "user"
            ):
                report["manual_compactions"] += 1
            else:
                continue
            _add_record(report, kind.get("usage"))
    return report


def usage_text(report: dict) -> str:
    period = report["period_utc"]
    period_label = "all saved time" if period == "all" else f"{period} UTC"
    lines = [
        f"Observed tokens for {report['workspace']} ({period_label})",
        f"Finished tasks: {report['tasks']}   Manual compactions: {report['manual_compactions']}",
    ]
    for field, label in (("input_tokens", "Input"), ("output_tokens", "Output")):
        value = report[field]
        lines.append(f"{label}: {value:,}" if value is not None else f"{label}: unknown")
    if report["partial_records"]:
        lines.append(f"Records with partial or unknown usage: {report['partial_records']}")
    if report["unreadable_sessions"] or report["partial_tails"]:
        lines.append(
            f"Unreadable session logs: {report['unreadable_sessions']}. "
            f"Logs with an incomplete final line: {report['partial_tails']}."
        )
    return "\n".join(lines)
