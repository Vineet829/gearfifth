"""Changes drawn in the terminal as the app draws them.

The app is the spec: ``diff()`` and ``diffRow()`` in app/web/app.js and ``.diff`` in
app.css. A change is read with gearfifth.app.diffs (folds, "N unchanged lines", the
folded preview) and its code coloured with gearfifth.app.syntax, as the app's is.
Each row: a coloured edge on a changed row (the app's left border), the old and the
new line number in two dim columns, the sign, then the code; a soft band behind a
removed or an added row, and a stronger one behind the words that changed. A long
line wraps under the code. A header row names the file, its folder dim, a New or
Deleted mark and the counts: +N green, −M red, a count of nothing dim.

``draw`` gives the rows as text, each exactly ``width`` cells wide when colour is on,
so a step, the approval box (through prompt_toolkit's ANSI reader) and
/details changes draw the same rows. Without colour (NO_COLOR, TERM=dumb, a pipe)
the rows keep plain markers, - and +. The colours are the app's, for a dark
terminal or, when COLORFGBG says its background is light, for a light one; every
cell of a change has its own background and text colour, so it stays readable on
either. 256-colour codes, or 24-bit ones when COLORTERM says the terminal has them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import lru_cache

from prompt_toolkit.utils import get_cwidth

from .terminal_style import light_terminal

# A shortened preview of a change ends with this line (tools: the edit's summary).
SHORTENED = "[preview shortened"
# The rows a change shows at most where it cannot be opened further, as the app's file.
FIRST_ROWS = 80
# Code rows coloured, by kind; other rows are folds, notes and hunk gaps.
CODE = {"context", "added", "removed"}
CHANGED = {"added", "removed"}

# The app's colours (app.css), for a dark and a light terminal.
DARK = {
    "panel": "#1f1f22",
    "gap": "#26262a",
    "ink": "#ececee",
    "dim": "#9d9da5",
    "added": "#7fd8a3",
    "added-bg": "#172a20",
    "added-word": "#24513a",
    "removed": "#ff9f93",
    "removed-bg": "#311b1a",
    "removed-word": "#5f2a26",
    "keyword": "#c3a6ff",
    "string": "#8fd9aa",
    "number": "#f5b878",
    "comment": "#8e8e96",
    "function": "#8db8ff",
    "type": "#ffa395",
    "builtin": "#6fd3e3",
    "decorator": "#f5b878",
    "operator": "#b9b9bf",
    "variable": "#ececee",
}
LIGHT = {
    "panel": "#ffffff",
    "gap": "#f6f5f2",
    "ink": "#1d1c1a",
    "dim": "#6e6a63",
    "added": "#18794e",
    "added-bg": "#ecf7f0",
    "added-word": "#c3e8d1",
    "removed": "#b42b1c",
    "removed-bg": "#fdf0ee",
    "removed-word": "#f6cdc6",
    "keyword": "#6d28d9",
    "string": "#0f7a4a",
    "number": "#b45309",
    "comment": "#7a766e",
    "function": "#1d4ed8",
    "type": "#b42318",
    "builtin": "#0e7490",
    "decorator": "#9a3412",
    "operator": "#55524c",
    "variable": "#1d1c1a",
}


def colors() -> dict:
    return LIGHT if light_terminal() else DARK


def _mix(first: str, second: str, share: float) -> str:
    """``share`` of ``first`` and the rest of ``second``, as CSS color-mix does."""
    a = [int(first[i : i + 2], 16) for i in (1, 3, 5)]
    b = [int(second[i : i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x * share + y * (1 - share)):02x}" for x, y in zip(a, b))


@lru_cache(maxsize=512)
def _xterm(color: str) -> int:
    """The nearest of the 256 colours: the 6×6×6 cube or the gray ramp."""
    r, g, b = (int(color[i : i + 2], 16) for i in (1, 3, 5))
    steps = (0, 95, 135, 175, 215, 255)

    def near(value):
        return min(range(6), key=lambda index: abs(steps[index] - value))

    cube = (near(r), near(g), near(b))
    candidates = [(16 + 36 * cube[0] + 6 * cube[1] + cube[2], tuple(steps[i] for i in cube))]
    gray = max(0, min(23, round((r + g + b) / 3 - 8) // 10))
    candidates.append((232 + gray, (8 + 10 * gray,) * 3))
    return min(candidates, key=lambda item: sum((x - y) ** 2 for x, y in zip(item[1], (r, g, b))))[
        0
    ]


# The bands in 256 colours: the nearest colour of a soft tint is a gray, so each band
# keeps its hue with a colour of its own (as diff tools pick them for 256 colours).
BANDS = {
    "#172a20": 22,
    "#24513a": 28,
    "#311b1a": 52,
    "#5f2a26": 88,
    "#1f1f22": 234,
    "#26262a": 235,
    "#ecf7f0": 194,
    "#c3e8d1": 157,
    "#fdf0ee": 224,
    "#f6cdc6": 217,
    "#ffffff": 231,
    "#f6f5f2": 255,
}


def deep_color() -> bool:
    """Whether the terminal says it draws 24-bit colour."""
    return os.environ.get("COLORTERM", "").lower() in {"truecolor", "24bit"}


def _sgr(fg: str | None, bg: str | None, bold: bool = False, italic: bool = False) -> str:
    codes = ["0"]
    deep = deep_color()
    for color, ground in ((fg, 38), (bg, 48)):
        if color:
            if deep:
                codes.append(
                    f"{ground};2;" + ";".join(str(int(color[i : i + 2], 16)) for i in (1, 3, 5))
                )
            else:
                index = BANDS.get(color) if ground == 48 else None
                codes.append(f"{ground};5;{_xterm(color) if index is None else index}")
    if bold:
        codes.append("1")
    if italic:
        codes.append("3")
    return "\x1b[" + ";".join(codes) + "m"


Part = tuple[tuple, str]  # ((fg, bg, bold, italic), text)


def ansi(parts: list[Part]) -> str:
    """Parts as one line of terminal text, the colours reset after it."""
    if not parts:
        return ""
    return "".join(_sgr(*style) + text for style, text in parts) + "\x1b[0m"


def _cells(text: str) -> int:
    return len(text) if text.isascii() else get_cwidth(text)


# Reading -------------------------------------------------------------------------------


@lru_cache(maxsize=256)
def _language(path: str) -> str:
    from .app.syntax import language_for

    return language_for(path)


def _tokens(rows, language: str) -> list:
    """Each code row's text in (text, role) pieces, coloured as one block in order, as
    the app colours them (app.webstate.row_tokens); None for a row that is not code."""
    code = [row for row in rows if row.kind in CODE]
    if not language or not code:
        return [None] * len(rows)
    lines = _highlight("\n".join(row.text for row in code), language)
    pieces = iter(lines + [[]] * max(0, len(code) - len(lines)))
    return [next(pieces) if row.kind in CODE else None for row in rows]


@lru_cache(maxsize=32)
def _lexer(language: str):
    """A language's lexer, made once: making one reads Pygments' tables."""
    from .app.syntax import lexer_for

    return lexer_for(language)


def _highlight(code: str, language: str) -> list[list[tuple[str, str | None]]]:
    """Lines of (text, role), as gearfifth.app.syntax.highlight colours them, with the
    lexer kept between changes; plain past the app's bound on characters."""
    from .app.syntax import HIGHLIGHT_CHARACTERS, role

    lexer = _lexer(language) if len(code) <= HIGHLIGHT_CHARACTERS else None
    if lexer is None:
        return [[(line, None)] if line else [] for line in code.split("\n")]
    lines: list[list[tuple[str, str | None]]] = [[]]
    for kind, value in lexer.get_tokens(code):
        name = role(kind)
        for number, part in enumerate(value.split("\n")):
            if number:
                lines.append([])
            if part:
                lines[-1].append((part, name))
    return lines


