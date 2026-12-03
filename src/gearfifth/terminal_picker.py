"""Choose one of a list of rows with the keys, in the full-screen terminal.

``Picker`` holds the state of one list: its title, rows in groups, the filter
typed so far, the cursor and a few status lines. It does no I/O and knows no
terminal, so a caller may change its rows while it is open, for example as a
server answers. ``PickerControl`` draws a ``Picker`` for prompt_toolkit and
``picker_keys`` gives it its keys. ``Terminal.choose`` opens one in place of the
composer and returns the value chosen, or None.

The keys: Up and Down move and wrap at the ends, PgUp and PgDn move a page,
Home and End jump to the first and last row, Enter chooses, Esc and Ctrl-C close
without a choice. Typed text narrows the rows to those whose label contains it,
ignoring case, and Backspace widens them again. When nothing matches, a picker
made with ``typed`` offers the typed text itself as the choice; one made with
``typed_hint`` as well offers it as its last row always, and says so while the
filter is empty. A ``numbered`` picker numbers its first nine rows, and a digit
typed while the filter is empty chooses that row at once. Rows above and below
the part in view are counted at the end of the key line.

Each row is drawn as in the approval box: "❯" before the current row, its number
("1.") where a digit chooses it, the name in the text colour and its details dim
in one column after the longest name; group headings and the key line are dim.

``Field`` is one line to type in the same place, such as an address, or a key
that is never drawn; ``PickerControl`` draws either and gives each its keys.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from prompt_toolkit.application.current import get_app
from prompt_toolkit.data_structures import Point
from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.controls import UIContent, UIControl
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.utils import get_cwidth

from .presentation import sanitize
from .terminal_approval import AnswerGuard, keys_read
from .terminal_select import cell_index, highlight, word_span
from .terminal_style import fit_text, wrap_fragments

# The filter holds one line of at most this many characters.
MAX_FILTER = 256
# Rows of the list drawn when the screen has room for no more.
MIN_ROWS = 1
# Lines pinned under the filter, at most.
MAX_PINNED = 2
# The mark before the current row, as before the highlighted answer of an approval.
CURRENT = "❯"


@dataclass(frozen=True)
class Choice:
    """One row that can be chosen.

    ``label`` is shown and matched by the filter; ``value`` is what choosing the
    row returns. ``details`` are short words shown at the right, most important
    last: a narrow screen leaves out the first ones. ``group`` names the
    heading the row is listed under.
    """

    value: str
    label: str
    details: tuple[str, ...] = ()
    group: str = ""


def _shown(text: str) -> str:
    """Text from outside, such as a server's model names, as one safe line."""
    return sanitize(text, exact=True).replace("\n", " ").replace("\t", " ")


