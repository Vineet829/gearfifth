"""Bounded conversation viewport for the terminal's persistent bottom composer."""

from __future__ import annotations

import asyncio
import contextlib
import os
import re
from collections import deque
from itertools import groupby
from pathlib import Path

from prompt_toolkit.data_structures import Point
from prompt_toolkit.filters import Condition, has_completions, has_focus, has_selection
from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.formatted_text.utils import split_lines
from prompt_toolkit.input.ansi_escape_sequences import ANSI_SEQUENCES
from prompt_toolkit.input.vt100_parser import Vt100Parser
from prompt_toolkit.key_binding import KeyBindings, merge_key_bindings
from prompt_toolkit.key_binding.bindings.mouse import typical_mouse_events
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import (
    ConditionalContainer,
    DynamicContainer,
    Float,
    FloatContainer,
    HSplit,
    ScrollOffsets,
    VSplit,
    Window,
)
from prompt_toolkit.layout.controls import (
    BufferControl,
    FormattedTextControl,
    UIContent,
    UIControl,
)
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import CompletionsMenu
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.utils import get_cwidth

from .terminal_picker import PickerControl
from .terminal_select import MouseSelection, cell_index, highlight, word_span
from .terminal_style import set_conversation_columns, styled, wrap_fragments

# Input that is not the person touching the keyboard: the mouse, the terminal's reports.
_NOT_KEYS = frozenset({Keys.Vt100MouseEvent, Keys.CPRResponse, Keys.ScrollUp, Keys.ScrollDown})
MAX_LINES = 2000
MAX_CHARACTERS = 256 * 1024
# Tab stops for display: every 4 cells, counted from the 2-cell margin that Gear
# Fifth's text starts at, so a tab after a diff's +/- marker still indents by 3.
TAB_STOP, TAB_MARGIN = 4, 2
# Where a reply's text starts, after the margin and its bullet ("● "), which starts
# each reply block and each step.
REPLY_MARGIN, BULLET = TAB_MARGIN + 2, "●"
# From this many rows the conversation keeps an empty row above the activity line.
SPACED_ROWS = 12


def prose_columns(width: int) -> int:
    """The columns a prose line may use at ``width``, with both margins: the whole
    width of the window, as code, tables and command output do."""
    return width


def _banded(row, style: str, width: int):
    """``row`` with ``style`` behind it from the margin to ``width`` cells."""
    banded, used = [], 0
    for fragment in row:
        text = fragment[1]
        if used < TAB_MARGIN:
            head = text[: TAB_MARGIN - used]
            banded.append((fragment[0], head))
            used += len(head)
            text = text[len(head) :]
        if text:
            banded.append((f"{fragment[0]} {style}".strip(), text))
            used += get_cwidth(text)
    if used < width:
        banded.append((style, " " * (width - used)))
    return banded


def expand_tabs(fragments, column=0):
    """Show tabs as spaces up to the next tab stop; the line so far is `column` cells.

    The screen would draw a tab as ^I, and wrapping could not measure it; the
    session keeps the original text.
    """
    expanded = []
    for fragment in fragments:
        style, value = fragment[0], fragment[1]
        pieces = value.split("\t")
        text = pieces[0]
        column += get_cwidth(pieces[0])
        for piece in pieces[1:]:
            spaces = TAB_STOP - (column - TAB_MARGIN) % TAB_STOP
            text += " " * spaces + piece
            column += spaces + get_cwidth(piece)
        expanded.append((style, text))
    return expanded


# Mouse reports start with ESC [ and come in three forms: SGR "<b;x;y" then M or m,
# urxvt "b;x;y" then M, and X10 "M" then three characters. No key starts like a
# report, and no key has a parameter that is not a number.
_SGR_REPORT = re.compile(r"<\d{1,5};\d{1,5};\d{1,5}[Mm]")
_URXVT_REPORT = re.compile(r"\d{1,5};\d{1,5};\d{1,5}[Mm]")
_PARAMETERS = re.compile(r"[0-9;]*")
# What a damaged report holds before its final M or m, such as NaN for a coordinate.
_DAMAGED = re.compile(r"[0-9;:.+\-A-LN-Za-ln-z]{0,32}")
_REPORT_LENGTH = 32
# The rest of a report that was cut short, when it arrives after the flush.
_REST = re.compile(_DAMAGED.pattern + "[Mm]")
_PASTE_START, _PASTE_END = "\x1b[200~", "\x1b[201~"
_INCOMPLETE = object()
# A whole control sequence (ESC [ parameters final), and a control string the terminal
# ends with BEL or ESC \ (ESC ] for colours and titles, ESC P, ESC _ and ESC ^).
_CSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_STRING = re.compile(r"\x1b[\]P_^][^\x07\x1b]{0,4096}(?:\x07|\x1b\\)")
# A cursor position report, which prompt_toolkit reads itself.
_CPR = re.compile(r"\x1b\[\d+;\d+R")


def _unknown_sequence(text, start):
    """The end of an escape sequence at ``text[start]`` that no key sends, such as an
    unknown function key, a focus report or a terminal's answer to a query, or None.
    prompt_toolkit's parser would read one as Escape followed by typed characters."""
    for pattern in (_CSI, _STRING):
        match = pattern.match(text, start)
        if match and match.group() not in ANSI_SEQUENCES and not _CPR.fullmatch(match.group()):
            return match.end()
    return None