@dataclass
class ChangeFile:
    """One file of a change, read for drawing: its rows (folds and the unchanged lines
    between changes in words), each code row's coloured pieces, and its counts."""

    path: str
    added: int = 0
    removed: int = 0
    new_file: bool = False
    deleted: bool = False
    rows: list = field(default_factory=list)
    tokens: list = field(default_factory=list)
    # Code lines in the whole change, and whether its preview was shortened.
    total: int = 0
    shortened: bool = False


def read_change(text: str, limit: int | None = FIRST_ROWS) -> list[ChangeFile]:
    """The files of a unified diff (an edit's summary, or the Changes view's diff)."""
    from .app.diffs import first_rows, fold, gaps, review_files

    files = []
    for item in review_files(text.replace("\t", "    ")):
        kept = [row for row in item.rows if not row.text.startswith(SHORTENED)]
        rows = gaps(fold(kept))
        if limit is not None:
            rows = first_rows(rows, limit)
        path = item.path or item.title
        files.append(
            ChangeFile(
                path,
                item.added,
                item.removed,
                item.new_file,
                item.deleted,
                rows,
                _tokens(rows, _language(path) if item.path else ""),
                sum(row.kind in CODE for row in kept),
                len(kept) < len(item.rows),
            )
        )
    return files


def preview(file: ChangeFile) -> tuple[int, int, int]:
    """The rows a folded change shows (rows[start:end]) and how many lines it leaves out:
    at most one unchanged line before the change, the change, one after when there is
    room, six rows in all, as the app's folded edit (app.diffs.preview)."""
    from .app.diffs import preview as app_preview

    return app_preview(file.rows, file.total)


