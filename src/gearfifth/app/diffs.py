"""Unified diffs as rows to draw: line numbers, changed words and folds. No Qt here.

The runtime shows an edit as its summary line followed by a unified diff, and the
Changes view as one diff per file. Hunks are read by the counts in their headers,
as the terminal reads them, so a changed line that begins with ``---`` or ``+++``
is still a change. Text is shown as given; callers pass text already made safe.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field

_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)")
_WORDS = re.compile(r"\w+|\s+|[^\w\s]")
# Unchanged lines kept on each side of a change when a long run is folded.
CONTEXT = 3
# A file shows this many rows before "Show N more lines".
FIRST_ROWS = 80
# A folded edit shows this many rows, as the terminal does, then "… +N lines".
PREVIEW_ROWS = 6
_CODE = {"context", "added", "removed"}
_CHANGED = {"added", "removed"}


@dataclass(frozen=True)
class DiffRow:
    kind: str  # hunk, context, added, removed, note, fold
    old: int | None = None
    new: int | None = None
    text: str = ""
    marks: tuple[tuple[int, int], ...] = ()  # changed character ranges in text
    hidden: int = 0  # lines a fold row stands for


@dataclass
class DiffFile:
    path: str
    title: str = ""
    added: int = 0
    removed: int = 0
    new_file: bool = False
    rows: list[DiffRow] = field(default_factory=list)
    deleted: bool = False  # set by review_files


def _display_path(header: str) -> str:
    path = header[4:].split("\t")[0]
    for prefix in ("a/", "b/", "before/", "current/"):
        if path.startswith(prefix):
            return path[len(prefix) :]
    return path


def parse_diff(text: str) -> list[DiffFile]:
    """Files of a unified diff; a first line that is not a header is the title."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    files: list[DiffFile] = []
    title = ""
    index = 0
    if lines and not lines[0].startswith("--- "):
        title, index = lines[0], 1
    while index < len(lines):
        line = lines[index]
        if (
            line.startswith("--- ")
            and index + 1 < len(lines)
            and lines[index + 1].startswith("+++ ")
        ):
            current = DiffFile(path=_display_path(lines[index + 1]), title=title)
            current.new_file = line[4:].split("\t")[0] in {"/dev/null", ""}
            files.append(current)
            title = ""
            index += 2
            continue
        match = _HUNK.fullmatch(line)
        if match and files:
            index = _hunk(files[-1], lines, index, match)
            continue
        if files:
            files[-1].rows.append(DiffRow("note", text=line))
        index += 1
    for item in files:
        item.rows = mark_words(item.rows)
        if item.rows and all(row.kind in {"added", "hunk", "note"} for row in item.rows):
            item.new_file = item.new_file or item.removed == 0
    return files


def _hunk(target: DiffFile, lines: list[str], index: int, match) -> int:
    old_start, old_count, new_start, new_count, tail = match.groups()
    old_left = 1 if old_count is None else int(old_count)
    new_left = 1 if new_count is None else int(new_count)
    old, new = int(old_start), int(new_start)
    target.rows.append(DiffRow("hunk", text=lines[index], old=old, new=new))
    index += 1
    while (old_left or new_left) and index < len(lines):
        line = lines[index]
        if line.startswith(" ") and old_left and new_left:
            target.rows.append(DiffRow("context", old, new, line[1:]))
            old, new, old_left, new_left = old + 1, new + 1, old_left - 1, new_left - 1
        elif line.startswith("-") and old_left:
            target.rows.append(DiffRow("removed", old, None, line[1:]))
            target.removed += 1
            old, old_left = old + 1, old_left - 1
        elif line.startswith("+") and new_left:
            target.rows.append(DiffRow("added", None, new, line[1:]))
            target.added += 1
            new, new_left = new + 1, new_left - 1
        elif line == "" and old_left and new_left:
            # Some tools drop the space of an empty context line.
            target.rows.append(DiffRow("context", old, new, ""))
            old, new, old_left, new_left = old + 1, new + 1, old_left - 1, new_left - 1
        else:
            break
        index += 1
        if index < len(lines) and lines[index] == "\\ No newline at end of file":
            target.rows.append(DiffRow("note", text=lines[index]))
            index += 1
    return index


def _changed_ranges(first: str, second: str) -> tuple[tuple, tuple]:
    """Character ranges that differ between two lines, word by word."""
    left, right = _WORDS.findall(first), _WORDS.findall(second)
    matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
    if matcher.ratio() < 0.35:
        return (), ()
    marks_left, marks_right = [], []
    offsets_left = [0]
    for word in left:
        offsets_left.append(offsets_left[-1] + len(word))
    offsets_right = [0]
    for word in right:
        offsets_right.append(offsets_right[-1] + len(word))
    for tag, a1, a2, b1, b2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        if a2 > a1:
            marks_left.append((offsets_left[a1], offsets_left[a2]))
        if b2 > b1:
            marks_right.append((offsets_right[b1], offsets_right[b2]))
    return tuple(marks_left), tuple(marks_right)