class Picker:
    """One list's rows, filter, cursor and status; see the module description.

    ``groups`` maps each group to its heading, in the order the groups are
    listed; headings are shown only when rows of more than one group exist.
    ``current`` is the value of the row the cursor starts on. ``typed`` is the
    text of the row that offers the typed filter itself when nothing matches,
    with ``{}`` where the typed text goes; None offers nothing. ``hint`` is shown
    in the empty filter, and ``noun`` names one row and several in the count.
    """

    def __init__(
        self,
        title: str,
        choices: Iterable[Choice] = (),
        *,
        groups: Mapping[str, str] | None = None,
        current: str | None = None,
        typed: str | None = None,
        hint: str = "type to narrow the list",
        noun: tuple[str, str] = ("choice", "choices"),
        shortcuts: Mapping[str, str] | None = None,
        numbered: bool = False,
        typed_hint: str | None = None,
    ):
        self.title = title
        # In a list that a single key chooses from (answers_on_key), a key chooses, and
        # Enter too, only by the stray-key rule of a question: one pressed as the list
        # opened, held or doubled, was meant for what came before. Set by
        # Terminal.choose, which also drops the keys typed before the list opened.
        self.guard: AnswerGuard | None = None
        self.numbered = numbered
        self.typed_hint = typed_hint
        # Parts listed below the rows while the filter is empty: a heading and lines
        # that cannot be chosen, such as which model each role uses.
        self.sections: list[tuple[str, list[str]]] = []
        # Row index to the digit that chooses it.
        self.numbers: dict[int, int] = {}
        # Rows above and below the ones drawn last time, for the key line.
        self.hidden = (0, 0)
        # True while some rows may still come, such as a server's list being asked
        # for (set_filling); Enter on the typed text then waits, as ``deferred``.
        self.filling = False
        self.deferred = False
        # At most two lines pinned under the filter, above the rows, that never
        # scroll away: what to do to see more rows, such as starting a server.
        self.pinned: list[str] = []
        # Single keys that choose a value at once while the filter is empty, such as
        # y and n for a question; other keys narrow the list as usual.
        self.shortcuts = dict(shortcuts or {})
        self.groups = dict(groups or {})
        self.current = current
        self.typed = typed
        self.hint = hint
        self.noun = noun
        self.text = ""
        # (role, text) lines shown below the filter: "muted" or "warning".
        self.status: list[tuple[str, str]] = []
        self.closed = False
        # Called once with the value chosen, or None, when the picker closes.
        self.on_close: Callable[[str | None], None] | None = None
        # Called after any change, so that the screen draws it.
        self.on_change: Callable[[], None] | None = None
        # When set, PgUp and PgDn call it with -1 or 1 instead of paging the list,
        # for example to scroll text shown above a short list.
        self.on_page: Callable[[int], None] | None = None
        self.choices: list[Choice] = []
        self.rows: list[tuple[str, object]] = []
        self.matches = 0
        self._label_cells = 0
        self.cursor: int | None = None
        self.top = 0
        # Rows of the list drawn last time, which PgUp and PgDn move by.
        self.page_size = 1
        self.set_choices(choices)

    # ------------------------------------------------------------------ state

    def set_choices(self, choices: Iterable[Choice]) -> None:
        """Replace the rows; the cursor stays on the same value when it is still listed.

        A value listed twice is kept once, where it is first listed.
        """
        kept, seen = [], set()
        for choice in choices:
            if choice.value in seen:
                continue
            seen.add(choice.value)
            kept.append(
                Choice(
                    choice.value,
                    _shown(choice.label),
                    tuple(_shown(detail) for detail in choice.details if detail),
                    choice.group,
                )
            )
        selected = self._selected()
        # New rows above the cursor's do not move it on the screen.
        offset = None if self.cursor is None else self.cursor - self.top
        self.choices = kept
        self._arrange(selected)
        if offset is not None and self.cursor is not None and self._selected() == selected:
            self.top = max(0, self.cursor - offset)

    def set_filling(self, filling: bool) -> None:
        """Say whether rows may still come. When they are all in, an Enter that
        waited for them chooses the cursor's row then."""
        if filling == self.filling:
            return
        self.filling = filling
        if not filling and self.deferred:
            self.deferred = False
            # A row that matches now is what the Enter was for; else the typed name.
            matches = [index for index, (kind, _) in enumerate(self.rows) if kind == "choice"]
            if matches and self.matches:
                self.cursor = matches[0]
            self.choose()
        self._changed()

    def _waits(self) -> bool:
        """Whether Enter waits: the typed text matches nothing yet, and rows may come."""
        if self.cursor is None or not self.filling or self.matches:
            return False
        return self.rows[self.cursor][0] == "typed"

    def set_pinned(self, lines: Iterable[str]) -> None:
        """Pin up to two lines under the filter; they stay in view above the rows."""
        pinned = [_shown(line) for line in lines][:MAX_PINNED]
        if pinned != self.pinned:
            self.pinned = pinned
            self._changed()

    def set_status(self, lines: Iterable[tuple[str, str]]) -> None:
        self.status = [(role, _shown(text)) for role, text in lines]
        self._changed()

    def set_sections(self, sections: Iterable[tuple[str, Iterable[str]]]) -> None:
        """Replace the parts listed below the rows; each is a heading and its lines."""
        self.sections = [
            (_shown(heading), [_shown(line) for line in lines]) for heading, lines in sections
        ]
        self._arrange(self._selected())

    def _selected(self):
        """The cursor's row as a key that survives a new arrangement; the row that
        only says a name can be typed gives way to the current row."""
        key = None if self.cursor is None else self._key(self.cursor)
        return None if key == ("hint", None) else key

    def _arrange(self, selected=None) -> None:
        """List the rows that match the filter, with headings, and place the cursor.

        The cursor goes to ``selected`` when it is listed; otherwise to the
        current row when the filter is empty, and to the first match when not.
        """
        needle = self.text.casefold()
        matches = [choice for choice in self.choices if needle in choice.label.casefold()]
        self.matches = len(matches)
        self._label_cells = max((get_cwidth(choice.label) for choice in matches), default=0)
        order = list(self.groups)
        order += [
            group for group in dict.fromkeys(c.group for c in self.choices) if group not in order
        ]
        headed = len({choice.group for choice in self.choices}) > 1
        rows: list[tuple[str, object]] = []
        for group in order:
            members = [choice for choice in matches if choice.group == group]
            if not members:
                continue
            if headed:
                rows.append(("heading", _shown(self.groups.get(group, group))))
            rows.extend(("choice", choice) for choice in members)
        if self.typed is not None and self.text.strip():
            if not matches or self.typed_hint is not None:
                rows.append(("typed", self.typed.format(_shown(self.text.strip()))))
        elif self.typed_hint is not None:
            rows.append(("hint", _shown(self.typed_hint)))
        if not self.text:
            for heading, lines in self.sections:
                rows.append(("heading", heading))
                rows.extend(("info", line) for line in lines)
        self.rows = rows
        self.numbers = {}
        if self.numbered and not self.text:
            choices = [index for index, (kind, _) in enumerate(rows) if kind == "choice"]
            self.numbers = {index: number for number, index in enumerate(choices[:9], 1)}
        self.cursor = None
        keys = [self._key(index) for index in range(len(rows))]
        wanted = [selected, ("choice", self.current) if not self.text else None]
        for key in wanted:
            if key is not None and key in keys:
                self.cursor = keys.index(key)
                break
        else:
            selectable = self._selectable()
            self.cursor = selectable[0] if selectable else None
        self._changed()

    def _key(self, index):
        kind, item = self.rows[index]
        if kind == "choice":
            return ("choice", item.value)
        return (kind, None) if kind in ("typed", "hint") else None

    def _selectable(self) -> list[int]:
        return [
            index for index, (kind, _) in enumerate(self.rows) if kind not in ("heading", "info")
        ]

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    # ------------------------------------------------------------------- keys

    def move(self, step: int) -> None:
        """Move ``step`` rows down (up when negative), wrapping at the ends."""
        selectable = self._selectable()
        if not selectable or self.cursor is None:
            return
        position = selectable.index(self.cursor)
        self.cursor = selectable[(position + step) % len(selectable)]
        self.deferred = False
        self._changed()

    def page(self, direction: int) -> None:
        """Move a page down (1) or up (-1), stopping at the first or last row."""
        if self.on_page is not None:
            self.on_page(direction)
            return
        selectable = self._selectable()
        if not selectable or self.cursor is None:
            return
        position = selectable.index(self.cursor) + direction * max(1, self.page_size - 1)
        self.cursor = selectable[max(0, min(len(selectable) - 1, position))]
        self.deferred = False
        self._changed()

    def first(self) -> None:
        selectable = self._selectable()
        if selectable:
            self.cursor, self.top, self.deferred = selectable[0], 0, False
            self._changed()

    def last(self) -> None:
        selectable = self._selectable()
        if selectable:
            self.cursor, self.deferred = selectable[-1], False
            self._changed()

    def type(self, text: str) -> None:
        """Add typed or pasted text to the filter: its first line, without control characters."""
        text = text.replace("\r", "\n").split("\n", 1)[0]
        text = "".join(char for char in text if char.isprintable())
        text = (self.text + text)[:MAX_FILTER]
        if text != self.text:
            self.text, self.top, self.deferred = text, 0, False
            self._arrange()

    def backspace(self) -> None:
        if self.text:
            self.text, self.top, self.deferred = self.text[:-1], 0, False
            self._arrange()

    @property
    def answers_on_key(self) -> bool:
        """Whether a single key chooses: a shortcut, or a digit of a numbered list."""
        return bool(self.shortcuts) or self.numbered

    def _may_choose(self) -> bool:
        return self.guard is None or self.guard.accept()

    def key(self, key: str) -> None:
        """One typed key: a shortcut's value while the filter is empty, else the filter."""
        if not self.text and (key in self.shortcuts or self.numbered and key in "123456789"):
            if not self._may_choose():
                return  # too soon to choose; not kept for later either
        if not self.text and key in self.shortcuts:
            self.close(self.shortcuts[key])
        elif self.numbered and not self.text and key in "123456789":
            # A digit chooses its row; a digit without a row does nothing.
            for index, number in self.numbers.items():
                if str(number) == key:
                    self.cursor = index
                    self.choose()
        else:
            self.type(key)

    def choose(self) -> None:
        """Close with the cursor's value; nothing happens when no row can be chosen,
        or on the row that only says a name can be typed. On the typed text while
        rows may still come and none matches, Enter waits until they are in."""
        if not self._may_choose():
            return
        if self._waits():
            self.deferred = True
            self._changed()
            return
        value = self.chosen()
        if value is not None:
            self.close(value)

    def cancel(self) -> None:
        self.close(None)

    def close(self, value: str | None) -> None:
        if self.closed:
            return
        self.closed = True
        if self.on_close is not None:
            self.on_close(value)

    def chosen(self) -> str | None:
        """The value Enter would choose now, or None."""
        if self.cursor is None:
            return None
        kind, item = self.rows[self.cursor]
        if kind == "hint":
            return None
        return self.text.strip() if kind == "typed" else item.value

    # ----------------------------------------------------------------- layout

    def _status_rows(self, width: int, *, wrap: bool = True) -> list[list[tuple[str, str]]]:
        """Each status line wrapped, or without ``wrap`` cut to one row."""
        rows = []
        for role, text in self.status:
            style = "class:notice" if role == "warning" else "class:muted"
            if wrap:
                rows += wrap_fragments([(style, "  " + text)], max(1, width - 2))
            else:
                rows.append([("", "  "), (style, fit_text(text, max(1, width - 4)))])
        return rows

    def height(self, width: int) -> int:
        """The rows the whole picker needs at ``width`` to show every row of its list."""
        rows = len(self.pinned) + len(self._status_rows(width))
        return 3 + rows + max(MIN_ROWS, len(self.rows))

    def render(self, width: int, height: int):
        """The picker's lines for ``width`` by ``height`` cells, and the cursor's place.

        The key line is always the last line and the filter is always shown; the
        title and status lines come next, and the list gets the rest, at least
        one row, scrolled so the cursor's row is in view.
        """
        inner = max(1, width - 4)
        filter_line, cursor_column = self._filter_line(inner)
        spare = max(0, height - 2 - MIN_ROWS)
        title = [self._title_line(inner)] if spare else []
        spare -= len(title)
        # The pinned lines come first after the filter, one row each.
        pinned = [
            [("", "  "), ("class:label", fit_text(line, max(1, inner)))]
            for line in self.pinned[:spare]
        ]
        spare -= len(pinned)
        # Status lines wrap while the list keeps three rows (or all it has), and
        # are cut to one row each otherwise.
        status = self._status_rows(width)
        if len(status) > spare - (min(3, len(self.rows)) - MIN_ROWS):
            status = self._status_rows(width, wrap=False)
        status = status[:spare]
        list_rows = max(MIN_ROWS, height - 2 - len(title) - len(pinned) - len(status))
        self.page_size = list_rows
        body = self._list_lines(inner, list_rows)
        keys = self._key_line(inner)
        lines = [*title, filter_line, *pinned, *status, *body, keys]
        return lines, Point(cursor_column, len(title))

    def render_menu(
        self, width: int, rows: int, keys: list[tuple[str, str]]
    ) -> list[list[tuple[str, str]]]:
        """Only the list, ``rows`` rows of it at most, and one line of ``keys``: the
        menu that drops down from the composer while a command is typed. The cursor
        may be None, when no row is highlighted yet."""
        inner = max(1, width - 4)
        body = self._list_lines(inner, max(MIN_ROWS, min(rows, len(self.rows))))
        return [*body, self._keys_with([keys, keys[-2:]], self._more(), inner)]

    def _more(self) -> str:
        above, below = self.hidden
        return " · ".join(
            part
            for part in (f"↑ {above} more" if above else "", f"↓ {below} more" if below else "")
            if part
        )

    def _title_line(self, inner: int) -> list[tuple[str, str]]:
        total = len(self.choices)
        count = (
            f"{self.matches} of {total}"
            if self.text
            else f"{total} {self.noun[0] if total == 1 else self.noun[1]}"
        )
        label = f" {fit_text(self.title, max(1, inner - 4))} "
        fill = inner - 2 - get_cwidth(label) - get_cwidth(count) - 1
        if fill < 2:
            fill, count = inner - 2 - get_cwidth(label), ""
        parts = [("class:rule", "  ──"), ("class:label", label), ("class:rule", "─" * max(0, fill))]
        if count:
            parts.append(("class:muted", " " + count))
        return parts

    def _filter_line(self, inner: int) -> tuple[list[tuple[str, str]], int]:
        # Not "❯", which marks the cursor's row: the two must differ without color.
        prompt = "Filter: "
        start = 2 + len(prompt)
        if not self.text:
            hint = fit_text(self.hint, max(0, inner - len(prompt) - 1))
            return [("", "  "), ("class:label", prompt), ("class:placeholder", hint)], start
        shown = fit_text(self.text, max(1, inner - len(prompt) - 1), keep_end=True)
        return [("", "  "), ("class:label", prompt), ("", shown)], start + get_cwidth(shown)

    def _list_lines(self, inner: int, count: int) -> list[list[tuple[str, str]]]:
        self.hidden = (0, 0)
        if not self.rows:
            empty = f'Nothing matches "{self.text}".' if self.text else "Nothing to choose yet."
            return [[("", "    "), ("class:muted", fit_text(empty, max(1, inner - 2)))]]
        # Keep the cursor's row in view, with the heading above the first row of a group.
        if self.cursor is not None:
            if self.cursor < self.top:
                self.top = self.cursor
            if self.cursor >= self.top + count:
                self.top = self.cursor - count + 1
            above = self.cursor - 1
            if (
                count > 1
                and self.top == self.cursor
                and above >= 0
                and self.rows[above][0] == "heading"
            ):
                self.top = above
            # On the last row that can be chosen, the lines below it come into view.
            if self.cursor == self._selectable()[-1]:
                self.top = max(self.top, min(self.cursor, len(self.rows) - count))
        self.top = max(0, min(self.top, len(self.rows) - count))
        end = min(len(self.rows), self.top + count)

        def rows(part):
            return sum(kind != "heading" for kind, _ in part)

        self.hidden = (rows(self.rows[: self.top]), rows(self.rows[end:]))
        return [
            self._row_line(index, inner)
            for index in range(self.top, min(len(self.rows), self.top + count))
        ]

    def _row_line(self, index: int, inner: int) -> list[tuple[str, str]]:
        kind, item = self.rows[index]
        if kind == "heading":
            # A thin rule follows the heading's text to the right edge.
            heading = fit_text(item, inner)
            rule = inner - get_cwidth(heading) - 1
            return [
                ("", "  "),
                ("class:picker-heading", heading),
                ("class:rule", " " + "─" * rule if rule >= 2 else ""),
            ]
        if kind == "info":
            return [("", "    "), ("class:muted", fit_text(item, max(1, inner - 2)))]
        selected = index == self.cursor
        marker = f"{CURRENT} " if selected else "  "
        if self.numbered:
            marker += f"{self.numbers[index]}. " if index in self.numbers else "   "
        room = max(1, inner - len(marker))
        if kind in ("typed", "hint"):
            label, details = item, []
        else:
            label, details = item.label, list(item.details)
        detail = ""
        # Details start in one column after the longest label, or end at the right edge.
        column = min(room, self._label_cells + 3)
        while details:
            detail = " · ".join(details)
            if get_cwidth(label) + 2 + get_cwidth(detail) <= room:
                break
            if len(details) == 1:
                # The most important word stays while the label keeps half the row.
                if room - 2 - get_cwidth(detail) < room // 2:
                    detail = ""
                break
            details.pop(0)
        else:
            detail = ""
        label = fit_text(label, room - (get_cwidth(detail) + 2 if detail else 0))
        start = get_cwidth(label)
        if detail:
            start = max(start + 2, min(column, room - get_cwidth(detail)))
        # The name in the text colour, its details dim in their column, on every row.
        style = "class:picker-current" if selected else ""
        if kind == "hint" and not selected:
            style = "class:muted"
        return [
            ("", "  "),
            (style, marker + label),
            ("", " " * (start - get_cwidth(label))),
            ("class:muted", detail),
            ("", " " * (room - start - get_cwidth(detail))),
        ]

    def _key_line(self, inner: int) -> list[tuple[str, str]]:
        page = "scroll" if self.on_page is not None else "page"
        more = self._more()
        if self.numbered:
            digits = [("1-9", "pick")] if self.numbers else []
            if self.deferred:
                enter = ("Enter", "chooses once the list is in")
            elif self._waits():
                enter = ("Enter", "waits: the list is still filling")
            else:
                enter = ("Enter", "choose")
            narrow = [("type", "to narrow")]
            sets = [
                [("↑↓", "move"), ("PgUp PgDn", page), enter, *digits, *narrow, ("Esc", "close")],
                [("↑↓", "move"), enter, *digits, *narrow, ("Esc", "close")],
                [("↑↓", "move"), enter, *digits, ("Esc", "close")],
                [("↑↓", "move"), enter, ("Esc", "close")],
                [enter, ("Esc", "close")],
            ]
            return self._keys_with(sets, more, inner)
        sets = [
            [
                ("↑↓", "move"),
                ("PgUp PgDn", page),
                ("Home End", "first, last"),
                ("Enter", "choose"),
                ("Esc", "close"),
            ],
            [("↑↓", "move"), ("PgUp PgDn", page), ("Enter", "choose"), ("Esc", "close")],
            [("↑↓", "move"), ("Enter", "choose"), ("Esc", "close")],
        ]
        return self._keys_with(sets, more, inner)

    @staticmethod
    def _keys_with(sets, more: str, inner: int) -> list[tuple[str, str]]:
        """The first set of keys that fits ``inner`` cells, with ``more`` at the right
        end when it fits too: the widest set with it, else the widest set without it."""
        for note in (more, ""):
            for keys in sets:
                parts = []
                for key, description in keys:
                    if parts:
                        parts.append(("class:rule", " · "))
                    parts += [("class:muted", key + " " + description)]
                used = sum(get_cwidth(text) for _, text in parts)
                gap = inner - used - get_cwidth(note)
                if note and gap >= 3:
                    return [("", "  "), *parts, ("", " " * gap), ("class:muted", note)]
                if not note and used <= inner:
                    return [("", "  "), *parts]
        text = "↑↓ Enter choose · Esc close"
        return [("", "  "), ("class:muted", fit_text(text, inner))]