def code_rows(file: ChangeFile, start: int, end: int) -> int:
    return sum(row.kind in CODE for row in file.rows[start:end])


# Drawing -------------------------------------------------------------------------------


def counts(added: int, removed: int, color: bool, ground: str | None = None) -> list[Part]:
    """ "+N −M": +N green and −M red, bold; a count of nothing dim (the app's counts)."""
    theme = colors()
    if not color:
        return [((None, None, False, False), f"+{added} −{removed}")]
    plus = (theme["added"] if added else theme["dim"], ground, bool(added), False)
    minus = (theme["removed"] if removed else theme["dim"], ground, bool(removed), False)
    return [(plus, f"+{added}"), ((None, ground, False, False), " "), (minus, f"−{removed}")]


def path_parts(path: str, room: int, color: bool, ground: str | None = None) -> list[Part]:
    """A path as the app's step row says it: its folder dim, then its name bold. A long
    folder loses whole folders from its start ("…/loaders/"), never part of the name."""
    theme = colors()
    folder, _, name = path.rpartition("/")
    folder = folder + "/" if folder else ""
    parts = folder.split("/")[:-1]
    drop = 0
    while folder and _cells(folder) + _cells(name) > room and drop < len(parts):
        drop += 1
        folder = "…/" + "".join(part + "/" for part in parts[drop:])
    if _cells(folder) + _cells(name) > room:
        from .terminal_style import fit_text

        folder, name = "", fit_text(name, max(1, room), keep_end=True)
    dim = (theme["dim"] if color else None, ground, False, False)
    bold = (theme["ink"] if color else None, ground, True, False)
    return ([(dim, folder)] if folder else []) + [(bold, name)]


def step_title(verb: str, file: ChangeFile, room: int, color: bool) -> str:
    """The step row of an edit, as the app's: "Edited src/parser.py +1 −1"."""
    tail = counts(file.added, file.removed, color)
    used = _cells(verb) + 2 + sum(_cells(text) for _, text in tail)
    parts = [((None, None, False, False), verb + " ")]
    parts += path_parts(file.path, max(1, room - used), color)
    parts += [((None, None, False, False), " "), *tail]
    return ansi(parts) if color else "".join(text for _, text in parts)


def _header(file: ChangeFile, width: int | None, color: bool) -> list[Part]:
    """The diff's header row: name, folder dim, New or Deleted, counts at the right."""
    theme = colors()
    ground = theme["panel"] if color else None
    marks: list[Part] = []
    if file.new_file:
        marks.append(((theme["added"] if color else None, ground, True, False), "New"))
    if file.deleted:
        marks.append(((theme["removed"] if color else None, ground, True, False), "Deleted"))
    right = []
    for mark in marks:
        right += [mark, ((None, ground, False, False), " " if color else " · ")]
    right += counts(file.added, file.removed, color, ground)
    if width is None:
        folder, _, name = file.path.rpartition("/")
        left = name + (f" {folder}/" if folder else "")
        return [((None, None, False, False), left + "  " + "".join(t for _, t in right))]
    inner = width - 2
    room = max(1, inner - sum(_cells(t) for _, t in right) - 2)
    folder, _, name = file.path.rpartition("/")
    # The app's header: the name first, then its folder, quiet.
    left = path_parts(name, room, color, ground)
    if folder:
        spare = room - sum(_cells(t) for _, t in left) - 1
        if spare > 3:
            shown = path_parts(folder + "/x", spare + 1, color, ground)[:-1]
            left += [((None, ground, False, False), " ")] + shown
    used = sum(_cells(t) for _, t in left) + sum(_cells(t) for _, t in right)
    pad = ((None, ground, False, False), " " * max(1, inner - used))
    edge = ((None, ground, False, False), " ")
    return [edge, *left, pad, *right, edge]


def _split(pieces: list[tuple[str, tuple]], width: int) -> list[list[tuple[str, tuple]]]:
    """Pieces of (text, style) cut into rows of at most ``width`` cells."""
    rows, row, used = [], [], 0
    for text, style in pieces:
        while text:
            room = width - used
            if room <= 0:
                rows.append(row)
                row, used = [], 0
                continue
            take, cells = 0, 0
            for character in text:
                size = get_cwidth(character) if not character.isascii() else 1
                if cells + size > room:
                    break
                take, cells = take + 1, cells + size
            if take == 0:
                rows.append(row)
                row, used = [], 0
                continue
            row.append((text[:take], style))
            used += cells
            text = text[take:]
    rows.append(row)
    return rows