def _mouse_report(text, start):
    """Read the input at ``text[start]``, an ESC: ``(end, well_formed)`` for a mouse
    report that ends at ``end``, None for anything else, or _INCOMPLETE when more
    input is needed to tell."""
    head = start + 2
    if text[start + 1 : head] != "[":
        return _INCOMPLETE if head > len(text) else None
    if head == len(text):
        return _INCOMPLETE
    if text[head] == "<":
        end = _DAMAGED.match(text, head + 1).end()
    elif text[head] == "M":
        if len(text) < head + 4:
            return _INCOMPLETE
        button, *place = text[head + 1 : head + 4]
        return head + 4, ord(button) in typical_mouse_events and min(place) >= " "
    elif "0" <= text[head] <= "9":
        end = _PARAMETERS.match(text, head).end()
        if end < len(text) and text[end] not in "Mm":
            if text[end - 1] != ";":
                return None  # A key, such as ESC [ 1 ; 5 A.
            end = _DAMAGED.match(text, end).end()
    else:
        return None
    if end - start > _REPORT_LENGTH:
        return end, False
    if end == len(text):
        return _INCOMPLETE
    if text[end] not in "Mm":
        return end, False  # Cut short by input that is no part of a report.
    pattern = _SGR_REPORT if text[head] == "<" else _URXVT_REPORT
    return end + 1, bool(pattern.fullmatch(text, head, end + 1))


class MouseReports:
    """Pass input to prompt_toolkit's key parser without damaged mouse reports, and
    without escape sequences that no key sends (``_unknown_sequence``).

    The parser reads a report it cannot parse, such as ESC [ < 0 ; NaN ; NaN M, as
    Escape followed by typed characters, so a damaged report would stop a task or
    put text in the draft. Such reports, and reports cut short, are dropped here;
    well-formed ones, keys and pasted text pass unchanged. Input that may be the
    start of a report waits for the next read, or for the parser's flush, as an
    Escape already does. When the flush drops a report cut short, the next read is
    checked for the rest of it, such as "aN;NaNM".
    """

    def __init__(self, parser):
        self.parser = parser
        self.pending = ""
        self.pasting = False
        self.paste_tail = ""
        self.cut = False

    def feed(self, data):
        rest = _REST.match(data) if self.cut else None
        if rest and ";" in rest.group():
            data = data[rest.end() :]
        self.cut = False
        self.parser.feed(self._filter(self.pending + data, flush=False))

    def flush(self):
        self.parser.feed(self._filter(self.pending, flush=True))
        self.parser.flush()

    def feed_and_flush(self, data):
        self.feed(data)
        self.flush()

    def reset(self, request=False):
        self.pending, self.pasting, self.paste_tail, self.cut = "", False, "", False
        self.parser.reset(request)

    def _filter(self, text, *, flush):
        passed, index, self.pending = [], 0, ""
        while index < len(text):
            if self.pasting:
                # Pasted text is never filtered; only its end mark is looked for.
                window = self.paste_tail + text[index:]
                found = window.find(_PASTE_END)
                if found < 0:
                    passed.append(text[index:])
                    self.paste_tail = window[-len(_PASTE_END) :]
                    break
                end = index + found - len(self.paste_tail) + len(_PASTE_END)
                passed.append(text[index:end])
                index, self.pasting, self.paste_tail = end, False, ""
                continue
            start = text.find("\x1b", index)
            if start < 0:
                passed.append(text[index:])
                break
            passed.append(text[index:start])
            if text.startswith(_PASTE_START, start):
                passed.append(_PASTE_START)
                index, self.pasting = start + len(_PASTE_START), True
                continue
            report = _mouse_report(text, start)
            if report is _INCOMPLETE:
                if not flush:
                    self.pending = text[start:]
                elif text[start:] in ("\x1b", "\x1b["):
                    passed.append(text[start:])  # Escape, or Alt-[.
                else:
                    self.cut = True  # The start of a report that never ended is dropped.
                break
            if report is None:
                unknown = _unknown_sequence(text, start)
                if unknown is not None:
                    index = unknown  # Dropped: it would stop a task and type its rest.
                    continue
                passed.append("\x1b")
                index = start + 1
                continue
            end, well_formed = report
            if well_formed:
                passed.append(text[start:end])
            index = end
        return "".join(passed)


# The style the conversation stores for rules and a code block's frame.
_RULE = to_formatted_text(ANSI(styled("│", "rule", True)))[0][0]
_BOX = range(0x2500, 0x2580)


def _style_at(line, index):
    for fragment in line:
        if index < len(fragment[1]):
            return fragment[0]
        index -= len(fragment[1])
    return ""


# A dim "copy" at the right end of a code block's top edge and of a finished task's
# last line; a click on it copies the block's code or the answer. Narrower
# conversations leave it out, so it never crowds the text.
COPY_LABEL = "copy"
COPY_LABEL_COLUMNS = 60


class CopyLine(list):
    """A stored line that offers ``text`` to copy, such as a finished task's last line."""

    def __init__(self, fragments, text):
        super().__init__(fragments)
        self.text = text

    def copy_text(self):
        return self.text


def _offer(line):
    """What a click on the line's "copy" copies, or None for a line without one."""
    offer = getattr(line, "copy_text", None) or getattr(
        getattr(line, "layout", None), "copy_text", None
    )
    return offer() if offer is not None else None


def _labelled(row, width):
    """The row with the dim label ending at the right margin, or None when text is in
    its way. A rule, such as a code block's top edge, makes room for it."""
    end = width - TAB_MARGIN
    start = end - len(COPY_LABEL) - 1  # The space before the label is part of it.
    text = "".join(fragment[1] for fragment in row)
    if get_cwidth(text) <= start:
        padding = " " * (start - get_cwidth(text) + 1)
        return [*row, ("", padding), ("class:hint", COPY_LABEL)]
    if get_cwidth(text) != len(text) or set(text[start:]) - set("─ "):
        return None
    kept, used = [], 0
    for fragment in row:
        part = fragment[1][: max(0, start - used)]
        if part:
            kept.append((fragment[0], part))
        used += len(fragment[1])
    return [*kept, ("", " "), ("class:hint", COPY_LABEL)]