# A field holds one line of at most this many characters.
MAX_FIELD = 4096


class Field:
    """One line typed in place of the composer, such as an address or a key.

    A ``secret`` field never draws its text: it shows one dot per character, and
    its text is dropped when it closes. Enter calls ``on_submit`` with the text
    without surrounding whitespace, or closes the field with it when there is no
    ``on_submit``; Enter on an empty field closes it without a value, as Esc and
    Ctrl-C do, unless ``allow_empty``: then the empty text is handled like any
    other, so Enter can skip an optional value. While ``busy``, for example during
    a check that ``on_submit`` started, typing and Enter do nothing and Esc still
    closes. ``enter`` names what Enter does in the key line. Like ``Picker`` it
    does no I/O.
    """

    def __init__(
        self,
        title: str,
        prompt: str,
        *,
        secret: bool = False,
        hint: str = "",
        allow_empty: bool = False,
    ):
        self.title = title
        self.prompt = prompt
        self.secret = secret
        self.hint = hint
        self.allow_empty = allow_empty
        self.enter = "continue"
        self.text = ""
        self.status: list[tuple[str, str]] = []
        self.busy = False
        self.closed = False
        self.on_close: Callable[[str | None], None] | None = None
        self.on_change: Callable[[], None] | None = None
        self.on_submit: Callable[[str], None] | None = None
        # Called after typing, Backspace or clearing changed the text.
        self.on_edit: Callable[[], None] | None = None

    def _changed(self, edited: bool = False) -> None:
        if edited and self.on_edit is not None:
            self.on_edit()
        if self.on_change is not None:
            self.on_change()

    def type(self, text: str) -> None:
        """Add typed or pasted text: its first line, without control characters."""
        if self.busy or self.closed:
            return
        text = text.replace("\r", "\n").split("\n", 1)[0]
        text = "".join(char for char in text if char.isprintable())
        text = (self.text + text)[:MAX_FIELD]
        if text != self.text:
            self.text = text
            self._changed(edited=True)

    def backspace(self) -> None:
        if not self.busy and not self.closed and self.text:
            self.text = self.text[:-1]
            self._changed(edited=True)

    def clear(self) -> None:
        if not self.closed and self.text:
            self.text = ""
            self._changed(edited=True)

    def move(self, _step: int) -> None:
        """The mouse wheel scrolls lists; a field has nothing to scroll."""

    def submit(self) -> None:
        if self.busy or self.closed:
            return
        text = self.text.strip()
        if not text and not self.allow_empty:
            self.close(None)
        elif self.on_submit is not None:
            self.on_submit(text)
        else:
            self.close(text)

    def cancel(self) -> None:
        self.close(None)

    def close(self, value: str | None) -> None:
        if self.closed:
            return
        self.closed, self.busy = True, False
        if self.secret:
            self.text = ""
        if self.on_close is not None:
            self.on_close(value)

    def set_status(self, lines: Iterable[tuple[str, str]], *, busy: bool | None = None) -> None:
        self.status = [(role, _shown(text)) for role, text in lines]
        if busy is not None:
            self.busy = busy
        self._changed()

    def _status_rows(self, width: int) -> list[list[tuple[str, str]]]:
        rows = []
        for role, text in self.status:
            style = "class:notice" if role == "warning" else "class:muted"
            rows += wrap_fragments([(style, "  " + text)], max(1, width - 2))
        return rows

    def height(self, width: int) -> int:
        return 3 + len(self._status_rows(width))

    def render(self, width: int, height: int):
        """The title, the input line, the status lines and the key line, as rows fit."""
        inner = max(1, width - 4)
        keys = [("Esc", "cancel")] if self.busy else [("Enter", self.enter), ("Esc", "cancel")]
        parts = []
        for key, description in keys:
            if parts:
                parts.append(("class:rule", " · "))
            parts += [("class:label", key), ("class:muted", " " + description)]
        key_line = [("", "  "), *parts]
        start = 2 + get_cwidth(self.prompt)
        room = max(1, inner - get_cwidth(self.prompt) - 1)
        if self.text:
            shown = "•" * len(self.text) if self.secret else self.text
            shown = fit_text(shown, room, keep_end=True)
            field = [("", "  "), ("class:label", self.prompt), ("", shown)]
            column = start + get_cwidth(shown)
        else:
            hint = fit_text(self.hint, room) if self.hint else ""
            field = [("", "  "), ("class:label", self.prompt), ("class:placeholder", hint)]
            column = start
        spare = max(0, height - 2)
        title = []
        if spare:
            label = f" {fit_text(self.title, max(1, inner - 4))} "
            fill = max(0, inner - 2 - get_cwidth(label))
            title = [[("class:rule", "  ──"), ("class:label", label), ("class:rule", "─" * fill)]]
        status = self._status_rows(width)[: max(0, spare - len(title))]
        return [*title, field, *status, key_line], Point(column, len(title))


