"""Display-only counts from a single completed test runner's own report.

Never interpret snippets from the conversation or open a report in the workspace.
These figures have no role in deciding whether to approve a command or a TDD change.
"""

from __future__ import annotations

import json
import re

_COLOR = re.compile(r"\x1b\[[0-9;]*m")
_NUMBER = r"[0-9]{1,9}"
_PYTEST_FIELD = re.compile(rf"({_NUMBER}) (passed|failed|skipped|warnings?|deselected)")
_PYTEST_TIME = re.compile(r"[0-9]+(?:\.[0-9]+)?s(?: \([0-9:]+\))?")
_NODE_FIELDS = ("tests", "suites", "pass", "fail", "cancelled", "skipped", "todo")
_COUNTS = ("passed", "failed", "skipped")


def valid_counts(counts, code) -> bool:
    """Validate both fresh reports and optional metadata from replay or a job store."""
    return (
        type(code) is int
        and code in (0, 1)
        and isinstance(counts, dict)
        and counts.keys() == set(_COUNTS)
        and all(type(n) is int and 0 <= n < 10**9 for n in counts.values())
        and any(counts.values())
        and bool(counts["failed"]) == bool(code)
    )


def _pytest_summary(line: str) -> dict | None:
    summary = line.strip().strip("=").strip()
    fields, sep, elapsed = summary.partition(" in ")
    if not sep or not _PYTEST_TIME.fullmatch(elapsed):
        return None
    values = {}
    for field in fields.split(", "):
        match = _PYTEST_FIELD.fullmatch(field)
        if not match or match[2] in values:
            return None
        values[match[2]] = int(match[1])
    # pytest omits zero outcomes in its complete final summary. Ignore unknown
    # categories, errors and expected failures by declining the entire report.
    return {key: values.get(key, 0) for key in _COUNTS}


def _node_summary(lines: list[str]) -> dict | None:
    # Node's spec and TAP reporters use the same ordered footer with different marks.
    if len(lines) < 8:
        return None
    marker = lines[-1][:2]
    if marker not in ("# ", "ℹ ") or not re.fullmatch(
        r"duration_ms [0-9]+(?:\.[0-9]+)?", lines[-1][2:]
    ):
        return None
    values = {}
    for field, line in zip(_NODE_FIELDS, lines[-8:-1]):
        match = re.fullmatch(rf"{marker}{field} ({_NUMBER})", line)
        if not match:
            return None
        values[field] = int(match[1])
    if values["cancelled"] or values["todo"]:
        return None
    counts = dict(passed=values["pass"], failed=values["fail"], skipped=values["skipped"])
    return counts if sum(counts.values()) == values["tests"] else None


def without_report(lines: list[str], counts: dict) -> list[str]:
    """Keep the failure preview for diagnostics when Steps already shows the totals."""
    for index, line in enumerate(lines):
        if (
            line.startswith(("# tests ", "ℹ tests "))
            and _node_summary(lines[index : index + 8]) == counts
        ):
            return lines[:index] + lines[index + 8 :]
        if _pytest_summary(line) == counts:
            return lines[:index] + lines[index + 1 :]
    return lines


def _jest_json(text: str) -> dict | None:
    """Jest and Vitest JSON reporters provide explicit totals, including pending tests."""
    if not text.startswith("{"):
        return None
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    if (
        not isinstance(data, dict)
        or not isinstance(data.get("testResults"), list)
        or not data["testResults"]
    ):
        return None
    todo = data.get("numTodoTests", 0)
    if type(todo) is not int or todo != 0 or type(data.get("numTotalTests")) is not int:
        return None
    counts = {
        "passed": data.get("numPassedTests"),
        "failed": data.get("numFailedTests"),
        "skipped": data.get("numPendingTests"),
    }
    if (
        not all(type(n) is int for n in counts.values())
        or sum(counts.values()) != data["numTotalTests"]
    ):
        return None
    if data.get("success") is not (counts["failed"] == 0):
        return None
    return counts


def reported_counts(runner: str | None, outcome: dict) -> dict | None:
    """Require one complete report consistent with the command's actual exit."""
    if not runner or any(outcome.get(key) for key in ("truncated", "timed_out", "cancelled")):
        return None
    if outcome.get("capture_complete") is False:
        return None
    stdout = _COLOR.sub("", outcome.get("stdout", "")).strip()
    stderr = _COLOR.sub("", outcome.get("stderr", "")).strip()
    if not stdout:
        return None
    lines = stdout.splitlines()
    # A package script can launch multiple suites, even on different streams.
    # Do not label the whole step with the last suite's totals.
    other_lines = stderr.splitlines() + lines[:-1]
    if any(_pytest_summary(line) for line in other_lines):
        return None
    node_reports = sum(line.startswith(("# tests ", "ℹ tests ")) for line in other_lines)
    if node_reports:
        if node_reports != 1 or runner not in ("node", "package"):
            return None
        if "✖ failing tests:" in lines:
            if outcome.get("exit_code") != 1:
                return None
            lines = lines[: lines.index("✖ failing tests:")]
            while lines and not lines[-1].strip():
                lines.pop()
        counts = _node_summary(lines)
    elif runner == "pytest":
        counts = _pytest_summary(lines[-1])
    elif runner in ("package", "jest"):
        counts = _jest_json(stdout)
    else:
        return None
    return counts if valid_counts(counts, outcome.get("exit_code")) else None
