"""Select text with the mouse in the full-screen terminal and copy it on release.

Press, drag and release selects the text between the two points; a double click
selects a word and a triple click a line, and dragging after one extends by
words or lines. Dragging above the conversation's top row or below its last row
scrolls it and extends the selection. The text goes to the clipboard on release
(see clipboard.copy_text) and the footer says so. A plain click clears the
selection; a diff's fold control opens or folds it and a "copy" label copies what
it offers (a target's ``clicked(x, y)``). A click here only affects the display or
the clipboard.

A target is the conversation, the Activity panel, or an open list.
It maps a cell of its window to a position, a
(row, offset) pair that sorts in reading order, and offers:

- ``position(x, y)``: the position under the cell, or None; a cell above or
  below the window means its first or last row;
- ``unit_at(position, unit)``: (start, end) of the "char", "word" or "line" there;
- ``select(start, end)``, ``clear_selection()`` and ``selected_text()``;
- ``scroll(rows)``, for a target that scrolls.

The message box keeps prompt_toolkit's own selection; what it selects is copied
on release too.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import suppress

from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.key_binding.bindings.mouse import (
    load_mouse_bindings,
    typical_mouse_events,
    urxvt_mouse_events,
    xterm_sgr_mouse_events,
)
from prompt_toolkit.keys import Keys
from prompt_toolkit.mouse_events import MouseButton, MouseEventType
from prompt_toolkit.utils import get_cwidth

# Presses closer together than this, on the same cell, count as a double or triple click.
CLICK_SECONDS = 0.5
# How often a drag held beyond the conversation's edge scrolls it.
SCROLL_SECONDS = 0.05
# Besides letters and digits, a word holds these, so a path or an address is one word.
WORD_CHARACTERS = "_-./~:@#%+=?&$"
# A word does not end with these.
WORD_ENDS = ".:?"
SELECTED = " class:selected"

# prompt_toolkit's own handling of a mouse report: it calls the handler of the
# window under the pointer, such as the wheel's.
_DEFAULT = next(
    binding.handler
    for binding in load_mouse_bindings().bindings
    if binding.keys == (Keys.Vt100MouseEvent,)
)


def cell_index(fragments, cells: int) -> int:
    """The index of the character drawn at cell ``cells`` of a row of fragments;
    the row's length when the cell is past its end."""
    index = 0
    for fragment in fragments:
        for char in fragment[1]:
            width = get_cwidth(char)
            if cells < width:
                return index
            cells -= width
            index += 1
    return index


def highlight(fragments, start: int, end: int) -> list:
    """The row with the characters from ``start`` to ``end`` shown as selected."""
    result, offset = [], 0
    for fragment in fragments:
        style, text = fragment[0], fragment[1]
        low, high = max(0, start - offset), min(len(text), end - offset)
        if low < high:
            if low:
                result.append((style, text[:low]))
            result.append((style + SELECTED, text[low:high]))
            if high < len(text):
                result.append((style, text[high:]))
        else:
            result.append((style, text))
        offset += len(text)
    return result


def _word(char: str) -> bool:
    return char.isalnum() or char in WORD_CHARACTERS


def word_span(text: str, offset: int, floor: int = 0) -> tuple[int, int]:
    """The word of ``text`` at ``offset``, not before ``floor``; the one character
    there when it is no part of a word."""
    if offset >= len(text):
        return len(text), len(text)
    if not _word(text[offset]):
        return offset, offset + 1
    start, end = offset, offset + 1
    while start > floor and _word(text[start - 1]):
        start -= 1
    while end < len(text) and _word(text[end]):
        end += 1
    while end - 1 > offset and text[end - 1] in WORD_ENDS:
        end -= 1
    return start, end


def read_report(data: str):
    """(button, event type, x, y) of one mouse report, with 0-based screen cells, or
    None for a report prompt_toolkit would not handle either."""
    try:
        if data[2] == "M":
            code, x, y = map(ord, data[3:6])
            button, kind, _ = typical_mouse_events[code]
            # Characters the input reader could not decode arrive as surrogates.
            x, y = (x - 0xDC00 if x >= 0xDC00 else x) - 32, (y - 0xDC00 if y >= 0xDC00 else y) - 32
        else:
            body = data[2:]
            sgr = body[:1] == "<"
            body = body[1:] if sgr else body
            code, x, y = map(int, body[:-1].split(";"))
            if sgr:
                button, kind, _ = xterm_sgr_mouse_events[code, body[-1]]
            else:
                button, kind, _ = urxvt_mouse_events.get(
                    code, (MouseButton.UNKNOWN, MouseEventType.MOUSE_MOVE, None)
                )
    except (KeyError, ValueError, IndexError):
        return None
    return button, kind, x - 1, y - 1


