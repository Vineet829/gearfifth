"""A reply's Markdown laid out for the full-screen terminal, one line at a time.

Text streams in pieces; each complete line is laid out once, and the line still
being written is shown with what it has so far (``partial``), so the reply appears
as it arrives. The model's text is kept as written in the session; this changes
only how the screen shows it: emphasis, inline code, links, headings, lists, block
quotes, rules, tables and code blocks, without their Markdown marks.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

from prompt_toolkit.formatted_text import ANSI, to_formatted_text
from prompt_toolkit.utils import get_cwidth

from .terminal_style import (
    Edge,
    EdgeRow,
    Shape,
    light_terminal,
    palette,
    styled,
    syntax_style,
)

# The reply's margin: the conversation's two cells, then two more under the bullet
# that starts each reply block (BULLET), so its text hangs after the bullet.
MARGIN = "    "
BULLET = "  ● "
# Cells the reply starts further in than the conversation's margin.
INDENT = len(MARGIN) - 2
# Inline styles, as SGR parameters.
STRONG, EMPHASIS, STRUCK, LINKED = "1", "3", "9", "4"
CODE = "38;5;180"
# Inline code on a light terminal, at 4.5:1 or more on white.
LIGHT_CODE = "38;5;94"
HEADINGS = {1: "title", 2: "title"}  # roles of palette()
BULLETS = "•◦▪"
# Bounded lexing context of a code block, as MarkdownStream keeps it.
CODE_CONTEXT = 8192

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})\s*([^\s`~]*)[^\n`]*$")
_HEADING = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
_RULE_LINE = re.compile(r" {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_QUOTE = re.compile(r" {0,3}>[ ]?")
_ITEM = re.compile(r"( {0,12})([-*+]|\d{1,9}[.)])(?:[ \t]+(.*))?$")
_TABLE_RULE = re.compile(r"\|?[ \t]*:?-+:?[ \t]*(?:\|[ \t]*:?-+:?[ \t]*)*\|?[ \t]*$")
_PUNCTUATION = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")


def expand_line(line: str, column: int = 0) -> str:
    """Tabs as spaces to the next stop of 4 cells, counted from the reply's margin;
    ``column`` is how many cells of the line come before ``line``."""
    if "\t" not in line:
        return line
    shown = []
    for char in line:
        if char == "\t":
            spaces = 4 - column % 4
            shown.append(" " * spaces)
            column += spaces
        else:
            shown.append(char)
            column += get_cwidth(char)
    return "".join(shown)


def _style(role: str) -> str:
    """The prompt_toolkit style that ``styled(…, role)`` becomes on the screen."""
    return to_formatted_text(ANSI(styled("x", role, True)))[0][0]


def _sgr(codes: list[str], text: str) -> str:
    return f"\x1b[{';'.join(codes)}m{text}\x1b[0m" if codes and text else text


def _punctuation(char: str) -> bool:
    return char in _PUNCTUATION or unicodedata.category(char).startswith("P")


# ------------------------------------------------------------------ inline text


@dataclass
class _Node:
    kind: str  # "text", "code", "delimiter"
    text: str
    styles: set = field(default_factory=set)
    char: str = ""
    count: int = 0
    opens: bool = False
    closes: bool = False


def _code_span(text: str, start: int) -> tuple[int, str] | None:
    """The end of a code span that starts with the backticks at ``start``, and its code."""
    run = len(text[start:]) - len(text[start:].lstrip("`"))
    end = start + run
    while True:
        found = text.find("`" * run, end)
        if found < 0:
            return None
        after = found + run
        if after < len(text) and text[after] == "`":
            end = after + len(text[after:]) - len(text[after:].lstrip("`"))
            continue
        code = text[start + run : found]
        if code.startswith(" ") and code.endswith(" ") and code.strip():
            code = code[1:-1]
        return after, code


def _link(text: str, start: int) -> tuple[int, str, str] | None:
    """The end, text and address of a link [text](address) at ``start``."""
    depth, index = 0, start
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                break
        index += 1
    else:
        return None
    if not text.startswith("(", index + 1):
        return None
    close = text.find(")", index + 2)
    address = text[index + 2 : close] if close >= 0 else ""
    if close < 0 or not address or " " in address.strip():
        return None
    return close + 1, text[start + 1 : index], address.strip().strip("<>")


def _lex(text: str, optimistic: bool) -> list[_Node]:
    nodes: list[_Node] = []
    plain = []

    def push_text():
        if plain:
            nodes.append(_Node("text", "".join(plain)))
            plain.clear()

    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text) and text[index + 1] in _PUNCTUATION:
            plain.append(text[index + 1])
            index += 2
            continue
        if char == "`":
            span = _code_span(text, index)
            if span is None and optimistic and text[index:].strip("`"):
                # Still being written: the rest is the code so far.
                run = len(text[index:]) - len(text[index:].lstrip("`"))
                span = len(text), text[index + run :]
            if span is not None:
                push_text()
                nodes.append(_Node("code", span[1]))
                index = span[0]
                continue
            run = len(text[index:]) - len(text[index:].lstrip("`"))
            plain.append(text[index : index + run])
            index += run
            continue
        if char == "<":
            close = text.find(">", index)
            inside = text[index + 1 : close] if close > 0 else ""
            if re.fullmatch(r"(?:https?|mailto):[^\s<>]+", inside):
                push_text()
                nodes.append(_Node("text", inside, {LINKED}))
                index = close + 1
                continue
        if char in "[!" and text.startswith("[", index + (char == "!")):
            found = _link(text, index + (char == "!"))
            if found is not None:
                push_text()
                end, label, address = found
                inner = _lex(label, optimistic=False)
                _emphasis(inner, optimistic=False)
                for node in inner:
                    node.styles.add(LINKED)
                nodes += inner
                if address != label:
                    nodes.append(_Node("text", f" ({address})", {"url"}))
                index = end
                continue
        if char in "*_~":
            run = len(text[index:]) - len(text[index:].lstrip(char))
            if optimistic and index + run == len(text):
                index += run  # It may open a span as the line goes on: not shown yet.
                continue
            if char == "~" and run != 2:
                plain.append(text[index : index + run])
                index += run
                continue
            before = text[index - 1] if index else " "
            after = text[index + run] if index + run < len(text) else " "
            left = not after.isspace() and (
                not _punctuation(after) or before.isspace() or _punctuation(before)
            )
            right = not before.isspace() and (
                not _punctuation(before) or after.isspace() or _punctuation(after)
            )
            if char == "_":
                opens = left and (not right or _punctuation(before))
                closes = right and (not left or _punctuation(after))
            else:
                opens, closes = left, right
            if opens or closes:
                push_text()
                nodes.append(_Node("delimiter", char * run, set(), char, run, opens, closes))
                index += run
                continue
            plain.append(text[index : index + run])
            index += run
            continue
        plain.append(char)
        index += 1
    push_text()
    return nodes


def _emphasis(nodes: list[_Node], optimistic: bool) -> None:
    """Match emphasis marks as CommonMark does, simplified: each closer takes the
    nearest opener of its character; what they enclose gets the style."""
    index = 0
    while index < len(nodes):
        closer = nodes[index]
        if closer.kind != "delimiter" or not closer.closes or not closer.count:
            index += 1
            continue
        opener_at = next(
            (
                i
                for i in range(index - 1, -1, -1)
                if nodes[i].kind == "delimiter"
                and nodes[i].char == closer.char
                and nodes[i].opens
                and nodes[i].count
            ),
            None,
        )
        if opener_at is None:
            index += 1
            continue
        opener = nodes[opener_at]
        used = 2 if opener.count >= 2 and closer.count >= 2 else 1
        style = STRUCK if closer.char == "~" else STRONG if used == 2 else EMPHASIS
        for node in nodes[opener_at + 1 : index]:
            node.styles.add(style)
            if node.kind == "delimiter":
                node.opens = node.closes = False  # Marks inside are text now.
        opener.count -= used
        closer.count -= used
        if not closer.count:
            index += 1
    if optimistic:
        # A mark still open while the line is written applies to the text after it.
        for at, node in enumerate(nodes):
            if node.kind == "delimiter" and node.opens and node.count:
                style = STRUCK if node.char == "~" else STRONG if node.count >= 2 else EMPHASIS
                for later in nodes[at + 1 :]:
                    later.styles.add(style)
                node.count = 0


def inline(text: str, base: str = "", *, optimistic: bool = False) -> tuple[str, str]:
    """``text`` with its inline Markdown shown as styles: (styled text, plain text).

    ``base`` is the SGR parameters of the whole text, as a heading's. With
    ``optimistic``, marks still open at the end, as in a line being written, are
    taken to close there.
    """
    nodes = _lex(text, optimistic)
    _emphasis(nodes, optimistic)
    shown, plain = [], []
    for node in nodes:
        value = node.text if node.kind != "delimiter" else node.char * node.count
        if not value:
            continue
        codes = [base] if base else []
        if node.kind == "code":
            codes.append(LIGHT_CODE if light_terminal() else CODE)
        for style in (STRONG, EMPHASIS, STRUCK, LINKED):
            if style in node.styles:
                codes.append(style)
        if "url" in node.styles:
            codes = [palette()["muted"]]
        shown.append(_sgr(codes, value))
        plain.append(value)
    return "".join(shown), "".join(plain)


# ------------------------------------------------------------------ blocks


@dataclass
class Item:
    """One stored line of the reply: ``text`` (styled, with the margin) shaped by
    ``shape``; or, with ``layout``, a line laid out again for each width (layout's
    ``columns`` is the width the line may use), as a code block's edge or a table
    row. ``blank`` is the empty line between paragraphs."""

    text: str = ""
    shape: Shape | None = None
    layout: object = None
    blank: bool = False


_QUOTE_STYLE = None
_PROSE = None


def _quote_lead(depth: int) -> Shape:
    global _QUOTE_STYLE
    if _QUOTE_STYLE is None:
        _QUOTE_STYLE = _style("rule")
    return Shape(lead=((_QUOTE_STYLE, MARGIN + "│ " * depth),))


def prose_shape(indent: int = 0) -> Shape:
    """A paragraph's rows start at its own indentation, after the margin."""
    return Shape(lead=(("", MARGIN + " " * indent),))