class FittedLine(list):
    """A stored line laid out again for each width, such as a rule or a label at the
    right edge. ``layout(columns)`` returns its text, which may hold several rows."""

    def __init__(self, layout, fragments):
        super().__init__(fragments)
        self.layout = layout


class Conversation(UIControl):
    """Only display text is retained here; session events remain authoritative.

    Lines are stored as written and word-wrapped when drawn, so a resize reflows them.
    The reading position is kept as a stored line and character offset, which stays
    on the same text when lines are rewrapped or old lines are dropped.
    """

    def __init__(self, invalidate, *, allow_step_click=lambda: True):
        self.invalidate = invalidate
        self.allow_step_click = allow_step_click
        self.lines = deque([[]])
        # Wrapped rows of each stored line for the last width, or None when stale.
        self.wrapped = deque([None])
        # How each stored line is laid out (terminal_style.Shape), or None for prose.
        self.shapes = deque([None])
        # Default expansion for new steps. Each existing diff can also open on its own.
        self.steps_open = False
        self.has_steps = False
        self.saved_line = None
        self.characters = 0
        self.trimmed = False
        self.follow = True
        self.anchor = (0, 0)
        self.anchor_column = 0
        # The stored line and character offset where each drawn row starts.
        self.rows = []
        # The cells of indentation each drawn row has before its text, as a wrapped
        # line's later rows have.
        self.pads = []
        # What the mouse selected: (start, end) as (stored line, offset), end excluded.
        self.selected = None
        # The drawn rows that end with "copy": row to (first cell, end cell, stored line).
        self.labels = {}
        self.window = Window(
            self, wrap_lines=True, scroll_offsets=ScrollOffsets(), always_hide_cursor=True
        )

    @staticmethod
    def _fragments(text):
        return [
            (style, "".join(part[1] for part in group))
            for style, group in groupby(to_formatted_text(ANSI(text)), key=lambda part: part[0])
        ]

    def recent(self, count):
        """The last ``count`` finished lines, as handles that ``rewrite`` accepts."""
        finished = len(self.lines) - 1  # The last stored line is still being written.
        return [self.lines[index] for index in range(max(0, finished - count), finished)]

    recent_lines = recent

    def rewrite(self, line, text):
        """Replace one stored line's text, given its handle from ``recent``.

        A line already dropped from the display is left alone. ``text`` holds no
        line break.
        """
        index = next((i for i, stored in enumerate(self.lines) if stored is line), None)
        if index is None:
            return
        fragments = self._fragments(text.replace("\n", " "))
        self.characters += sum(len(part[1]) for part in fragments) - sum(
            len(part[1]) for part in line
        )
        line[:] = fragments
        self.wrapped[index] = None
        self.invalidate()

    def refresh(self, line):
        """Lay out a stored line again, given its handle from ``recent``, as when the
        steps of a task it shows have changed."""
        for index in range(len(self.lines) - 1, -1, -1):
            if self.lines[index] is line:
                self.wrapped[index] = None
                self.invalidate()
                return

    def mark_steps(self, line, steps) -> None:
        """Note that stored line ``line`` shows ``steps``, which Ctrl-O opens."""
        line.steps = steps
        self.has_steps = True

    def toggle_steps(self) -> bool:
        """Expand every step's output, or fold it if any is already open."""
        groups = [(i, line.steps) for i, line in enumerate(self.lines) if hasattr(line, "steps")]
        self.steps_open = not (
            any(group.opened for _, group in groups) if groups else self.steps_open
        )
        for index, group in groups:
            group.opened = self.steps_open
            self.wrapped[index] = None
        self.invalidate()
        return self.steps_open

    def set_partial(self, text, shape=None):
        """Show ``text`` as the line being written, in place of what it showed so far:
        a reply's line laid out again as more of it arrives. ``text`` holds no line
        break."""
        fragments = self._fragments(text.replace("\n", " "))
        if "\t" in text:
            fragments = expand_tabs(fragments)
        self.characters += sum(len(part[1]) for part in fragments) - sum(
            len(part[1]) for part in self.lines[-1]
        )
        self.lines[-1] = list(fragments)
        self.wrapped[-1] = None
        self.shapes[-1] = shape
        self.invalidate()

    def write(self, text, shape=None):
        """Write ``text``; each line it starts is laid out as ``shape`` says."""
        fragments = self._fragments(text)
        lines = list(split_lines(fragments))
        if "\t" in text:
            column = sum(get_cwidth(part[1]) for part in self.lines[-1])
            lines = [
                expand_tabs(line, column if index == 0 else 0) for index, line in enumerate(lines)
            ]
        if lines[0] and not any(part[1] for part in self.lines[-1]):
            self.shapes[-1] = shape
        self.lines[-1].extend(lines[0])
        self.wrapped[-1] = None
        self.lines.extend(lines[1:])
        self.wrapped.extend([None] * (len(lines) - 1))
        self.shapes.extend([shape] * (len(lines) - 1))
        self.characters += sum(len(part[1]) for line in lines for part in line)
        while len(self.lines) > MAX_LINES or self.characters > MAX_CHARACTERS:
            self.trimmed = True
            if len(self.lines) > 1:
                self.characters -= sum(len(part[1]) for part in self.lines.popleft())
                self.wrapped.popleft()
                self.shapes.popleft()
                line, offset = self.anchor
                self.anchor = (line - 1, offset) if line > 0 else (0, 0)
                if self.selected is not None:
                    start, end = self.selected
                    self.selected = (
                        None
                        if end[0] == 0
                        else (
                            (start[0] - 1, start[1]) if start[0] else (0, 0),
                            (end[0] - 1, end[1]),
                        )
                    )
            else:
                excess = self.characters - MAX_CHARACTERS
                style, value = self.lines[0][0][:2]
                removed = min(excess, len(value))
                if removed == len(value):
                    self.lines[0].pop(0)
                else:
                    self.lines[0][0] = (style, value[removed:])
                self.wrapped[0] = None
                self.characters -= removed
        self.invalidate()

    def write_row(self, text, layout, shape=None):
        """Write ``text`` and its final newline as one stored line that
        ``layout(columns)`` lays out again whenever the width changes; ``columns`` is
        what the line may use (prose_columns, or the whole width for a wide shape).

        Text that does not start a line, or does not end one, is written as it is.
        """
        if any(part[1] for part in self.lines[-1]) or not text.endswith("\n"):
            self.write(text, shape)
            return
        fragments = self._fragments(text[:-1])
        self.characters -= sum(len(part[1]) for part in self.lines[-1])
        self.lines[-1] = FittedLine(layout, fragments)
        self.wrapped[-1] = None
        self.shapes[-1] = shape
        self.characters += sum(len(part[1]) for part in fragments)
        self.write("\n", shape)

    def columns_of(self, index, width):
        """The columns stored line ``index`` may use at ``width``."""
        shape = self.shapes[index] if index >= 0 else None
        return width if shape is not None and shape.wide else prose_columns(width)

    def create_content(self, width, height):
        count = len(self.lines)
        # Retain paragraph spacing for later writes, but follow actual text rather
        # than trailing newlines, even when the viewport is only one row tall.
        while count > 1 and not any(part[1] for part in self.lines[count - 1]):
            count -= 1
        rows, starts, pads = [], [], []
        if self.trimmed:
            rows.append(
                [
                    (
                        "class:hint",
                        "  Earlier display text omitted; saved conversation remains available.",
                    )
                ]
            )
            starts.append((-1, 0))
            pads.append(0)
        for index in range(count):
            cached = self.wrapped[index]
            if cached is None or cached[0] != width:
                line = self.lines[index]
                shape = self.shapes[index]
                columns = self.columns_of(index, width)
                # Text keeps a right margin as wide as the left one.
                fill = max(1, columns - TAB_MARGIN if columns > 2 * TAB_MARGIN + 4 else columns)
                pieces = [line]
                if isinstance(line, FittedLine):
                    pieces = list(split_lines(self._fragments(line.layout(columns))))
                    fragments = [part for piece in pieces for part in piece]
                    self.characters += sum(len(part[1]) for part in fragments) - sum(
                        len(part[1]) for part in line
                    )
                    line[:] = fragments
                lead = shape.lead if shape is not None else ()
                wrapped, offsets, indents, base = [], [], [], 0
                for piece in pieces:
                    begins = []
                    piece_rows = wrap_fragments(piece, fill, starts=begins, lead=lead)
                    offsets += [base + begin for begin in begins]
                    # A row after a piece's first starts with its indentation alone.
                    indents += [
                        len(row[0][1]) if number else 0 for number, row in enumerate(piece_rows)
                    ]
                    if shape is not None and shape.band:
                        piece_rows = [_banded(row, shape.band, fill) for row in piece_rows]
                    wrapped += piece_rows
                    base += sum(len(part[1]) for part in piece)
                cached = self.wrapped[index] = (width, wrapped, offsets, indents)
            rows.extend(cached[1])
            starts.extend((index, offset) for offset in cached[2])
            pads.extend(cached[3])
        self.rows, self.pads = starts, pads
        if self.selected is not None:
            self._highlight(rows)
        self.labels = {}
        if width >= COPY_LABEL_COLUMNS:
            for row, (index, offset) in enumerate(starts):
                line = self.lines[index] if index >= 0 else None
                if offset or (row and starts[row - 1][0] == index) or not _offer(line):
                    continue
                columns = self.columns_of(index, width)
                labelled = _labelled(rows[row], columns)
                if labelled is not None:
                    rows[row] = labelled
                    label_end = columns - TAB_MARGIN
                    self.labels[row] = (label_end - len(COPY_LABEL) - 1, label_end, index)
        if self.follow:
            row = len(rows) - 1
            column = sum(len(part[1]) for part in rows[row])
        else:
            row = self._row_of(self.anchor)
            column = min(self.anchor_column, sum(len(part[1]) for part in rows[row]))
            # The anchored row stays the top row when a resize rewraps the lines
            # above it or old lines are dropped.
            if self.window.vertical_scroll != row:
                self.window.vertical_scroll, self.window.vertical_scroll_2 = row, 0
        return UIContent(
            get_line=lambda index: rows[index],
            line_count=len(rows),
            cursor_position=Point(column, row),
            show_cursor=False,
        )

    def _row_of(self, anchor):
        """The last drawn row that starts at or before the anchored character."""
        line, offset = anchor
        found = 0
        for index, (row_line, row_offset) in enumerate(self.rows):
            if (row_line, row_offset) <= (line, offset):
                found = index
            else:
                break
        return found

    def scroll(self, amount):
        info = self.window.render_info
        if info is None:
            return
        content, width = info.ui_content, info.window_width

        def height(index, stop=None):
            return content.get_height_for_line(index, max(1, width), None, slice_stop=stop)

        line = info.first_visible_line()
        offset = self.window.vertical_scroll_2 + amount
        while offset < 0 and line > 0:
            line -= 1
            offset += height(line)
        while line < content.line_count - 1:
            line_height = height(line)
            if offset < line_height:
                break
            offset -= line_height
            line += 1
        offset = max(0, offset)
        length = sum(len(part[1]) for part in content.get_line(line))
        # Find a character on this visual row, including wide Unicode characters.
        low, high = 0, length
        while low < high:
            middle = (low + high) // 2
            if height(line, middle) <= offset:
                low = middle + 1
            else:
                high = middle
        remaining = -offset
        for index in range(line, content.line_count):
            remaining += height(index)
            if remaining > info.window_height:
                break
        self.anchor = self.rows[line] if line < len(self.rows) else (0, 0)
        self.anchor_column = low
        self.follow = amount > 0 and remaining <= info.window_height
        self.window.vertical_scroll = line
        self.window.vertical_scroll_2 = offset
        self.invalidate()

    def latest(self):
        self.follow = True
        self.invalidate()

    def show_line(self, line, *, expand: bool = True) -> bool:
        """Bring a stored step to the top and open its output when reached from the panel."""
        index = next((i for i, stored in enumerate(self.lines) if stored is line), None)
        if index is None:
            return False
        group = getattr(line, "steps", None)
        if group is not None and group.opened != expand:
            group.opened = expand
            self.wrapped[index] = None
        self.anchor, self.anchor_column = (index, 0), 0
        self.follow = False
        self.invalidate()
        return True

    def show_record(self, page: dict) -> None:
        """Show a saved step before the live transcript, keeping its active tail intact."""
        from .details import ACTION_CHARACTERS, details_text
        from .presentation import sanitize

        text = sanitize(details_text(page), exact=True).expandtabs(4)
        if len(page.get("action", "")) >= ACTION_CHARACTERS:
            text += f"\nRecorded action shown up to the {ACTION_CHARACTERS:,}-character limit."
        text = "\n".join("  " + line if line else "" for line in text.split("\n"))
        line = FittedLine(lambda _columns: text, [])
        # Reading further records replaces this one inspection. The live presenter
        # continues to own the unfinished line at the opposite end of these deques.
        if self.lines[0] is self.saved_line:
            self.characters -= sum(len(part[1]) for part in self.lines[0])
            self.lines[0], self.wrapped[0] = line, None
        else:
            self.lines.appendleft(line)
            self.wrapped.appendleft(None)
            self.shapes.appendleft(None)
        self.saved_line = line
        self.clear_selection()
        self.show_line(line)

    def clear_record(self) -> None:
        if self.saved_line is not None and self.lines[0] is self.saved_line:
            self.characters -= sum(len(part[1]) for part in self.lines.popleft())
            self.wrapped.popleft()
            self.shapes.popleft()
            index, offset = self.anchor
            self.anchor = (max(0, index - 1), offset if index > 0 else 0)
            self.clear_selection()
            self.latest()
        self.saved_line = None

    def offer_copy(self, text):
        """Offer ``text`` on the last finished line: "copy" at its right end copies it."""
        if len(self.lines) < 2:
            return
        index = len(self.lines) - 2
        self.lines[index] = CopyLine(self.lines[index], text)
        self.wrapped[index] = None
        self.invalidate()

    def clicked(self, x, y):
        """Toggle a diff on its disclosure or return the text of a copy label."""
        info = self.window.render_info
        row, before = (info.visible_line_to_row_col if info else {}).get(y, (None, 0))
        if row in self.labels:
            start, end, index = self.labels[row]
            if start <= before + x < end:
                return _offer(self.lines[index])
        if row is None or row >= len(self.rows) or not self.allow_step_click():
            return None
        index = self.rows[row][0]
        group = getattr(self.lines[index], "steps", None) if index >= 0 else None
        if (
            not group
            or not group.disclosure
            or (row + 1 < len(self.rows) and self.rows[row + 1][0] == index)
        ):
            return None
        label = "".join(part[1] for part in info.ui_content.get_line(row))
        if len(label) - len(label.lstrip()) <= before + x < get_cwidth(label.rstrip()):
            self.show_line(self.lines[index], expand=not group.opened)
        return None

    # ---------------------------------------------------------- selection
    # See terminal_select: positions are (stored line, character offset).

    def _parts(self, index):
        """A stored line's text; how many of its first characters are the display's
        own, the margin and a code block's frame; whether the whole line is, as a
        rule or a code block's edge is; and whether it is a line of code."""
        line = self.lines[index]
        text = "".join(part[1] for part in line)
        lead = len(text) - len(text.lstrip(" "))
        skip = min(TAB_MARGIN, lead)
        rest = text[skip:]
        # A reply's text, and a code block or a table in it, starts two cells further
        # in, under the text after the bullet that starts the reply block.
        inner = min(REPLY_MARGIN, lead)
        body = text[inner:]
        if body[:1] in ("╭", "╰") and _style_at(line, inner) == _RULE:
            return text, len(text), True, False
        if body.startswith("│ ") and _style_at(line, inner) == _RULE:
            return text, inner + 2, False, True
        if rest.strip() and all(ord(char) in _BOX or char == " " for char in rest):
            return text, len(text), True, False
        shape = self.shapes[index] if 0 <= index < len(self.shapes) else None
        if shape is not None and shape.band and rest.startswith(("› ", "  ")):
            # A message the person sent: its mark, or the indent under it, is the display's.
            return text, skip + 2, False, False
        if rest.startswith(BULLET + " "):
            # The bullet of a reply block or a step is the display's.
            return text, skip + 2, False, False
        lead_text = "".join(part[1] for part in shape.lead) if shape is not None else ""
        if lead_text.startswith(" " * REPLY_MARGIN):
            return text, inner, False, False
        return text, skip, False, False

    def _range(self, index):
        """The selected part of one stored line, after the display's own characters."""
        (first, low), (last, high) = self.selected
        text, skip, whole, code = self._parts(index)
        if whole:
            return text, 0, 0, code
        low = max(skip, low if index == first else 0)
        high = min(len(text), high if index == last else len(text))
        return text, low, high, code

    def _highlight(self, rows):
        first, last = self.selected[0][0], self.selected[1][0]
        ranges = {}
        for row, (index, offset) in enumerate(self.rows):
            if not first <= index <= last or index < 0:
                continue
            if index not in ranges:
                ranges[index] = self._range(index)[1:3]
            low, high = ranges[index]
            pad = self.pads[row]
            length = sum(len(part[1]) for part in rows[row]) - pad
            low, high = max(low, offset), min(high, offset + length)
            if low < high:
                rows[row] = highlight(rows[row], pad + low - offset, pad + high - offset)

    def position(self, x, y):
        info = self.window.render_info
        visible = info.visible_line_to_row_col if info is not None else None
        if not visible or not self.rows:
            return None
        if y < min(visible):
            y, x = min(visible), 0
        elif y > max(visible):
            y, x = max(visible), 1 << 30
        row, before = visible.get(y, (None, 0))
        if row is None or row >= len(self.rows):
            return None
        index, offset = self.rows[row]
        if index < 0:
            return (0, 0)
        character = cell_index(info.ui_content.get_line(row), before + max(0, x))
        length = sum(len(part[1]) for part in self.lines[index])
        return index, min(length, offset + max(0, character - self.pads[row]))

    def unit_at(self, position, unit):
        index, offset = position
        text, skip, _whole, _code = self._parts(index)
        if unit == "line":
            return (index, 0), (index, len(text))
        if unit == "word":
            start, end = word_span(text, offset, skip)
            return (index, start), (index, end)
        return position, (index, min(offset + 1, len(text)))

    def select(self, start, end):
        if (start, end) != self.selected:
            self.selected = (start, end)
            self.invalidate()

    def clear_selection(self):
        if self.selected is not None:
            self.selected = None
            self.invalidate()

    def selected_text(self):
        """The selected text as written: a wrapped line is one line, without the margin,
        a code block's frame and edges; lines of code keep their spaces."""
        if self.selected is None:
            return ""
        lines = []
        last = min(self.selected[1][0], len(self.lines) - 1)
        for index in range(max(0, self.selected[0][0]), last + 1):
            if self._parts(index)[2]:
                continue
            text, low, high, code = self._range(index)
            part = text[low:high] if high > low else ""
            lines.append(part if code else part.rstrip())
        return "\n".join(lines).strip("\n")

    def mouse_handler(self, event):
        if event.event_type == MouseEventType.SCROLL_UP:
            self.scroll(-3)
        elif event.event_type == MouseEventType.SCROLL_DOWN:
            self.scroll(3)
        else:
            return NotImplemented


