"""A completed task's exclusive wall time, using only paired journal boundaries."""

from dataclasses import dataclass

_MODEL_END = {"Response received", "Request failed", "Request stopped"}
_TOOL_END = {"Finished", "Failed", "Stopped", "Result recorded"}
_APPROVAL_END = {"Approved", "Approved for session", "Declined", "Closed", "Outcome unknown"}


def _union(pieces) -> int:
    """The time covered by possibly overlapping (start, end) pieces."""
    total, reach = 0, None
    for start, stop in sorted(pieces):
        if reach is None or start > reach:
            total += stop - start
            reach = stop
        elif stop > reach:
            total += stop - reach
            reach = stop
    return total


def _duration(ms: int) -> str:
    if 0 < ms < 1000:
        return f"{ms}ms"
    sec, fraction = divmod(ms, 1000)
    value = f"{sec // 60}:{sec % 60:02}" if sec >= 60 else str(sec)
    if fraction:
        value += f".{fraction:03}".rstrip("0")
    return value if sec >= 60 else value + "s"


def _interval(row, start, ends, elapsed, invalid, *, same_receipt=False):
    boundary = [p for p in row.phases if p.seq is not None and p.seq not in invalid]
    starts = [p for p in boundary if p.label == start]
    stops = [p for p in boundary if p.label in ends]
    if len(starts) == len(stops) == 1:
        opened, closed = starts[0], stops[0]
        if (
            opened.seq <= closed.seq
            and (not same_receipt or opened.seq == closed.seq)
            and 0 <= opened.at_ms <= closed.at_ms <= elapsed
        ):
            return opened.at_ms, closed.at_ms
    return None


@dataclass(frozen=True)
class TimeSplit:
    model_ms: int
    steps_ms: int
    you_ms: int
    unassigned_ms: int = 0

    def parts(self) -> list[str]:
        amounts = (
            ("model", self.model_ms),
            ("steps", self.steps_ms),
            ("you", self.you_ms),
            ("unassigned", self.unassigned_ms),
        )
        return [f"{label} {_duration(ms)}" for label, ms in amounts if ms] or ["0s elapsed"]

    @classmethod
    def recorded(cls, timeline, elapsed):
        """Count approvals, then tool execution, then provider time during overlaps."""
        if elapsed < 0 or not timeline.task_clock_recorded:
            return None
        approvals, tools, requests = [], [], []
        for key, row in timeline.rows.items():
            if key.startswith("model:request:"):
                # The model and child clocks are embedded in the receipt. Their
                # own timestamps are independent of when its envelope arrived.
                spans = requests
                pair = _interval(row, "Request sent", _MODEL_END, elapsed, (), same_receipt=True)
            elif row.parent_call_id:
                spans = tools
                pair = _interval(row, "Started", _TOOL_END, elapsed, (), same_receipt=True)
            elif key.startswith("call:"):
                spans = tools
                pair = _interval(row, "Started", _TOOL_END, elapsed, timeline.unclocked)
            elif key.startswith("approval:"):
                spans = approvals
                pair = _interval(row, "Requested", _APPROVAL_END, elapsed, timeline.unclocked)
            else:
                continue
            if pair is not None:
                spans.append(pair)
        you = _union(approvals)
        busy = _union([*approvals, *tools])
        covered = _union([*approvals, *tools, *requests])
        return cls(covered - busy, busy - you, you, elapsed - covered)