def field_keys(field: Field) -> KeyBindings:
    """The field's keys; every other key is taken and does nothing, as in a picker."""
    keys = KeyBindings()
    keys.add("c-m")(lambda _event: field.submit())
    keys.add("escape")(lambda _event: field.cancel())
    keys.add("c-c")(lambda _event: field.cancel())
    keys.add("c-h")(lambda _event: field.backspace())
    keys.add("c-u")(lambda _event: field.clear())
    keys.add(Keys.BracketedPaste)(lambda event: field.type(event.data))

    @keys.add(Keys.Any)
    def typed(event):
        key = event.key_sequence[0].key
        if len(event.key_sequence) == 1 and not isinstance(key, Keys) and len(key) == 1:
            field.type(key)

    keys.add("c-q")(lambda _event: None)
    return keys


class PickerControl(UIControl):
    """Draws a ``Picker`` or a ``Field`` and owns every key while it has the focus.

    Its rows can be selected with the mouse, as terminal_select describes: a click
    never chooses a row, and the copy leaves out the margin, the "❯" mark and the
    padding between a row's label and its details.
    """

    def __init__(self, picker: Picker | Field):
        self.picker = picker
        self.keys = field_keys(picker) if isinstance(picker, Field) else picker_keys(picker)
        # The window drawing it; the rows drawn last, and their text.
        self.window = None
        self.lines: list = []
        self.texts: list[str] = []
        # What the mouse selected: (start, end) as (row, offset), end excluded.
        self.selected = None

    def is_focusable(self) -> bool:
        return True

    def get_key_bindings(self):
        return self.keys

    def preferred_height(self, width, max_available_height, wrap_lines, get_line_prefix):
        return self.picker.height(width)

    def create_content(self, width: int, height: int) -> UIContent:
        lines, cursor = self.picker.render(width, height)
        texts = ["".join(part[1] for part in line) for line in lines]
        if self.selected is not None and texts != self.texts:
            self.selected = None  # The rows changed under the selection.
        self.lines, self.texts = lines, texts
        if self.selected is not None:
            (first, low), (last, high) = self.selected
            lines = [
                highlight(
                    line,
                    low if row == first else 0,
                    high if row == last else len(texts[row]),
                )
                if first <= row <= last
                else line
                for row, line in enumerate(lines)
            ]
        return UIContent(
            get_line=lambda index: lines[index],
            line_count=len(lines),
            cursor_position=cursor,
            show_cursor=True,
        )

    def mouse_handler(self, mouse_event):
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self.picker.move(-1)
        elif mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self.picker.move(1)
        else:
            return NotImplemented
        return None

    # The mouse selection; see terminal_select. Positions are (row, offset).

    def position(self, x: int, y: int):
        if not self.lines:
            return None
        if y < 0:
            y, x = 0, 0
        elif y >= len(self.lines):
            y, x = len(self.lines) - 1, 1 << 30
        return y, cell_index(self.lines[y], max(0, x))

    def unit_at(self, position, unit: str):
        row, offset = position
        text = self.texts[row]
        if unit == "line":
            return (row, 0), (row, len(text))
        if unit == "word":
            start, end = word_span(text, offset)
            return (row, start), (row, end)
        return position, (row, min(offset + 1, len(text)))

    def select(self, start, end) -> None:
        if (start, end) != self.selected:
            self.selected = (start, end)
            get_app().invalidate()

    def clear_selection(self) -> None:
        if self.selected is not None:
            self.selected = None
            get_app().invalidate()

    def selected_text(self) -> str:
        if self.selected is None:
            return ""
        (first, low), (last, high) = self.selected
        rows = []
        for row in range(first, min(last, len(self.texts) - 1) + 1):
            text = self.texts[row]
            part = text[low if row == first else 0 : high if row == last else len(text)].strip()
            # The spaces that line details up in a column are two in the copy.
            rows.append(re.sub(" {3,}", "  ", part.removeprefix(f"{CURRENT} ")))
        return "\n".join(rows).strip("\n")