class TerminalScreen:
    """One renderer and input owner for the entire interactive session."""

    def __init__(
        self,
        session,
        on_closed,
        *,
        notice=None,
        asking=None,
        model=None,
        context_window=None,
        jobs=None,
    ):
        self.session = session
        self.app = session.app
        self.on_closed = on_closed
        # notice(text, quiet=...) shows one line in the footer for a few seconds.
        self.notice = notice
        self._copies = set()
        # Copies run one at a time, so the clipboard ends with the last one.
        self._copying = asyncio.Lock()
        self.activity = ""
        self.conversation = Conversation(
            self.app.invalidate, allow_step_click=lambda: self.panel.may_browse()
        )
        self.task = None
        self.ready = asyncio.Event()
        self.app.after_render += lambda _: self.ready.set()
        composer = self.app.layout.container
        floats = []
        # Completion menus need the screen's available space, not the bounded
        # input window's height. Keep their existing focus and selection rules.
        for container in list(self.app.layout.walk()):
            if isinstance(container, FloatContainer):
                floats.extend(container.floats)
                container.floats = []
        for item in floats:
            if isinstance(item.content, CompletionsMenu):
                # The command menu may use two thirds of the rows: 16 of 24, 40 of 60.
                item.content.content.height = lambda: Dimension(
                    min=1, max=max(1, self.app.output.get_size().rows * 2 // 3)
                )
        # A list to choose from (see terminal_picker) takes the composer's place
        # while it is open; the composer keeps its draft, hidden and unchanged.
        self.picker = None
        picking = Condition(lambda: self.picker is not None)
        no_picker = Window(height=0)
        # An empty row keeps the conversation off the activity line and the message box
        # below it, except on a short screen, where every row holds text.
        roomy = Condition(lambda: self.app.output.get_size().rows >= SPACED_ROWS)
        composer_window = next(
            (
                window
                for window in self.app.layout.find_all_windows()
                if isinstance(window.content, BufferControl)
                and window.content.buffer is session.default_buffer
            ),
            None,
        )
        # The Activity panel (terminal_panel): beside the conversation on a wide terminal,
        # over its right side on a narrow one when F2 opens it. The message box, the
        # status line, lists and the approval box keep the whole width.
        from .terminal_beacon import Beacon
        from .terminal_panel import ActivityPanel

        # A new model learns the folder's earlier tasks once its session is known.
        self._history_wanted = model is None
        if model is None:
            from .activity import ActivityModel

            model = ActivityModel()
        self.panel = ActivityPanel(
            self.app,
            model,
            self.conversation,
            lambda: (composer_window, session.default_buffer),
            context_window=context_window,
            copy_patch=lambda text: self.copy(text, require_exact=True),
        )
        # The tab title, progress report and bell, from the panel's tick (SPEC-2, 5).
        self.beacon = Beacon(self.write_raw, os.environ)
        # The job store's rows (cli.py gives them), for the panel's model: a background
        # command that still runs is still open.
        self.jobs = jobs
        # True while a question waits for an answer: the panel never takes the keys then,
        # nor while a list is open.
        self.asking = asking or (lambda: False)
        self.panel.may_browse = lambda: self.picker is None and not self.asking()
        nothing = Window(width=0)
        self.conversation_area = FloatContainer(
            VSplit(
                [
                    self.conversation.window,
                    DynamicContainer(lambda: self.panel.box if self.panel.beside() else nothing),
                ]
            ),
            floats=[
                Float(
                    DynamicContainer(lambda: self.panel.box if self.panel.over() else nothing),
                    top=0,
                    bottom=0,
                    right=0,
                )
            ],
        )
        self._step_line = None
        self.app.layout.container = FloatContainer(
            HSplit(
                [
                    self.conversation_area,
                    ConditionalContainer(Window(height=1), filter=roomy),
                    Window(FormattedTextControl(self._status), height=1, wrap_lines=False),
                    ConditionalContainer(composer, filter=~picking),
                    ConditionalContainer(
                        DynamicContainer(lambda: self.picker or no_picker), filter=picking
                    ),
                ]
            ),
            floats=floats,
        )
        self.app.full_screen = self.app.renderer.full_screen = True
        self.app.erase_when_done = self.app.renderer.erase_when_done = True
        self.app.min_redraw_interval = 1 / 30
        self.app.ttimeoutlen = 0.15
        self.app.timeoutlen = 0.3
        session.mouse_support = True
        # The mouse selects and copies text; see terminal_select.
        self.picker_window = None
        self.selection = MouseSelection(
            self._selectable,
            lambda: (composer_window, session.default_buffer),
            self.copy,
            self.panel.leave,
        )
        self.app.after_render += self.selection.after_render
        session.key_bindings = merge_key_bindings(
            [
                session.key_bindings or KeyBindings(),
                self.selection.key_bindings(),
                self._panel_keys(),
            ]
        )
        # Every key the person presses is news to the panel ("while you were away");
        # the mouse and the terminal's own reports are not.
        processor = self.app.key_processor
        feed_keys = processor.feed_multiple

        def noted(key_presses, first=False):
            if any(press.key not in _NOT_KEYS for press in key_presses):
                self.panel.key_pressed()
                self.selection.key_pressed()
            feed_keys(key_presses, first=first)

        processor.feed_multiple = noted
        self._ticking = None
        if isinstance(getattr(self.app.input, "vt100_parser", None), Vt100Parser):
            self.app.input.vt100_parser = MouseReports(self.app.input.vt100_parser)

    def _selectable(self):
        """Selection targets in front-to-back order at their actual window bounds."""
        targets = []
        if self.picker is not None and self.picker_window is not None:
            targets.append((self.picker_window.content, self.picker_window))
        if self.panel.visible():
            targets.append((self.panel.control, self.panel.window))
        if not self.panel.over():
            targets.append((self.conversation, self.conversation.window))
        return targets

    def _panel_keys(self) -> KeyBindings:
        keys = KeyBindings()

        @keys.add("f2")
        def show_or_hide(event):
            self.panel.toggle()

        in_composer = Condition(lambda: not self.panel.browsing())
        buffer = self.session.default_buffer
        # Ctrl-G still dismisses a completion, selection or history search in the draft.
        focus_shortcut = (
            has_focus(buffer)
            & ~has_completions
            & ~has_selection
            & Condition(lambda: self.panel.may_browse() and not buffer.validation_error)
        )

        @keys.add("f3", filter=in_composer)
        @keys.add("c-g", filter=focus_shortcut)
        def browse(event):
            # The panel never answers a question: while one waits, its keys stay there
            # (ActivityPanel.may_browse).
            self.panel.enter()

        return keys

    def restore_activity(self, session_id: str, events, settings: dict) -> None:
        """Open this session's saved activity beside its transcript recap."""
        self._step_line = None
        self.conversation.clear_record()
        self.panel.restore_session(session_id, events)
        self.panel.model.configure(settings)
        self._history_wanted = False
        self._read_history(session_id)

    def observe(self, event: dict) -> None:
        """Every event the Presenter shows, after it showed it: the panel's model learns
        it, and a step's line in the conversation is noted for Enter."""
        if not self.panel.feed(event):
            return
        kind = event.get("kind", event)
        name = kind.get("type")
        if name == "user_message":
            self.panel.lines.clear()
            self._step_line = None
        elif name == "tool_call_requested":
            self.panel.lines.pop((kind.get("call") or {}).get("id"), None)
        elif name == "tool_started" and isinstance(kind.get("call_id"), str):
            if self._step_line is not None:
                self.panel.lines[kind["call_id"]] = self._step_line
        elif name == "tool_finished" and type(event.get("seq")) is int and event["seq"] > 0:
            line = self.panel.lines.get((kind.get("result") or {}).get("call_id"))
            if line is not None:
                self.panel.result_lines[event["seq"]] = line
        if self._history_wanted and isinstance(event.get("session"), str):
            self._history_wanted = False
            self._read_history(event["session"])

    def _read_history(self, session_id: str) -> None:
        """The folder's earlier tasks, read in a thread (activity_history), for the
        panel's model; the screen never waits for them."""
        from .activity_history import read_in_background

        # Without a running loop, a home folder or a thread to be had, it has none.
        with contextlib.suppress(RuntimeError):
            loop, model = asyncio.get_running_loop(), self.panel.model
            read_in_background(
                Path.home(),
                session_id,
                lambda rows: loop.call_soon_threadsafe(self.panel.history, model, rows),
            )

    async def _tick(self):
        """The panel's gear: its timers move four times a second; once a second the job
        store is read, in a thread, as a look at it can wait on another Gear Fifth."""
        from .protocol import GearFifthError
        from .terminal_panel import REDRAW_SECONDS

        ticks = 0
        while True:
            await asyncio.sleep(REDRAW_SECONDS)
            if ticks % 4 == 0 and self.jobs is not None:
                model = self.panel.model
                try:
                    rows = await asyncio.to_thread(self.jobs)
                except (GearFifthError, OSError):
                    rows = None  # a record being written; the next look reads it
                if rows is not None and model is self.panel.model:
                    self.panel.jobs(rows)
            ticks += 1
            self.panel.tick()
            last_key = getattr(self.panel.model, "last_key", None)
            self.beacon.update(self.panel.snapshot(), self.panel.now_ms(), last_key)

    def offer_copy(self, text):
        self.conversation.offer_copy(text)

    def write_raw(self, sequence):
        """Send a sequence to the terminal now, such as the clipboard's."""
        self.app.output.write_raw(sequence)
        self.app.output.flush()

    def copy(self, text, *, require_exact=False):
        """Copy text and report the result in the footer."""
        from .clipboard import copy_text

        async def copying():
            async with self._copying:
                copied, line = await copy_text(text, self.write_raw, require_exact=require_exact)
            if self.notice is not None:
                self.notice(line, quiet=copied)

        task = asyncio.get_running_loop().create_task(copying())
        self._copies.add(task)
        task.add_done_callback(self._copies.discard)
        return task

    def _status(self):
        if not self.conversation.follow:
            return [("class:hint", "  Reading earlier messages · Ctrl-End latest")]
        if self.picker is not None and not self.asking():
            return []
        return ANSI(self.activity)

    def panel_has_keys(self) -> bool:
        return self.app.layout.has_focus(self.panel.window)

    def running_escape_hint(self) -> str | None:
        if self.panel_has_keys():
            return "back"
        if self.panel.over():
            return "close timeline"
        return None if self.panel.esc_guarded() else "stop"

    def write(self, text, shape=None):
        self.conversation.write(text, shape)

    def write_row(self, text, layout, shape=None):
        self.conversation.write_row(text, layout, shape)

    def set_partial(self, text, shape=None):
        self.conversation.set_partial(text, shape)

    def recent_lines(self, count):
        return self.conversation.recent(count)

    # The Presenter asks a Conversation and a screen alike.
    recent = recent_lines

    def rewrite(self, line, text):
        self.conversation.rewrite(line, text)

    def refresh(self, line):
        self.conversation.refresh(line)

    @property
    def steps_open(self) -> bool:
        return self.conversation.steps_open

    def toggle_steps(self) -> bool:
        return self.conversation.toggle_steps()

    def mark_steps(self, line, steps) -> None:
        self.conversation.mark_steps(line, steps)
        # The steps that start next are on this line, until another one starts.
        self._step_line = line

    def set_activity(self, text):
        self.activity = text
        self.app.invalidate()

    def open_picker(self, picker):
        """Show ``picker`` (a terminal_picker.Picker) in place of the composer, with every key.

        Its part of the screen is modal, so a click elsewhere cannot give the
        composer the focus. It uses at most two thirds of the rows, as the
        command menu does, and the whole width.
        """
        control = PickerControl(picker)
        self.panel.leave()

        def height():
            size = self.app.output.get_size()
            limit = min(max(4, size.rows * 2 // 3), max(1, size.rows - 1))
            return Dimension.exact(min(picker.height(size.columns), limit))

        window = Window(control, height=height, dont_extend_height=True, style="class:picker")
        control.window = self.picker_window = window
        self.picker = HSplit([window], modal=True)
        self.conversation.latest()
        self.app.layout.focus(window)
        self.app.invalidate()

    def open_approval(self, box):
        """Show ``box`` (a terminal_approval.ApprovalBox) in place of the composer, with
        every key, where a list opens; close_picker closes it. Its text is not selectable,
        and a click in it does nothing."""
        from .terminal_approval import ApprovalControl

        def size():
            size = self.app.output.get_size()
            return size.columns, size.rows

        control = ApprovalControl(box, size)
        self.panel.leave()

        def height():
            columns, rows = size()
            return Dimension.exact(box.height(columns, rows))

        window = Window(control, height=height, dont_extend_height=True, style="class:approval")
        self.picker_window = None
        self.picker = HSplit([window], modal=True)
        self.conversation.latest()
        self.app.layout.focus(window)
        self.app.invalidate()

    def close_picker(self):
        """Give the composer back its place and the focus; its draft is as it was."""
        if self.picker is None:
            return
        self.picker = self.picker_window = None
        self.app.layout.focus(self.session.default_buffer)
        self.app.invalidate()

    async def start(self):
        # The conversation's text is laid out for what the panel leaves of the width.
        set_conversation_columns(self.panel.conversation_columns)
        self._ticking = asyncio.create_task(self._tick())
        self.task = asyncio.create_task(
            self.app.run_async(handle_sigint=False, set_exception_handler=False)
        )
        self.task.add_done_callback(lambda _: self.on_closed())
        ready = asyncio.create_task(self.ready.wait())
        try:
            await self.wait(ready)
        finally:
            ready.cancel()
            await asyncio.gather(ready, return_exceptions=True)

    async def wait(self, future):
        await asyncio.wait((future, self.task), return_when=asyncio.FIRST_COMPLETED)
        if self.task.done():
            try:
                self.task.result()
            except EOFError:
                pass
            raise EOFError
        return await future

    async def close(self):
        set_conversation_columns(None)
        if self._ticking is not None:
            self._ticking.cancel()
            await asyncio.gather(self._ticking, return_exceptions=True)
            self._ticking = None
        if self.task is not None:
            if not self.task.done():
                self.app.exit()
            try:
                await self.task
            except EOFError:
                pass
            finally:
                self._show_cursor()
                self.beacon.restore()

    def _show_cursor(self):
        """Show the cursor after the screen's own reset, whatever the output believes.

        The output writes a show only when it thinks the cursor hidden, and it drops a
        frame whose write a signal interrupted (EINTR) after it noted the frame's
        cursor, so it can think the cursor shown while the terminal's last write hid it.
        """
        with contextlib.suppress(OSError, ValueError):
            self.app.output.write_raw("\x1b[?25h")
            self.app.output.flush()
