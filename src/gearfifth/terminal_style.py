"""Terminal-only color and bounded streaming syntax; model context stays unchanged."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from functools import lru_cache
from typing import NamedTuple

from prompt_toolkit.utils import get_cwidth

from .modes import MODES

COLORS = {
    "accent": "38;5;75",
    "muted": "38;5;245",
    "rule": "38;5;239",
    "title": "1;38;5;153",
    "label": "1",
    "success": "38;5;114",
    "warning": "38;5;180",
    "error": "38;5;203",
    "tool": "38;5;110",
}
MODE_COLORS = {name: mode.color for name, mode in MODES.items()}
# The footer's Auto label and its notices: Auto asks least on this computer, so it
# stands out; Sandbox mode, whose sandbox holds its commands, does not.
AUTO_COLOR = "#d7ba7d"

# A light terminal's colours: each reads on white and on a near-white background,
# text at 4.5:1 or more and the quiet roles (DIM) at 3:1 or more; the dark palette
# above is unchanged. Without colour nothing changes.
LIGHT_COLORS = {
    "accent": "38;5;25",
    "muted": "38;5;241",
    "rule": "38;5;245",
    "title": "1;38;5;24",
    "label": "1",
    "success": "38;5;22",
    "warning": "38;5;94",
    "error": "38;5;124",
    "tool": "38;5;25",
}
LIGHT_MODE_COLORS = {"plan": "#1f5fa8", "build": "#0e7c6b", "tdd": "#8b3fa8", "docs": "#4d7a1f"}
LIGHT_AUTO_COLOR = "#8a5a00"


# The Activity panel's hues on the terminal's own background. The rule is quieter
# than secondary text. Each entry pairs its 24-bit colour with an xterm-256 cell.
PANEL_HUES = {
    False: {
        "rule": ("#526074", 240),
        "dim": ("#949eaf", 247),
        "accent": ("#7aa7ff", 111),
        "amber": ("#e3b55c", 179),
        "red": ("#f2827a", 210),
        "green": ("#8fd18a", 114),
    },
    True: {
        "rule": ("#a2a6ad", 248),
        "dim": ("#615d56", 241),
        "accent": ("#2457b8", 25),
        "amber": ("#8a5800", 94),
        "red": ("#b3261e", 124),
        "green": ("#2f7a1f", 22),
    },
}


def xterm_hex(index: int) -> str:
    """The colour of xterm-256 cell ``index``, so a 256-colour terminal draws that cell."""
    if index >= 232:
        value = 8 + 10 * (index - 232)
        return f"#{value:02x}{value:02x}{value:02x}"
    if index < 16:
        return "#000000" if index == 0 else "#ffffff"
    steps = (0, 95, 135, 175, 215, 255)
    index -= 16
    return "#" + "".join(f"{steps[part]:02x}" for part in (index // 36, index // 6 % 6, index % 6))


def true_color() -> bool:
    """Whether the terminal says it draws 24-bit colour (as the screen's colour depth)."""
    return os.environ.get("COLORTERM", "").lower() in ("truecolor", "24bit")


def panel_styles(light: bool, full: bool = True) -> dict:
    """The Activity panel's styles, from its hues: 24-bit, or the 256-colour cells.
    Bold only for the title and the state that needs you; no backgrounds."""
    hue = {
        name: (value if full else xterm_hex(cell))
        for name, (value, cell) in PANEL_HUES[light].items()
    }
    return {
        "panel-title": "bold",
        "panel-dim": hue["dim"],
        "panel-accent": hue["accent"],
        "panel-state": f"bold {hue['amber']}",
        "panel-amber": hue["amber"],
        "panel-failed": hue["red"],
        "panel-passed": hue["green"],
        "panel-rule": hue["rule"],
    }


# Lines that only draw shapes: the divider and the unfilled part of a plan bar.
DECORATIVE = frozenset({"panel-rule"})

# Roles and styles that are quiet on purpose: they need 3:1, not 4.5:1.
DIM = frozenset(
    {
        "muted",
        "rule",
        "hint",
        "placeholder",
        "picker-heading",
        "approval-frame",
        "approval-keys",
        "approval-muted",
        "approval-ask",
        "comment",
        "panel-dim",
    }
)


def light_terminal() -> bool:
    """Whether the terminal says its background is light: COLORFGBG ends with 7 or 9-15.
    The terminal's own colours and a change's colours (terminal_diff) both follow it."""
    last = os.environ.get("COLORFGBG", "").split(";")[-1]
    return last.isdigit() and (int(last) == 7 or 9 <= int(last) <= 15)


def palette() -> dict:
    """The SGR codes of the roles, for the terminal's background."""
    return LIGHT_COLORS if light_terminal() else COLORS


def user_band() -> str:
    """The band behind a message the person sent, on the full-screen view."""
    return "bg:#e8eef7" if light_terminal() else "bg:#1c2433"


def screen_styles(light: bool | None = None) -> dict:
    """The full-screen terminal's styles, for a dark or a light background."""
    if light is None:
        light = light_terminal()
    if not light:
        return {
            "bottom-toolbar": "",
            "composer": "#d6dde8",
            "prompt": "bold",
            "hint": "#808b9f",
            "hint-key": "#9eacc1",
            "muted": "#808b9f",
            "rule": "#455166",
            "label": "bold #d6dde8",
            "placeholder": "#808b9f",
            "completion-menu.completion": "bg:#222d3d #d6dde8",
            "completion-menu.completion.current": "bg:#334860 #ffffff",
            "completion-menu.meta.completion": "bg:#222d3d #9eacc1",
            "completion-menu.meta.completion.current": "bg:#334860 #d6dde8",
            **{f"mode-{mode}": f"bold {color}" for mode, color in MODE_COLORS.items()},
            **{
                f"selected-{mode}": f"bold bg:{color} #101820"
                for mode, color in MODE_COLORS.items()
            },
            "approval-ask": "#808b9f",
            "approval-auto": f"bold {AUTO_COLOR}",
            "approval-strict": "bold #e5867a",
            "context-full": AUTO_COLOR,
            "notice": AUTO_COLOR,
            "picker-current": "bold #ffffff",
            "picker-heading": "#808b9f",
            "approval-frame": "#455166",
            "approval-title": "bold #d6dde8",
            "approval-question": "bold #d6dde8",
            "approval-current": "bold #ffffff",
            "approval-answer": "#d6dde8",
            "approval-keys": "#808b9f",
            "approval-muted": "#808b9f",
            "approval-code": "#d6dde8",
            "approval-added": "#8fbf8f",
            "approval-removed": "#e5867a",
            "approval-danger": "bold #e5867a",
            "approval-calm": "#8fbf8f",
            "approval-neutral": "#9eacc1",
            "approval-notice": AUTO_COLOR,
            "timeline-violet": xterm_hex(177),
            "timeline-cyan": xterm_hex(80),
            "timeline-selected": "bg:#293445",
            **panel_styles(False, true_color()),
        }
    return {
        "bottom-toolbar": "",
        "composer": "#1d1c1a",
        "prompt": "bold",
        "hint": "#6e6a63",
        "hint-key": "#3f3c37",
        "muted": "#6e6a63",
        "rule": "#8f8a82",
        "label": "bold #1d1c1a",
        "placeholder": "#6e6a63",
        "completion-menu.completion": "bg:#eef1f6 #1d1c1a",
        "completion-menu.completion.current": "bg:#cfe0f6 #0b1220",
        "completion-menu.meta.completion": "bg:#eef1f6 #4a4741",
        "completion-menu.meta.completion.current": "bg:#cfe0f6 #1d1c1a",
        **{f"mode-{mode}": f"bold {color}" for mode, color in LIGHT_MODE_COLORS.items()},
        **{
            f"selected-{mode}": f"bold bg:{color} #ffffff"
            for mode, color in LIGHT_MODE_COLORS.items()
        },
        "approval-ask": "#6e6a63",
        "approval-auto": f"bold {LIGHT_AUTO_COLOR}",
        "approval-strict": "bold #b42b1c",
        "context-full": LIGHT_AUTO_COLOR,
        "notice": LIGHT_AUTO_COLOR,
        "picker-current": "bold #0a3d7a",
        "picker-heading": "#6e6a63",
        "approval-frame": "#8f8a82",
        "approval-title": "bold #1d1c1a",
        "approval-question": "bold #1d1c1a",
        "approval-current": "bold #0a3d7a",
        "approval-answer": "#2b3442",
        "approval-keys": "#6e6a63",
        "approval-muted": "#6e6a63",
        "approval-code": "#1d1c1a",
        "approval-added": "#18794e",
        "approval-removed": "#b42b1c",
        "approval-danger": "bold #b42b1c",
        "approval-calm": "#18794e",
        "approval-neutral": "#3d5a80",
        "approval-notice": LIGHT_AUTO_COLOR,
        "timeline-violet": xterm_hex(90),
        "timeline-cyan": xterm_hex(23),
        "timeline-selected": "bg:#e4e9ef",
        **panel_styles(True, true_color()),
    }


MODE_DESCRIPTIONS = {name: mode.label for name, mode in MODES.items()}
MODE_PLACEHOLDERS = {name: mode.placeholder for name, mode in MODES.items()}


class Shape(NamedTuple):
    """How the full-screen conversation lays out one stored line.

    A ``wide`` line, as code, a table or a command's output, may use the whole width;
    any other wraps at the window's width too. ``lead`` starts
    each of its continuation rows (wrap_fragments); ``band`` is a background style
    drawn behind its rows, to the measure, as behind a message the person sent.
    """

    wide: bool = False
    lead: tuple = ()
    band: str = ""


def terminal_columns(output) -> int:
    """The terminal's full width; 80 when the output is not a terminal."""
    try:
        columns = os.get_terminal_size(output.fileno()).columns
    except (OSError, ValueError, AttributeError):
        columns = 80
    return max(1, columns or 80)


# What gives the conversation's width while something stands beside it in the
# full-screen terminal (the activity panel); None: the conversation is as wide as the
# terminal. See conversation_columns.
_conversation_provider: Callable[[], int] | None = None


def set_conversation_columns(provider: Callable[[], int] | None) -> None:
    """Let ``provider()`` give the conversation's width from now on; None restores the
    terminal's width."""
    global _conversation_provider
    _conversation_provider = provider


def conversation_columns(output, terminal: Callable | None = None) -> int:
    """The columns the conversation's text may use: what the provider gives, else the
    terminal's width (``terminal(output)``, terminal_columns by default). The message
    box, the status line, pickers, the approval box and plain output keep the
    terminal's width."""
    provider = _conversation_provider
    if provider is not None:
        try:
            return max(1, int(provider()))
        except (TypeError, ValueError, OverflowError):
            pass  # A provider without a width yet: the terminal's width.
    return (terminal or terminal_columns)(output)


def wrap_fragments(
    fragments: list[tuple],
    width: int,
    *,
    hang: int = 2,
    starts: list[int] | None = None,
    lead: tuple = (),
    min_width: int = 8,
) -> list[list[tuple]]:
    """Split one logical line of (style, text) fragments into rows of at most `width` cells.

    A row breaks at the last space that fits, dropping that one space; a run of text
    without spaces, such as a long path, breaks after its last "/" that fits, and
    otherwise at the width. Continuation rows start with the line's own indentation
    plus `hang` spaces, at most half the width. Characters are never removed except
    the single space at a break, so every word of an approval stays visible; its exact
    spelling remains available through the approval's details. When `starts` is
    given, it receives the text offset where each row begins. ``lead``, (style, text)
    fragments of single-cell characters, takes the place of those spaces, as the bar
    of a quotation that each of its rows repeats; it is cut to at most half the width.
    Below `min_width` the caller handles wrapping. Fixed-width cells can request
    wrapping down to a single column.
    """
    lead_text = "".join(fragment[1] for fragment in lead)
    text = "".join(fragment[1] for fragment in fragments)
    simple = text.isascii()
    if (len(text) if simple else get_cwidth(text)) <= width or width < max(1, min_width):
        if starts is not None:
            starts.append(0)
        return [list(fragments)]
    if simple:
        cells = None
    else:
        cells = [0]
        for character in text:
            cells.append(cells[-1] + get_cwidth(character))

    def end_within(start: int, available: int) -> int:
        """The largest end such that text[start:end] fits in `available` cells."""
        if cells is None:
            return min(len(text), start + available)
        low, high = start, len(text)
        limit = cells[start] + available
        while low < high:
            middle = (low + high + 1) // 2
            if cells[middle] <= limit:
                low = middle
            else:
                high = middle - 1
        return low

    indent = len(text) - len(text.lstrip(" "))
    continuation = min(len(lead_text) if lead else indent + hang, width // 2)
    prefix = [("", " " * continuation)]
    if lead:
        prefix, room = [], continuation
        for fragment in lead:
            if room > 0 and fragment[1][:room]:
                prefix.append((fragment[0], fragment[1][:room]))
            room -= len(fragment[1])
    spans, start, first = [], 0, True
    while start < len(text):
        available = width if first else width - continuation
        end = end_within(start, available)
        if end >= len(text):
            spans.append((start, len(text), first))
            break
        floor = start + (indent if first else 0)
        cut = text.rfind(" ", floor + 1, end + 1)
        slash = text.rfind("/", floor + 1, end)
        # Fill a row with the start of a long path rather than leave it mostly empty.
        if cut > floor and not (slash > cut and cut - start < available // 2):
            spans.append((start, cut, first))
            start = cut + 1
        else:
            stop = slash + 1 if slash > floor else max(end, start + 1)
            spans.append((start, stop, first))
            start = stop
        first = False
    rows = []
    for row_start, row_end, is_first in spans:
        if starts is not None:
            starts.append(row_start)
        row, offset = ([] if is_first else list(prefix)), 0
        for fragment in fragments:
            style, value = fragment[0], fragment[1]
            low, high = max(row_start, offset), min(row_end, offset + len(value))
            if low < high:
                row.append((style, value[low - offset : high - offset]))
            offset += len(value)
        rows.append(row)
    return rows


def fit_text(text: str, width: int, *, keep_end: bool = False) -> str:
    """Fit plain, single-line text in terminal cells, preserving grapheme clusters."""
    if width <= 0:
        return ""
    if get_cwidth(text) <= width:
        return text
    import regex

    clusters = regex.findall(r"\X", text)
    kept, used = [], 1  # Reserve the ellipsis.
    for cluster in reversed(clusters) if keep_end else clusters:
        cells = get_cwidth(cluster)
        if used + cells > width:
            break
        kept.append(cluster)
        used += cells
    return "…" + "".join(reversed(kept)) if keep_end else "".join(kept) + "…"


def fit_parts(parts: list[tuple[str, str]], width: int) -> list[tuple[str, str]]:
    """Fit styled single-line parts in ``width`` cells, cutting the first that overflows."""
    result, used = [], 0
    for index, (style, text) in enumerate(parts):
        cells = get_cwidth(text)
        rest = sum(get_cwidth(later) for _, later in parts[index + 1 :])
        if used + cells + rest <= width:
            return result + parts[index:]
        if used + cells >= width:
            result.append((style, fit_text(text, width - used)))
            return result
        result.append((style, text))
        used += cells
    return result


def align_right(left: list[tuple[str, str]], right: list[tuple[str, str]], width: int):
    """Append a right-aligned secondary label only when it fits beside the primary one."""
    occupied = sum(get_cwidth(text) for _, text in left + right)
    return left + [("", " " * (width - occupied))] + right if occupied < width else left


def shortcut_hints(shortcuts: list[tuple[str, str]]) -> list[tuple[str, str]]:
    """Give keys more contrast than their descriptions in either terminal renderer."""
    parts = []
    for key, description in shortcuts:
        if parts:
            parts.append(("rule", " · "))
        parts.extend([("label", key), ("muted", " " + description)])
    return parts


def clock(ms: int) -> str:
    """m:ss, or h:mm:ss from an hour."""
    seconds = max(0, int(ms)) // 1000
    hours, rest = divmod(seconds, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02}:{seconds:02}" if hours else f"{minutes}:{seconds:02}"


def took(ms: int) -> str:
    """5s under a minute, else m:ss."""
    seconds = max(0, int(ms)) // 1000
    return f"{seconds}s" if seconds < 60 else clock(ms)


def loading_frames(encoding: str | None = None) -> tuple[str, ...]:
    """A pulse moves across three fixed dots, then rests for a beat."""
    dots = "·∙•"
    try:
        dots.encode(encoding or "utf-8")
        if all(get_cwidth(dot) == 1 for dot in dots):
            return ("•∙·", "∙•∙", "·∙•", "··∙", "···", "∙··")
    except (LookupError, UnicodeEncodeError):
        pass
    return ("o..", ".o.", "..o", "...")


def color_enabled(output) -> bool:
    return bool(
        output.isatty() and "NO_COLOR" not in os.environ and os.environ.get("TERM") != "dumb"
    )


def styled(text: str, role: str, enabled: bool) -> str:
    return f"\x1b[{palette()[role]}m{text}\x1b[0m" if enabled and text else text


def syntax_colors(light: bool) -> dict:
    """Code's colours in replies, by kind; the light ones are the app's light theme's."""
    if not light:
        return {
            "comment": "#6a9955",
            "keyword": "#569cd6",
            "namespace": "#c586c0",
            "function": "#dcdcaa",
            "class": "#4ec9b0",
            "builtin": "#4ec9b0",
            "decorator": "#dcdcaa",
            "string": "#ce9178",
            "backtick": "#d7ba7d",
            "number": "#b5cea8",
            "word": "#569cd6",
            "heading": "bold #569cd6",
            "subheading": "bold #4ec9b0",
            "inserted": "#6a9955",
            "deleted": "#f48771",
        }
    return {
        "comment": "#7a766e",
        "keyword": "#6d28d9",
        "namespace": "#6d28d9",
        "function": "#1d4ed8",
        "class": "#b42318",
        "builtin": "#0e7490",
        "decorator": "#9a3412",
        "string": "#0f7a4a",
        "backtick": "#8a5a00",
        "number": "#9a4a07",
        "word": "#6d28d9",
        "heading": "bold #1d4ed8",
        "subheading": "bold #0e7490",
        "inserted": "#18794e",
        "deleted": "#b42b1c",
    }


def syntax_style(light: bool | None = None):
    """The Pygments style of code in replies, for the terminal's background."""
    return _syntax_style(light_terminal() if light is None else light)


@lru_cache(maxsize=2)
def _syntax_style(light: bool):
    # Load syntax machinery only for colored terminals, not JSON or redirected runs.
    from pygments.style import Style
    from pygments.token import Comment, Generic, Keyword, Name, Number, Operator, String, Token

    colors = syntax_colors(light)

    class GearFifthStyle(Style):
        default_style = ""
        styles = {
            Token: "",
            Comment: colors["comment"],
            Keyword: colors["keyword"],
            Keyword.Namespace: colors["namespace"],
            Name.Function: colors["function"],
            Name.Class: colors["class"],
            Name.Builtin: colors["builtin"],
            Name.Decorator: colors["decorator"],
            String: colors["string"],
            String.Backtick: colors["backtick"],
            Number: colors["number"],
            Operator.Word: colors["word"],
            Generic.Heading: colors["heading"],
            Generic.Subheading: colors["subheading"],
            Generic.Strong: "bold",
            Generic.Emph: "italic",
            Generic.Inserted: colors["inserted"],
            Generic.Deleted: colors["deleted"],
        }

    return GearFifthStyle


class MarkdownStream:
    """Render deltas immediately, retaining at most 16K characters of lexer context.

    Already printed text is never redrawn. An incomplete token can acquire its final
    color on subsequent chunks. Very long code blocks lose older lexical context,
    but never their displayed text. No language guessing, file reads or model calls.
    """

    MAX_CONTEXT = 8192
    FENCE = re.compile(r" {0,3}(`{3,}|~{3,})([^\s`~]*)[^\n]*\n$")

    def __init__(self):
        from pygments.formatters import Terminal256Formatter
        from pygments.lexers import MarkdownLexer

        self.formatter = Terminal256Formatter(style=syntax_style())
        self.markdown = MarkdownLexer()
        self.lexer = None
        self.fence = ""
        self.line = ""
        self.context = ""

    @property
    def retained_characters(self) -> int:
        return len(self.line) + len(self.context)

    def reset(self):
        self.lexer, self.fence, self.line, self.context = None, "", "", ""

    def render(self, text: str) -> str:
        from pygments import format
        from pygments.lexers import TextLexer, get_lexer_by_name
        from pygments.util import ClassNotFound

        rendered = []
        for line in text.splitlines(keepends=True):
            for start in range(0, len(line), self.MAX_CONTEXT):
                piece = line[start : start + self.MAX_CONTEXT]
                prefix = self.context if self.lexer is not None else self.line
                lexer = self.lexer or self.markdown
                offset = len(prefix)
                tokens = (
                    (token, value[max(0, offset - index) :])
                    for index, token, value in lexer.get_tokens_unprocessed(prefix + piece)
                    if index + len(value) > offset
                )
                rendered.append(format(tokens, self.formatter))
                self.line = (self.line + piece)[-self.MAX_CONTEXT :]
                if self.lexer is not None:
                    self.context = (self.context + piece)[-self.MAX_CONTEXT :]
                if piece.endswith("\n"):
                    if self.fence:
                        closing = re.fullmatch(
                            r" {0,3}(?:"
                            + re.escape(self.fence[0])
                            + r"){"
                            + str(len(self.fence))
                            + r",}[ \t]*\n",
                            self.line,
                        )
                        if closing:
                            self.reset()
                    elif match := self.FENCE.fullmatch(self.line):
                        self.fence = match[1]
                        try:
                            self.lexer = get_lexer_by_name(match[2][:64])
                        except ClassNotFound:
                            self.lexer = TextLexer()
                        self.context = ""
                    self.line = ""
        return "".join(rendered)


def _edge_text(columns: int, language: str, closing: bool) -> str:
    width = max(1, columns - 4)
    label = fit_text(f"─ {language or 'text'} ", max(1, width - 1)) if not closing else ""
    return (
        styled("╰" if closing else "╭", "rule", True)
        + styled(label, "muted", True)
        + styled("─" * max(0, width - get_cwidth(label) - 1), "rule", True)
    )


class Edge(str):
    """A code block's top or bottom edge and its newline, drawn for ``columns``.

    ``at`` draws the edge again for another width, without the newline, so the
    full-screen view can redraw it after a resize. A top edge collects its block's
    code as written (``code``); once the block has ended, ``text`` is that code.
    """

    def __new__(cls, columns: int, language: str = "", *, closing: bool = False):
        edge = super().__new__(cls, _edge_text(columns, language, closing) + "\n")
        edge.language, edge.closing = language, closing
        edge.code, edge.text = [], None
        return edge

    def at(self, columns: int) -> str:
        return _edge_text(columns, self.language, self.closing)

    def end(self) -> None:
        """The block has ended: its code is complete."""
        if self.text is None:
            self.text = "".join(self.code).removesuffix("\n")
            self.code = []


class EdgeRow:
    """A code block's edge as a row the full-screen view lays out for each width.

    ``copy_text()`` gives a finished block's code, for the "copy" at the right end
    of its top edge, and None while the block is still coming or for a bottom edge.
    """

    def __init__(self, edge: Edge, indent: int = 0):
        self.edge = edge
        # Cells the edge starts further in than the margin, as in a reply after its bullet.
        self.indent = indent
        # Whether the edge starts a reply block, so the bullet goes before it.
        self.bullet = False

    def __call__(self, columns: int) -> str:
        lead = "● ".ljust(self.indent) if self.bullet and self.indent >= 2 else " " * self.indent
        return "  " + lead + self.edge.at(columns - self.indent)

    def copy_text(self) -> str | None:
        return None if self.edge.closing else self.edge.text or None


class TranscriptMarkdown:
    """Add heading and code-block layout with at most 160 characters of lookahead.

    Normal text streams immediately. Only a possible heading/fence prefix is held
    briefly; raw model text remains in the session, independent of this display.
    """

    PREFIX_LIMIT = 160

    def __init__(self, columns):
        self.source = MarkdownStream()
        self.columns = columns
        self.pending = ""
        self.line_started = False
        self.framed = False
        # The top edge of the code block being shown, which collects its code.
        self.opened = None

    def _ended(self):
        if self.opened is not None:
            self.opened.end()
            self.opened = None

    def reset(self):
        self.source.reset()
        self._ended()  # A reply that stops inside a block ends the block.
        self.pending, self.line_started, self.framed = "", False, False

    def _edge(self, language: str = "", *, closing: bool = False) -> str:
        return Edge(self.columns(), language, closing=closing)

    def _prefix_possible(self, text: str) -> bool:
        value = text.lstrip(" ")
        if len(text) - len(value) > 3:
            return False
        if self.source.fence:
            marker = re.escape(self.source.fence[0])
            return bool(re.fullmatch(marker + r"*[ \t]*\n?", value))
        return not value or bool(
            re.fullmatch(r"#{1,6}", value)
            or re.fullmatch(r"`{1,2}|~{1,2}|`{3,}[^`\n]*\n?|~{3,}[^~\n]*\n?", value)
        )

    def render(self, text: str) -> str:
        return "".join(self.render_parts(text))

    def render_parts(self, text: str) -> list[str]:
        """Rendered text in pieces; a code block's edges are pieces of their own (Edge)."""
        rendered = []
        for piece in text.splitlines(keepends=True):
            if not self.line_started:
                self.pending += piece
                value = self.pending
                heading = re.match(r" {0,3}#{1,6}[ \t]+", value) if not self.source.fence else None
                if heading:
                    self.source.render(value[: heading.end()])
                    self.pending = value[heading.end() :]
                elif value.endswith("\n"):
                    fence = self.source.fence
                    opening = MarkdownStream.FENCE.fullmatch(value) if not fence else None
                    closing = fence and re.fullmatch(
                        r" {0,3}" + re.escape(fence[0]) + r"{" + str(len(fence)) + r",}[ \t]*\n",
                        value,
                    )
                    if opening or closing:
                        raw = self.source.render(value)
                        if opening:
                            self.framed = True
                            self.opened = self._edge(opening[2])
                            rendered.append(self.opened)
                        elif self.framed:
                            self._ended()
                            rendered.append(self._edge(closing=True))
                            self.framed = False
                        else:
                            rendered.append(raw)
                        self.pending = ""
                        continue
                elif len(value) <= self.PREFIX_LIMIT and self._prefix_possible(value):
                    continue
                if self.framed:
                    rendered.append(styled("│ ", "rule", True))
                piece, self.pending = self.pending, ""
            if self.framed and self.opened is not None:
                self.opened.code.append(piece)
            rendered.append(self.source.render(piece))
            self.line_started = not piece.endswith("\n")
        return rendered

    def flush(self) -> str:
        pending, self.pending = self.pending, ""
        if not pending:
            return ""
        fence = self.source.fence
        if (
            self.framed
            and fence
            and re.fullmatch(
                r" {0,3}" + re.escape(fence[0]) + r"{" + str(len(fence)) + r",}[ \t]*", pending
            )
        ):
            self.source.render(pending + "\n")
            self.framed = False
            self._ended()
            return self._edge(closing=True)
        if self.framed and self.opened is not None:
            self.opened.code.append(pending)
        # An unfinished fence is literal text; cancellation cannot silently lose it.
        return (styled("│ ", "rule", True) if self.framed else "") + self.source.render(pending)