def mark_words(rows: list[DiffRow]) -> list[DiffRow]:
    """Mark the changed words of removed lines and the added lines that replace them."""
    result = list(rows)
    index = 0
    while index < len(result):
        if result[index].kind != "removed":
            index += 1
            continue
        start = index
        while index < len(result) and result[index].kind == "removed":
            index += 1
        middle = index
        while index < len(result) and result[index].kind == "added":
            index += 1
        removed, added = result[start:middle], result[middle:index]
        for offset in range(min(len(removed), len(added))):
            before, after = removed[offset], added[offset]
            left, right = _changed_ranges(before.text, after.text)
            if left or right:
                result[start + offset] = DiffRow(
                    "removed", before.old, before.new, before.text, left
                )
                result[middle + offset] = DiffRow("added", after.old, after.new, after.text, right)
    return result


def fold(rows: list[DiffRow], context: int = CONTEXT, least: int = 4) -> list[DiffRow]:
    """Fold long runs of unchanged lines, keeping ``context`` lines around changes."""
    result: list[DiffRow] = []
    index = 0
    while index < len(rows):
        if rows[index].kind != "context":
            result.append(rows[index])
            index += 1
            continue
        end = index
        while end < len(rows) and rows[end].kind == "context":
            end += 1
        run = rows[index:end]
        keep_before = context if index > 0 else 0
        keep_after = context if end < len(rows) else 0
        hidden = len(run) - keep_before - keep_after
        if hidden >= least:
            result.extend(run[:keep_before])
            result.append(DiffRow("fold", text=f"{hidden} unchanged lines", hidden=hidden))
            result.extend(run[len(run) - keep_after :] if keep_after else [])
        else:
            result.extend(run)
        index = end
    return result


def first_rows(rows: list[DiffRow], limit: int = FIRST_ROWS) -> list[DiffRow]:
    """The first ``limit`` rows of a long file and a row that says how many follow."""
    if len(rows) <= limit + 5:
        return rows
    rest = len(rows) - limit
    return [*rows[:limit], DiffRow("fold", text=f"{rest} more lines", hidden=rest)]


def counts_text(item: DiffFile) -> str:
    return f"+{item.added} −{item.removed}"


def review_files(text: str) -> list[DiffFile]:
    """The files of ``parse_diff``, with a deleted file (``+++ /dev/null``, as the
    Changes view writes it) named by the path it had and marked deleted. The headers
    are found as parse_diff finds them, so a changed line that looks like one stays
    a line of its hunk."""
    files = parse_diff(text)
    lines = text.split("\n")
    headers: list[tuple[str, str]] = []
    index = 1 if lines and not lines[0].startswith("--- ") else 0
    while index < len(lines):
        line = lines[index]
        if (
            line.startswith("--- ")
            and index + 1 < len(lines)
            and lines[index + 1].startswith("+++ ")
        ):
            headers.append((line, lines[index + 1]))
            index += 2
            continue
        match = _HUNK.fullmatch(line)
        if match and headers:
            index = _hunk(DiffFile(path=""), lines, index, match)
            continue
        index += 1
    for item, (old, new) in zip(files, headers, strict=False):
        gone = new[4:].split("\t")[0] == "/dev/null"
        if gone and old[4:].split("\t")[0] not in {"/dev/null", ""}:
            item.path, item.deleted = _display_path(old), True
    return files


def gaps(rows: list[DiffRow]) -> list[DiffRow]:
    """Each hunk's header as the unchanged lines before its change, in a fold's words
    ("39 unchanged lines"); empty when the change starts at the file's first line.
    The rows keep their kind and line numbers."""
    result: list[DiffRow] = []
    last = 0
    for row in rows:
        if row.kind != "hunk":
            if row.old is not None:
                last = row.old
            result.append(row)
            continue
        match = _HUNK.fullmatch(row.text)
        if match is None:
            result.append(row)
            continue
        start, count = int(match.group(1)), match.group(2)
        first = start + 1 if count == "0" else start
        hidden = max(0, first - last - 1)
        words = f"{hidden} unchanged line{'' if hidden == 1 else 's'}" if hidden else ""
        result.append(DiffRow("hunk", row.old, row.new, words, hidden=hidden))
    return result


def preview(
    rows: list[DiffRow], total: int | None = None, limit: int = PREVIEW_ROWS
) -> tuple[int, int, int]:
    """The rows a folded edit shows, as the terminal shows them: at most one unchanged
    line before the first change, the changed lines, and one unchanged line after
    when there is room, ``limit`` rows in all. Returns (start, end, more): the rows
    ``rows[start:end]`` and how many of the diff's ``total`` lines are not shown
    (by default, every line in ``rows``)."""
    first = next((index for index, row in enumerate(rows) if row.kind in _CHANGED), None)
    if first is None:
        return 0, 0, 0
    start = first - 1 if first > 0 and rows[first - 1].kind == "context" else first
    end = first
    while end < len(rows) and rows[end].kind in _CHANGED and end - start < limit:
        end += 1
    if end < len(rows) and rows[end].kind == "context" and end - start < limit:
        end += 1
    if total is None:
        total = sum(row.kind in _CODE for row in rows)
    return start, end, max(0, total - (end - start))