def offsets(window):
    """The screen cell where ``window`` was drawn last, or None before it is drawn."""
    info = window.render_info if window is not None else None
    if info is None:
        return None
    return getattr(info, "_x_offset", 0), getattr(info, "_y_offset", 0), info


class _Drag:
    def __init__(self, target, window, unit, start, end, cell):
        self.target, self.window, self.unit = target, window, unit
        self.start, self.end = start, end
        self.cell = self.pointer = cell
        self.moved = unit != "char"
        # Dragging onto the top row scrolls up only after the pointer has been lower.
        self.below_top = cell[1] > 0


class MouseSelection:
    """Owns every mouse report of the full screen (see the module description).

    ``targets()`` lists (target, window) pairs from the topmost; ``composer`` is
    the message box's window and buffer; ``copy(text)`` puts text on the clipboard
    and says so. Reports this does not take are handled as prompt_toolkit would.
    """

    def __init__(self, targets, composer, copy, focus_composer):
        self.targets = targets
        self.composer = composer
        self.copy = copy
        self.focus_composer = focus_composer
        self.drag: _Drag | None = None
        # The previous press and the identity of what was under that screen cell.
        self.last_press = None
        self._pressed_link = None
        self.composer_pressed = False
        self.rendered = asyncio.Event()
        self.scroller: asyncio.Task | None = None
        # A double click's word waits for the click interval, since a third click
        # selects the line instead: (timer, text).
        self.waiting = None

    def key_bindings(self) -> KeyBindings:
        keys = KeyBindings()
        keys.add(Keys.Vt100MouseEvent)(self.handle)
        return keys

    def after_render(self, _app=None) -> None:
        self.rendered.set()

    def key_pressed(self) -> None:
        self.last_press = None
        self._pressed_link = None

    def clicked_link(self, name: str, event) -> bool:
        """A formatted-text link activates on release in the cell where it was pressed."""
        cell = (name, event.position)
        if event.event_type == MouseEventType.MOUSE_DOWN and event.button == MouseButton.LEFT:
            self._pressed_link = cell
        return (
            event.event_type == MouseEventType.MOUSE_UP
            and event.button in (MouseButton.LEFT, MouseButton.UNKNOWN)
            and self._pressed_link == cell
        )

    def clear(self, keep=None) -> None:
        for target, _window in self.targets():
            if target is not keep:
                target.clear_selection()

    def handle(self, event):
        report = read_report(event.data)
        if report is None:
            return _DEFAULT(event)
        button, kind, x, y = report
        if kind != MouseEventType.MOUSE_UP:
            self._pressed_link = None
        with suppress(Exception):
            y -= event.app.renderer.rows_above_layout
        if self.drag is not None:
            if kind == MouseEventType.MOUSE_MOVE and button != MouseButton.NONE:
                self._extend(x, y)
                return None
            if kind in (MouseEventType.SCROLL_UP, MouseEventType.SCROLL_DOWN):
                return _DEFAULT(event)
            # A release, or a press or plain movement after a release that never came.
            if kind == MouseEventType.MOUSE_UP and self._cell(self.drag, x, y) != self.drag.pointer:
                # Some terminals coalesce mouse motion into the final release.
                self._extend(x, y)
            released_here = (
                kind == MouseEventType.MOUSE_UP and self._cell(self.drag, x, y) == self.drag.cell
            )
            self._finish(released_here)
            if kind != MouseEventType.MOUSE_DOWN:
                return None
        if kind == MouseEventType.MOUSE_DOWN and button == MouseButton.LEFT:
            for target, window in self.targets():
                place = offsets(window)
                if place is None:
                    continue
                left, top, info = place
                cell = (x - left, y - top)
                if 0 <= cell[0] < info.window_width and 0 <= cell[1] < info.window_height:
                    self._press(target, window, cell)
                    return None
            self.clear()
            window, _buffer = self.composer()
            place = offsets(window)
            self.composer_pressed = place is not None and (
                0 <= y - place[1] < place[2].window_height
            )
            if self.composer_pressed:
                self.focus_composer()
        result = _DEFAULT(event)
        if kind == MouseEventType.MOUSE_UP:
            self._pressed_link = None
            if self.composer_pressed:
                self.composer_pressed = False
                self._copy_draft()
        return result

    # ------------------------------------------------------------- drags

    def _press(self, target, window, cell) -> None:
        now = time.monotonic()
        count = 1
        context = getattr(target, "click_context", None)
        identity = context(*cell) if context else None
        if self.last_press is not None:
            then, last, place, previous, previous_identity = self.last_press
            if (
                last is target
                and previous_identity == identity
                and now - then < CLICK_SECONDS
                and place[1] == cell[1]
                and abs(place[0] - cell[0]) <= 1
            ):
                count = previous % 3 + 1
        self.last_press = (now, target, cell, count, identity)
        if self.waiting is not None:
            timer, text = self.waiting
            timer.cancel()
            self.waiting = None
            if count != 3:
                self.copy(text)  # Not a triple click: the word is what was meant.
        self.clear(keep=target)
        position = target.position(*cell)
        if position is None:
            target.clear_selection()
            return
        if begin := getattr(target, "begin_selection", None):
            begin(*cell)
        unit = ("char", "word", "line")[count - 1]
        start, end = target.unit_at(position, unit)
        self.drag = _Drag(target, window, unit, start, end, cell)
        if count > 1:
            target.select(start, end)
        else:
            target.clear_selection()

    def _cell(self, drag, x, y):
        place = offsets(drag.window)
        left, top = (place[0], place[1]) if place else (0, 0)
        return x - left, y - top

    def _extend(self, x, y) -> None:
        drag = self.drag
        cell = self._cell(drag, x, y)
        drag.pointer = cell
        if cell[1] > 0:
            drag.below_top = True
        if not drag.moved and cell == drag.cell:
            return
        if cell != drag.cell:
            self.last_press = None  # A drag ends the sequence of single/double/triple clicks.
        drag.moved = True
        self._reselect(drag)
        if self._edge(drag) and (self.scroller is None or self.scroller.done()):
            self.scroller = asyncio.get_running_loop().create_task(self._scroll(drag))

    def _reselect(self, drag) -> None:
        position = drag.target.position(*drag.pointer)
        if position is None:
            return
        start, end = drag.target.unit_at(position, drag.unit)
        drag.target.select(min(drag.start, start), max(drag.end, end))

    def _edge(self, drag) -> int:
        """Rows to scroll while the pointer is beyond the window's top or bottom row."""
        if not hasattr(drag.target, "scroll"):
            return 0
        place = offsets(drag.window)
        if place is None:
            return 0
        height = place[2].window_height
        x, y = drag.pointer
        if y <= 0 and drag.below_top:
            return -1 if y == 0 else max(-3, y - 1)
        if y >= height:
            return min(3, y - height + 1)
        return 0

    async def _scroll(self, drag) -> None:
        while self.drag is drag:
            rows = self._edge(drag)
            if not rows:
                return
            self.rendered.clear()
            drag.target.scroll(rows)
            with suppress(TimeoutError):
                async with asyncio.timeout(0.25):
                    await self.rendered.wait()
            if self.drag is not drag:
                return
            self._reselect(drag)
            await asyncio.sleep(SCROLL_SECONDS)

    def _finish(self, released_here: bool) -> None:
        drag, self.drag = self.drag, None
        if self.scroller is not None:
            self.scroller.cancel()
            self.scroller = None
        if drag is None:
            return
        try:
            self._release(drag, released_here)
        finally:
            if end := getattr(drag.target, "end_selection", None):
                end()

    def _release(self, drag, released_here: bool) -> None:
        if not drag.moved:
            # New output can move a control between the press and release.
            drag.target.clear_selection()
            if released_here and drag.target.position(*drag.cell) == drag.start:
                clicked = getattr(drag.target, "clicked", None)
                text = clicked(*drag.cell) if clicked is not None else None
                context = getattr(drag.target, "click_context", None)
                if context and self.last_press and context(*drag.cell) != self.last_press[-1]:
                    self.last_press = None  # The link opened another page or control.
                if text:
                    self.copy(text)
            return
        text = drag.target.selected_text()
        if not text.strip():
            return
        if drag.unit == "word" and drag.cell == drag.pointer:
            timer = asyncio.get_running_loop().call_later(CLICK_SECONDS, self._copy_word)
            self.waiting = (timer, text)
        else:
            self.copy(text)

    def _copy_word(self) -> None:
        if self.waiting is not None:
            _timer, text = self.waiting
            self.waiting = None
            self.copy(text)

    def _copy_draft(self) -> None:
        """Copy what prompt_toolkit selected in the message box, by a drag or a double click."""
        _window, buffer = self.composer()
        if buffer is None or buffer.selection_state is None:
            return
        start, end = buffer.document.selection_range()
        text = buffer.text[start:end]
        buffer.exit_selection()
        if text.strip():
            self.copy(text)
