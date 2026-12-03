"""Bounded, presentation-only inspection of an already prepared action."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from itertools import islice
from pathlib import Path

# Text that reads the same with or without quotes: no quotes, backslashes, controls
# or other whitespace, and single spaces only between words.
_PLAIN = re.compile(r"[^\s\"'\\]+(?: [^\s\"'\\]+)*")


def display_path(path, workspace: Path | None) -> str:
    """Show a path inside the workspace relative to it; every other path stays absolute.

    The workspace itself is ".". Paths are compared as given, never resolved, so a
    path outside the workspace is never shown as if it were inside.
    """
    if workspace is not None:
        try:
            return str(Path(path).relative_to(workspace))
        except (TypeError, ValueError):
            pass
    return str(path)


def shown_path(path, workspace: Path | None) -> str:
    """A display path, quoted and escaped only when quotes are needed to read it exactly."""
    text = display_path(path, workspace)
    return text if _PLAIN.fullmatch(text) else json.dumps(text, ensure_ascii=False)


def action_overview(action: dict, workspace: Path | None = None) -> list[str]:
    """Show key scope fields without substituting for the exact action details.

    Paths inside `workspace` are shown relative to it, and the working directory is
    left out when it is the workspace itself.
    """
    call = action.get("call", {})
    lines = []
    if call.get("name"):
        lines.append(
            f"Tool: {call['name']} · Effects: {', '.join(action.get('effects', [])) or '—'}"
        )
    if action.get("cwd") and (workspace is None or display_path(action["cwd"], workspace) != "."):
        lines.append("Directory: " + shown_path(action["cwd"], workspace))
    scopes = [
        f"{target.get('access', '?')}: {shown_path(target.get('path', ''), workspace)}"
        for target in action.get("targets", [])[:4]
    ]
    if len(action.get("targets", [])) > 4:
        scopes.append("Additional targets are in details")
    if call.get("name") == "team":
        for task in call.get("arguments", {}).get("tasks", [])[:4]:
            files = task.get("files", [])
            scopes.append(
                f"Subagent {task.get('name', '?')}: "
                + json.dumps(files[:4], ensure_ascii=False)
                + (" [additional files in details]" if len(files) > 4 else "")
            )
        if len(call.get("arguments", {}).get("tasks", [])) > 4:
            scopes.append("Additional subagents are in details")
    lines.extend(scopes)
    # Embedded newlines and controls must not masquerade as review labels.
    return [line.replace("\n", "\\n").replace("\r", "\\r").replace("\t", "\\t") for line in lines]


def _json_rows(action: dict, width: int, start: int = 0):
    """Stream bounded ASCII rows from character ``start`` of the JSON text on.

    Each row comes with the offset in the JSON text just after it, so a later page
    can continue there at another width. Joining the rows from offset 0 reconstructs
    equivalent JSON.
    """
    row = ""
    position = 0  # characters of the JSON text before this chunk
    encoder = json.JSONEncoder(ensure_ascii=True, allow_nan=False, indent=2)
    for chunk in encoder.iterencode(action):
        offset = min(len(chunk), max(0, start - position))
        while offset < len(chunk):
            end = min(len(chunk), offset + width - len(row))
            newline = chunk.find("\n", offset, end)
            if newline >= 0:
                yield row + chunk[offset:newline], position + newline + 1
                row = ""
                offset = newline + 1
            else:
                row += chunk[offset:end]
                offset = end
                if len(row) == width:
                    yield row, position + end
                    row = ""
        position += len(chunk)
    if row:
        yield row, position


@dataclass(frozen=True)
class ReviewPage:
    number: int
    rows: tuple[str, ...]
    complete: bool


class ApprovalReview:
    """Keep a page cursor, not all displayed pages; restart traverses the action.

    ``width`` and ``height`` are the terminal's room for one page's rows; resize
    lays out the pages not shown yet for a new size.
    """

    def __init__(self, action: dict, *, width: int = 88, height: int = 14):
        self.action = action
        self.width, self.height = max(20, width), max(1, height)
        self.restart()

    def restart(self) -> None:
        self._rows = _json_rows(self.action, self.width)
        self._pending = None
        self._shown = 0  # characters of the JSON text on the pages shown so far
        self.page = ReviewPage(0, (), False)

    def resize(self, width: int, height: int) -> None:
        """Lay out the next pages for a new size, from where the last page ended."""
        width, self.height = max(20, width), max(1, height)
        if width != self.width:
            self.width = width
            if not self.page.complete:
                self._rows = _json_rows(self.action, width, self._shown)
                self._pending = None

    def advance(self) -> ReviewPage:
        if self.page.complete:
            return self.page
        rows = [self._pending] if self._pending is not None else []
        rows.extend(islice(self._rows, self.height - len(rows)))
        self._pending = next(self._rows, None)
        if rows:
            self._shown = rows[-1][1]
        self.page = ReviewPage(
            self.page.number + 1, tuple(row for row, _ in rows), self._pending is None
        )
        return self.page