def picker_keys(picker: Picker) -> KeyBindings:
    """The picker's keys; every other key is taken and does nothing.

    Keys such as Tab, Shift-Tab, Ctrl-D or Ctrl-J must not reach the composer
    behind the picker, which does not have the focus while it is open.
    """
    keys = KeyBindings()
    keys.add("up")(lambda _event: picker.move(-1))
    keys.add("down")(lambda _event: picker.move(1))
    keys.add("pageup")(lambda _event: picker.page(-1))
    keys.add("pagedown")(lambda _event: picker.page(1))
    keys.add("home")(lambda _event: picker.first())
    keys.add("end")(lambda _event: picker.last())

    def read(event) -> None:
        if picker.guard is not None:
            keys_read(picker.guard, event)  # keys that came in together (AnswerGuard.read)

    keys.add("c-m")(lambda event: read(event) or picker.choose())
    keys.add("escape")(lambda _event: picker.cancel())
    keys.add("c-c")(lambda _event: picker.cancel())
    keys.add("c-h")(lambda _event: picker.backspace())
    keys.add(Keys.BracketedPaste)(lambda event: picker.type(event.data))

    @keys.add(Keys.Any)
    def typed(event):
        read(event)
        key = event.key_sequence[0].key
        if len(event.key_sequence) == 1 and not isinstance(key, Keys) and len(key) == 1:
            picker.key(key)

    # Quoted insert would send the next key to the composer's editor state.
    keys.add("c-q")(lambda _event: None)
    return keys