class Table:
    """The rows of one Markdown table, laid out for the width the screen gives."""

    def __init__(self, rows: list[str]):
        self.header = self._cells(rows[0])
        self.align = [
            "right"
            if cell.endswith(":") and not cell.startswith(":")
            else "center"
            if cell.startswith(":") and cell.endswith(":")
            else "left"
            for cell in self._cells(rows[1])
        ]
        self.body = [self._cells(row) for row in rows[2:]]
        count = max(len(self.header), *(len(row) for row in self.body), 1)
        self.align += ["left"] * (count - len(self.align))
        rendered = []
        for number, row in enumerate([self.header, *self.body]):
            cells = row + [""] * (count - len(row))
            rendered.append([inline(cell.strip(), STRONG if number == 0 else "") for cell in cells])
        self.rendered = rendered
        self.widths = [
            max(get_cwidth(row[column][1]) for row in rendered) for column in range(count)
        ]

    @staticmethod
    def _cells(row: str) -> list[str]:
        text = row.strip()
        text = text[1:] if text.startswith("|") else text
        text = text[:-1] if text.endswith("|") and not text.endswith("\\|") else text
        cells, current, index, ticks = [], [], 0, False
        while index < len(text):
            char = text[index]
            if char == "\\" and text[index + 1 : index + 2] == "|":
                current.append("\\|")
                index += 2
                continue
            if char == "`":
                ticks = not ticks
            if char == "|" and not ticks:
                cells.append("".join(current))
                current = []
            else:
                current.append(char)
            index += 1
        cells.append("".join(current))
        return [cell.replace("\\|", "|") for cell in cells]

    def fits(self, columns: int) -> bool:
        return sum(self.widths) + 2 * (len(self.widths) - 1) <= columns - 2 * len(MARGIN)

    def row(self, number: int, columns: int) -> str:
        """Row ``number`` (0 the header, 1 the rule under it, then the body) at ``columns``."""
        if number == 1:
            if not self.fits(columns):
                return MARGIN + styled(
                    "─" * max(1, min(40, columns - 2 - len(MARGIN))), "rule", True
                )
            return MARGIN + "  ".join(styled("─" * width, "rule", True) for width in self.widths)
        cells = self.rendered[0 if number == 0 else number - 1]
        if not self.fits(columns):
            # Too wide to line up: each row as its cells in order, wrapped as text.
            return MARGIN + styled(" │ ", "rule", True).join(text for text, _ in cells)
        shown = []
        for (text, plain), width, align in zip(cells, self.widths, self.align, strict=True):
            room = width - get_cwidth(plain)
            if align == "right":
                shown.append(" " * room + text)
            elif align == "center":
                shown.append(" " * (room // 2) + text + " " * (room - room // 2))
            else:
                shown.append(text + " " * room)
        return (MARGIN + "  ".join(shown)).rstrip()

    def rows(self) -> int:
        return 2 + len(self.body)


class ReplyMarkdown:
    """Lay out one reply's Markdown as stored lines (Item), a line at a time."""

    def __init__(self, columns):
        # The width the conversation gives prose, for a code block's first edge.
        self.columns = columns
        self.reset()

    def reset(self) -> None:
        self.line = ""
        self.fence = None  # (marker, lexer, context, top edge)
        self.table: list[str] = []
        self.blank = True  # Nothing shown yet, or a blank line last: no blank to add.
        # A code block or a table just ended: the text after it starts one line below.
        self.apart = False
        # The next line shown starts the reply block: it carries the bullet.
        self.bullet = True

    def _mark(self, item: Item, *, keep: bool = False) -> Item:
        """The item with the reply block's bullet in place of its margin when it is the
        block's first line; ``keep`` leaves the bullet for the line after, as for the
        line still being written."""
        if not self.bullet or item.blank:
            return item
        if not keep:
            self.bullet = False
        if not item.text.startswith(MARGIN):
            return item
        layout = item.layout
        if isinstance(layout, EdgeRow):
            layout.bullet = True
        elif layout is not None:
            inner = layout

            def layout(columns, inner=inner):
                text = inner(columns)
                return BULLET + text[len(MARGIN) :] if text.startswith(MARGIN) else text

            if hasattr(inner, "copy_text"):
                layout.copy_text = inner.copy_text
        return Item(BULLET + item.text[len(MARGIN) :], item.shape, layout, item.blank)

    def _marked(self, items: list[Item]) -> list[Item]:
        return [self._mark(item) for item in items]

    def _space(self) -> list[Item]:
        """One empty line before a block, unless one is there already."""
        if self.blank:
            return []
        self.blank = True
        return [Item(blank=True)]

    # -------------------------------------------------------------- streaming

    def feed(self, text: str) -> list[Item]:
        items = []
        for piece in text.splitlines(keepends=True):
            self.line += piece
            if self.line.endswith("\n"):
                line, self.line = self.line[:-1], ""
                items += self._complete(line.rstrip("\r"))
        if self.apart and self.line.strip() and self.fence is None:
            # The empty line goes first, so the line shown as it grows is in its place.
            self.apart = False
            items += self._space()
        return self._marked(items)

    def partial(self) -> Item | None:
        """The line being written, as far as it has come, or None while it must wait:
        a possible fence, a table row, or nothing yet."""
        line = self.line
        if not line:
            return None
        if self.fence is not None:
            marker = self.fence[0]
            if re.fullmatch(r" {0,3}" + re.escape(marker[0]) + r"*[ \t]*", line):
                return None
            return self._mark(self._code(line, commit=False), keep=True)
        stripped = line.lstrip(" ")
        if self.table or stripped.startswith("|"):
            return None
        if len(line) - len(stripped) <= 3 and stripped[:1] in ("`", "~", "#"):
            run = len(stripped) - len(stripped.lstrip(stripped[0]))
            # It may become a fence, or a heading's marks.
            if run == len(stripped) or stripped[0] != "#" and run >= 3:
                return None
        return self._mark(self._block(line, optimistic=True), keep=True)

    def break_line(self) -> list[Item]:
        """End the line being written here, as a newline would, so that other text can
        follow on a line of its own; the rest of the reply goes on below it."""
        if not self.line:
            return []
        line, self.line = self.line, ""
        return self._marked(self._complete(line))

    def flush(self) -> list[Item]:
        """The end of the reply: the last line, a table that ends it, and the bottom
        edge of a code block left open."""
        items = self.break_line() + self._marked(self._end_table())
        if self.fence is not None:
            items.append(self._close_fence())
        self.reset()
        return items

    # -------------------------------------------------------------- lines

    def _complete(self, line: str) -> list[Item]:
        if self.fence is not None:
            marker = self.fence[0]
            if re.fullmatch(
                r" {0,3}" + re.escape(marker[0]) + "{" + str(len(marker)) + r",}[ \t]*", line
            ):
                return [self._close_fence()]
            return [self._code(line, commit=True)]
        opening = _FENCE.fullmatch(line)
        if opening:
            items = self._end_table()
            items += self._open_fence(opening[1], opening[2])
            return items
        if line.lstrip(" ").startswith("|") and (self.table or "|" in line.strip()[1:]):
            self.table.append(line)  # Shown when the table ends, its columns lined up.
            return []
        items = self._end_table()
        if not line.strip():
            self.apart = False
            return items + self._space()
        if self.apart:
            self.apart = False
            items += self._space()
        self.blank = False
        items.append(self._block(line, optimistic=False))
        return items

    def _block(self, line: str, *, optimistic: bool) -> Item:
        line = expand_line(line)
        if _RULE_LINE.fullmatch(line) and not optimistic:
            return Item(
                text=MARGIN + styled("─" * 3, "rule", True),
                layout=lambda columns: (
                    MARGIN + styled("─" * max(1, columns - 2 - len(MARGIN)), "rule", True)
                ),
            )
        heading = _HEADING.fullmatch(line)
        if heading and (heading[2] or not optimistic):
            level = len(heading[1])
            base = palette()[HEADINGS[level]] if level in HEADINGS else STRONG
            if level > 2:
                base = STRONG
            text, _ = inline(heading[2] or "", base, optimistic=optimistic)
            return Item(MARGIN + text, prose_shape())
        quote = _QUOTE.match(line)
        if quote:
            depth, rest = 0, line
            while (found := _QUOTE.match(rest)) is not None:
                depth += 1
                rest = rest[found.end() :]
            text, _ = inline(rest, EMPHASIS, optimistic=optimistic)
            bar = styled("│ " * depth, "rule", True)
            return Item(MARGIN + bar + text, _quote_lead(depth))
        item = _ITEM.fullmatch(line)
        if item and (item[3] is not None or optimistic):
            indent = len(item[1])
            marker = item[2]
            if marker in "-*+":
                level = min(indent // 2, len(BULLETS) - 1)
                marker = styled(BULLETS[level], "muted", True)
                width = 1
            else:
                width = len(marker)
            text, _ = inline(item[3] or "", optimistic=optimistic)
            return Item(
                MARGIN + " " * indent + marker + " " + text, prose_shape(indent + width + 1)
            )
        indent = len(line) - len(line.lstrip(" "))
        text, _ = inline(line.strip(" "), optimistic=optimistic)
        return Item(MARGIN + " " * min(indent, 12) + text, prose_shape(min(indent, 12)))

    # -------------------------------------------------------------- tables

    def _end_table(self) -> list[Item]:
        rows, self.table = self.table, []
        if not rows:
            return []
        items = []
        if len(rows) >= 2 and _TABLE_RULE.fullmatch(rows[1].strip()) and "-" in rows[1]:
            items += self._space()
            self.apart = True
            table = Table(rows)
            for number in range(table.rows()):
                items.append(
                    Item(
                        text=table.row(number, self.columns()),
                        shape=Shape(wide=True, lead=(("", MARGIN + "  "),)),
                        layout=lambda columns, number=number: table.row(number, columns),
                    )
                )
        else:
            items += [self._block(row, optimistic=False) for row in rows]
        self.blank = False
        return items

    # -------------------------------------------------------------- code

    def _open_fence(self, marker: str, language: str) -> list[Item]:
        from pygments.lexers import TextLexer, get_lexer_by_name
        from pygments.util import ClassNotFound

        try:
            lexer = get_lexer_by_name(language[:64]) if language else TextLexer()
        except ClassNotFound:
            lexer = TextLexer()
        edge = Edge(self.columns() - INDENT, language)
        space = self._space()
        self.fence = (marker, lexer, [""], edge)
        self.blank = False
        return space + [
            Item(text=MARGIN + edge.at(self.columns() - INDENT), layout=EdgeRow(edge, INDENT))
        ]

    def _close_fence(self) -> Item:
        edge = self.fence[3]
        edge.end()
        self.fence = None
        self.blank, self.apart = False, True
        closing = Edge(self.columns() - INDENT, closing=True)
        return Item(
            text=MARGIN + closing.at(self.columns() - INDENT), layout=EdgeRow(closing, INDENT)
        )

    def _code(self, line: str, *, commit: bool) -> Item:
        from pygments import format as pygments_format
        from pygments.formatters import Terminal256Formatter

        _marker, lexer, context, edge = self.fence
        written, line = line, expand_line(line)
        prefix = context[0]
        offset = len(prefix)
        tokens = (
            (token, value[max(0, offset - index) :])
            for index, token, value in lexer.get_tokens_unprocessed(prefix + line + "\n")
            if index + len(value) > offset
        )
        shown = pygments_format(tokens, Terminal256Formatter(style=syntax_style()))
        shown = shown.rstrip("\n")
        if shown.endswith("\x1b[39m\n"):
            shown = shown[:-1]
        if commit:
            context[0] = (prefix + line + "\n")[-CODE_CONTEXT:]
            edge.code.append(written + "\n")
        bar = styled("│ ", "rule", True)
        return Item(MARGIN + bar + shown.replace("\n", ""), Shape(wide=True, lead=_code_lead()))


_CODE_LEAD = None


def _code_lead() -> tuple:
    global _CODE_LEAD
    if _CODE_LEAD is None:
        _CODE_LEAD = ((_style("rule"), MARGIN + "│ "),)
    return _CODE_LEAD