def _code_pieces(file: ChangeFile, index: int, theme: dict, ground: str) -> list:
    """A code row's text as (text, style) pieces: syntax colours, the changed words on
    the stronger band, a removed line's plain text toward red as the app mixes it."""
    row = file.rows[index]
    ink = theme["ink"] if row.kind != "removed" else _mix(theme["ink"], theme["removed"], 0.8)
    word = {"added": theme["added-word"], "removed": theme["removed-word"]}.get(row.kind)
    pieces = file.tokens[index] or [(row.text, None)]
    result, at = [], 0
    for text, role in pieces:
        start = 0
        while start < len(text):
            absolute = at + start
            inside = next((mark for mark in row.marks if mark[0] <= absolute < mark[1]), None)
            later = [mark[0] for mark in row.marks if mark[0] > absolute]
            stop = inside[1] if inside else min(later, default=at + len(text))
            end = min(len(text), stop - at)
            fg = theme.get(role, ink) if role else ink
            italic = role == "comment"
            bg = word if inside and word else ground
            result.append((text[start:end], (fg, bg, False, italic)))
            start = end
        at += len(text)
    return result


def draw(
    file: ChangeFile,
    width: int | None,
    color: bool,
    *,
    start: int = 0,
    end: int | None = None,
    header: bool = False,
    more: str = "",
) -> list[str]:
    """The rows of ``file`` from ``start`` to ``end``, ``width`` cells wide (None: as
    long as each line is, for a pipe), with its header row first when ``header``, and
    ``more`` ("… +5 lines") as a last quiet row."""
    theme = colors()
    rows = file.rows[start:end]
    numbers = [max(row.old or 0, row.new or 0) for row in file.rows]
    digits = max(2, len(str(max(numbers, default=0))))
    gutter = 2 * digits + 5  # edge, old, space, new, space, sign, space
    lines = []
    if header:
        lines.append(_header(file, width, color))
    for offset, row in enumerate(rows):
        index = start + offset
        if row.kind == "hunk" and not row.text:
            continue  # the change starts at the file's first line: nothing to say
        if row.kind in {"hunk", "fold"}:
            lines.append(_quiet(row.text, digits, width, color, theme, gap="⋯"))
            continue
        if row.kind == "note":
            lines.append(_quiet(row.text.lstrip("\\ "), digits, width, color, theme, gap=""))
            continue
        old = "" if row.kind == "added" else row.old or ""
        new = "" if row.kind == "removed" else row.new or ""
        if not color:
            sign = {"added": "+", "removed": "-"}.get(row.kind, " ")
            text = f"{old:>{digits}} {new:>{digits}} {sign} {row.text}"
            lines.append([((None, None, False, False), text.rstrip() if width is None else text)])
            continue
        ground = {"added": theme["added-bg"], "removed": theme["removed-bg"]}.get(
            row.kind, theme["panel"]
        )
        edge_color = theme.get(row.kind) if row.kind in CHANGED else None
        edge = ((edge_color, ground, False, False), "▎" if edge_color else " ")
        number = (theme["dim"], ground, False, False)
        sign = {"added": "+", "removed": "−"}.get(row.kind, " ")
        mark = (theme.get(row.kind, theme["dim"]), ground, False, False)
        head = [edge, (number, f"{old:>{digits}} {new:>{digits}} "), (mark, sign + " ")]
        pieces = _code_pieces(file, index, theme, ground)
        code_width = max(8, (width or 10_000) - gutter)
        for number_of_row, chunk in enumerate(_split(pieces, code_width)):
            parts = head if number_of_row == 0 else [edge, (number, " " * (gutter - 1))]
            parts = parts + [(style, text) for text, style in chunk]
            if width is not None:
                used = gutter + sum(_cells(text) for text, _ in chunk)
                parts.append(((None, ground, False, False), " " * max(0, width - used)))
            lines.append(parts)
    if more:
        lines.append(_quiet(more, digits, width, color, theme, gap=""))
    return [ansi(parts) if color else "".join(text for _, text in parts) for parts in lines]


def _quiet(text: str, digits: int, width: int | None, color: bool, theme: dict, gap: str):
    """A quiet row in the code's columns: the unchanged lines between changes in words
    ("⋯ 39 unchanged lines"), a note, or what a folded change leaves out."""
    lead = f" {gap:>{2 * digits + 3}} " if gap else " " * (2 * digits + 5)
    if not color:
        # Plain rows have no edge column: the words start where the code does.
        return [((None, None, False, False), (lead[1:] + text).rstrip())]
    style = (theme["dim"], theme["gap"], False, False)
    cells = _cells(lead) + _cells(text)
    pad = " " * max(0, (width or cells) - cells)
    if width is not None and cells > width:
        from .terminal_style import fit_text

        text = fit_text(text, max(1, width - _cells(lead)))
        pad = ""
    return [(style, lead + text + pad)]
