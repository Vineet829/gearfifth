"""Readable text from an HTML page, using only the standard library.

The text keeps the title, headings, paragraphs, lists, tables, links with their
targets and code blocks, in a Markdown-like form. Scripts, styles, form
controls, hidden elements and site furniture (navigation, and headers, footers
and sidebars outside a <main> or <article>) are left out. When the page has a
<main> element, only its content is kept.

This is not a browser: no script runs, no style is applied and no other
resource is loaded. As in a browser without scripts, the content of a
<noscript> element is page text.

The page is read as HTML's tokenizer reads it, the same way on every Python
release Gear Fifth supports. Python's html.parser reads tags, attribute values,
comments, unfinished constructs and the content of script, style, title and
the other raw-text elements differently from one patch release to the next:
3.12.12, 3.13.6 and 3.14.0 changed most of these, 3.12.13, 3.13.10 and 3.14.1
added raw-text elements, and 3.13.4 changed how attribute values are decoded,
which no 3.12 release did. So the parser only finds the text and the "<" of
each construct here; this module reads every construct itself: tags and their
attributes, comments, the states of a script's text after "<!--", raw text,
and SVG and MathML, where "/>" closes an element and "<![CDATA[" starts text.
Of HTML's tree rules, it follows those that decide which text a page shows:
the first <base href> applies to every link, "/>" closes only void elements,
an HTML element such as <p> ends SVG and MathML, and an end tag ends the
elements left open inside the element it ends, as HTML's stack of open
elements and its rules for end tags decide (also in SVG and MathML). Of the
elements a start tag ends without an end tag, such as a <p> before a <div>,
none is followed; they end with the element they are in. Text is decoded by
the standard library (html.unescape), which drops a numeric reference to a control
character or noncharacter that HTML keeps; no browser shows those characters.
Link targets are resolved by urls.resolve, as the URL Standard does. Where the
page ends inside a construct (a tag, a comment, or a script or style without
its end tag), the text stops before it, and the result says that the rest of
the page is not included (cut "malformed").

Bounds: the work for each parser event is constant or proportional to the text
it adds, so conversion time grows in proportion to the page. The text held is
counted as it is produced and conversion stops once it passes max_characters;
it also stops when should_stop returns true, which is asked every CHECK_EVERY
parser events. A tag is read to its end as one event, however long it is; of a
start tag longer than max_tag_characters, only the attributes this module uses
(href, hidden, aria-hidden, style, role and encoding) are kept past that point,
so a tag holds at most about max_tag_characters / 2 attributes, and nothing
else for each one. Each open element costs one entry; finding the element an
end tag ends takes constant time, and ending the elements left open inside it
one step for each, which each element takes once. Comments, declarations and
processing instructions cost one copy of their text. A page in which "<base"
appears is read once more first, up to its first <base href> (all of it when it
has none), to find that element.
"""

from __future__ import annotations

import io
import re
from bisect import bisect_left
from collections.abc import Callable
from html import unescape
from html.entities import html5 as ENTITIES
from html.parser import HTMLParser
from typing import NamedTuple

from .urls import clean, resolve

# Elements whose content is never page text, or is site navigation.
NOT_TEXT = frozenset(
    {
        "script",
        "style",
        "template",
        "svg",
        "math",
        "canvas",
        "iframe",
        "object",
        "button",
        "select",
        "textarea",
        "dialog",
        "nav",
        # Raw text that a browser does not show: what it would show without
        # embedded objects or frames.
        "noembed",
        "noframes",
    }
)
# Site furniture when it lies outside <main> and <article>.
FURNITURE = frozenset({"header", "footer", "aside"})
FURNITURE_ROLES = frozenset({"navigation", "banner", "contentinfo", "search", "menu", "menubar"})
VOID = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
# Blocks set apart by a blank line, and blocks that start a new line.
PARAGRAPHS = frozenset(
    {
        "p",
        "dl",
        "table",
        "blockquote",
        "figure",
        "section",
        "article",
        "main",
        "header",
        "footer",
        "aside",
        "details",
        "address",
        "hr",
    }
)
LINES = frozenset(
    {"div", "li", "tr", "br", "dt", "dd", "summary", "figcaption", "caption", "label", "legend"}
)
HEADINGS = {f"h{level}": level for level in range(1, 7)}
SPACE = re.compile(r"\s+")
MAX_TITLE_CHARACTERS = 1000
MAX_TEXT_CHARACTERS = 5 * 1024 * 1024  # the converted text, title included
MAX_LIST_INDENT = 8  # deeper lists are indented as this level
MAX_TARGET_CHARACTERS = 2048  # a longer link target is left out; the link keeps its text
CHECK_EVERY = 256  # parser events between calls of should_stop
LINK_SCHEMES = frozenset({"http", "https", "mailto"})
# Of a start tag longer than this, only the attributes this module uses are
# kept past that point, so a tag holds at most about this many attributes.
MAX_TAG_CHARACTERS = 16 * 1024
USED_ATTRIBUTES = frozenset({"href", "hidden", "aria-hidden", "style", "role", "encoding"})
USED_NAME = re.compile(r"href|hidden|style|role|encoding", re.IGNORECASE | re.ASCII)
# Elements whose content HTML reads as text up to the element's own end tag, not
# as markup: raw text, and for title and textarea text with character references
# decoded. Plaintext has no end: the rest of the page is its text.
RAW_TEXT = frozenset({"script", "style", "xmp", "iframe", "noembed", "noframes"})
ESCAPABLE_RAW_TEXT = frozenset({"title", "textarea"})
PLAINTEXT = "plaintext"
RAW_TEXT_ELEMENTS = RAW_TEXT | ESCAPABLE_RAW_TEXT | {PLAINTEXT}
# Their end: "</", the element's name in any ASCII case, then a space, "/" or ">".
# A noscript element ends the same way (see _noscript).
RAW_TEXT_END = {
    name: re.compile(rf"</{name}(?=[\t\n\r\f />])", re.IGNORECASE | re.ASCII)
    for name in RAW_TEXT | ESCAPABLE_RAW_TEXT | {"noscript"}
}
# What changes the state of a script's text: after "<!--", a "<script" starts a
# part in which "</script" does not end the script, until "</script" or "-->"
# (HTML's script data escaped and double escaped states).
SCRIPT_MARKS = re.compile(r"<!--|-->|<(/?)script(?=[\t\n\r\f />])", re.IGNORECASE | re.ASCII)
# SVG and MathML: in them a "/" closes any element, raw-text elements do not
# exist and "<![CDATA[" starts text that ends at "]]>". Their HTML integration
# points hold HTML again; an HTML element such as <p> ends them (HTML's rules
# for foreign content).
FOREIGN = frozenset({"svg", "math"})
HTML_INTEGRATION_POINTS = {"svg": frozenset({"foreignobject", "desc", "title"})}
TEXT_INTEGRATION_POINTS = frozenset({"mi", "mo", "mn", "ms", "mtext"})
# A MathML annotation-xml element is an HTML integration point with one of these.
HTML_ENCODINGS = frozenset({"text/html", "application/xhtml+xml"})
BREAKOUT = frozenset(
    "b big blockquote body br center code dd div dl dt em embed h1 h2 h3 h4 h5 h6 head hr i "
    "img li listing menu meta nobr ol p pre ruby s small span strong strike sub sup table tt "
    "u ul var".split()
)
# HTML's tree rules for end tags. An end tag of these ends the innermost open
# element of its name when that element is in scope: no element of the scope's
# list lies between it and the innermost open element. A heading's end tag ends
# a heading of any level. Any other end tag ends the innermost open element of
# its name unless a special element lies above it; then it is ignored.
SCOPE_LIST = frozenset("applet caption html table td th marquee object template".split())
FOREIGN_SCOPE_LIST = {
    "math": frozenset({"mi", "mo", "mn", "ms", "mtext", "annotation-xml"}),
    "svg": frozenset({"foreignobject", "desc", "title"}),
}
IN_SCOPE = frozenset(
    "address article aside blockquote button center details dialog dir div dl fieldset "
    "figcaption figure footer form header hgroup listing main menu nav ol pre search "
    "section summary ul applet marquee object dd dt".split()
)
HEADING_NAMES = frozenset(f"h{level}" for level in range(1, 7))
# The scope each kind of end tag looks in: its extra list of elements (default:
# none). Table scope has its own list.
SCOPE_EXTRA = {"li": frozenset({"ol", "ul"}), "p": frozenset({"button"})}
TABLE_SCOPE = frozenset({"table", "tbody", "thead", "tfoot", "tr", "td", "th", "caption"})
TABLE_SCOPE_LIST = frozenset({"html", "table", "template"})
SPECIAL = frozenset(
    "address applet area article aside base basefont bgsound blockquote body br button "
    "caption center col colgroup dd details dir div dl dt embed fieldset figcaption figure "
    "footer form frame frameset h1 h2 h3 h4 h5 h6 head header hgroup hr html iframe img "
    "input keygen li link listing main marquee menu meta nav noembed noframes noscript "
    "object ol p param plaintext pre script search section select source style summary "
    "table tbody td template textarea tfoot th thead title tr track ul wbr xmp".split()
)
# Elements read without an entry in the stack: html, head and body always
# hold the page (the stack's bottom stands for them).
NOT_STACKED = frozenset({"html", "head", "body"})
BASE_TAG = re.compile(r"<base[\t\n\r\f />]", re.IGNORECASE | re.ASCII)
# Tags as HTML reads them: a name, then spaces, slashes and attributes up to the
# ">" that ends the tag. An attribute starts after a space, a slash or a quoted
# value; a quoted value may hold ">". Repetitions are possessive, so reading a
# tag never backtracks or holds memory for each attribute.
# A quoted value that does not close runs to the end of the text read, as in
# HTML, so an "=" in it is never read as the start of another attribute.
START_TAG_NAME = re.compile(r"<([a-zA-Z][^\t\n\r\f />]*+)")
END_TAG_OPEN = re.compile(r"</[a-zA-Z]")
END_TAG_NAME = re.compile(r"</([a-zA-Z][^\t\n\r\f />]*+)")
TAG_NAME = re.compile(r"</?[a-zA-Z][^\t\n\r\f />]*+")
ATTRIBUTE = r"""(?<=['"\t\n\r\f /])([^\t\n\r\f />][^\t\n\r\f /=>]*+)
    (?:[\t\n\r\f ]*+=[\t\n\r\f ]*+("[^"]*+(?:"|\Z)|'[^']*+(?:'|\Z)|(?!["'])[^\t\n\r\f >]*+))?"""
# One step through a start tag: spaces and slashes that do not end it, then the
# attribute that starts there, if any; and all such steps up to the tag's end.
START_TAG_PART = re.compile(rf"(?:[\t\n\r\f ]|/(?!>))*+(?:{ATTRIBUTE})?", re.VERBOSE)
START_TAG_REST = re.compile(rf"(?:[\t\n\r\f ]|/(?!>)|{ATTRIBUTE})*+", re.VERBOSE)
# The rest of a tag after its name; it ends with ">" when the tag ends within
# the text matched.
TAG_REST = re.compile(rf"(?:[\t\n\r\f /]|{ATTRIBUTE})*+>?", re.VERBOSE)
# A character reference in an attribute value: a number, or a name with the ";"
# or "=" after it, if any.
ATTRIBUTE_REFERENCE = re.compile(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]*)[;=]?")
# A comment ends at "-->" or "--!>"; "<!-->" and "<!--->" are empty comments.
COMMENT_END = re.compile(r"--!?>")
EMPTY_COMMENT_END = re.compile(r"-?>")
# A numeric character reference with 8 or more decimal or 7 or more hexadecimal
# digits. html.unescape turns the digits into an integer, which Python refuses
# past 4,300 digits.
LONG_REFERENCE = re.compile(r"&#(?:([xX])([0-9a-fA-F]{7,})|([0-9]{8,}))(;?)")


class Conversion(NamedTuple):
    text: str
    # None when the whole page was converted; "size" when the text reached
    # max_characters; "stopped" when should_stop returned true; "malformed"
    # when the parser could not read a construct, or the page ended inside one,
    # with the text before it.
    cut: str | None


def _short_reference(match: re.Match) -> str:
    """The same character reference without leading zeros.

    A value past U+10FFFF, which HTML reads as U+FFFD, becomes that character.
    """
    hexadecimal = match.group(1) or ""
    digits = (match.group(2) or match.group(3)).lstrip("0")
    if len(digits) > (6 if hexadecimal else 7):
        return "\ufffd"
    return f"&#{hexadecimal}{digits or '0'}{match.group(4)}"


def _attribute_reference(match: re.Match) -> str:
    """A character reference in an attribute value, decoded as HTML decodes it there.

    A named reference without its ";" stays as written when a letter, a digit or
    "=" follows the name, as in a link such as "?a=1&copy=2".
    """
    reference = match.group()
    if reference.startswith("&#"):
        return unescape(reference)
    if not reference.endswith("=") and reference[1:] in ENTITIES:
        return unescape(reference)
    return reference


class _Cut(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _Lines:
    """Finished lines joined as they arrive.

    A run of blank lines becomes one, and blank lines before the first text are
    dropped, so only characters are held, not one object per line.
    """

    def __init__(self) -> None:
        self.buffer = io.StringIO()
        self.size = 0
        self.blank = False  # a blank line waits for the next text

    def add(self, line: str) -> None:
        if not line:
            self.blank = self.size > 0
            return
        if self.size:
            separator = "\n\n" if self.blank else "\n"
            self.buffer.write(separator)
            self.size += len(separator)
        self.buffer.write(line)
        self.size += len(line)
        self.blank = False

    def value(self) -> str:
        return self.buffer.getvalue()


class _OpenElements:
    """HTML's stack of open elements: each element's name and namespace ("html",
    "svg" or "math"), and whether it is an integration point.

    Positions below ``floor`` do not count, as if the stack began there (a
    noscript element's content is read as a part of its own). Every lookup
    takes constant time: the positions of each name, and of each kind of
    element that lookups stop at, are kept in lists of their own.
    """

    KINDS = ("foreign", "special", "scope", "table", "heading")

    def __init__(self) -> None:
        self.entries: list[tuple[str, str, bool, tuple[str, ...]]] = []
        self.where: dict[tuple[str, str], list[int]] = {}
        # Positions of HTML elements, and of each kind of element (see push).
        self.html: list[int] = []
        self.kinds: dict[str, list[int]] = {kind: [] for kind in self.KINDS}
        self.floor = 0

    def __len__(self) -> int:
        return len(self.entries)

    def push(self, name: str, namespace: str, integration: bool = False) -> None:
        html = namespace == "html"
        bound = name in FOREIGN_SCOPE_LIST.get(namespace, ())
        kinds = tuple(
            kind
            for kind, member in (
                ("foreign", not html),
                ("special", bound or html and name in SPECIAL),
                ("scope", bound or html and name in SCOPE_LIST),
                ("table", html and name in TABLE_SCOPE_LIST),
                ("heading", html and name in HEADING_NAMES),
            )
            if member
        )
        position = len(self.entries)
        self.entries.append((name, namespace, integration, kinds))
        self.where.setdefault((name, namespace), []).append(position)
        if html:
            self.html.append(position)
        for kind in kinds:
            self.kinds[kind].append(position)

    def pop(self) -> str:
        name, namespace, _, kinds = self.entries.pop()
        positions = self.where[(name, namespace)]
        positions.pop()
        if not positions:
            del self.where[(name, namespace)]
        if namespace == "html":
            self.html.pop()
        for kind in kinds:
            self.kinds[kind].pop()
        return name

    def current(self) -> tuple[str, str, bool] | None:
        """The current node, or None at the stack's bottom (html)."""
        return self.entries[-1][:3] if len(self.entries) > self.floor else None

    def _last(self, positions: list[int] | None) -> int:
        return positions[-1] if positions and positions[-1] >= self.floor else -1

    def last(self, name: str, namespace: str = "html") -> int:
        """The position of the innermost open element of this name, or -1."""
        return self._last(self.where.get((name, namespace)))

    def last_kind(self, kind: str) -> int:
        """The position of the innermost open element of this kind, or -1."""
        return self._last(self.kinds[kind])

    def last_html(self) -> int:
        """The position of the innermost HTML element, or floor - 1 for html itself."""
        return max(self._last(self.html), self.floor - 1)

    def lowest_foreign(self) -> int:
        """The position of the outermost open SVG or MathML element, or -1."""
        positions = self.kinds["foreign"]
        index = bisect_left(positions, self.floor)
        return positions[index] if index < len(positions) else -1

    def bound(self, tag: str) -> int:
        """The innermost element of the list of the scope this end tag looks in (html
        itself: floor - 1)."""
        if tag in TABLE_SCOPE:
            found = self.last_kind("table")
        else:
            found = self.last_kind("scope")
            for name in SCOPE_EXTRA.get(tag, ()):
                found = max(found, self.last(name))
        return max(found, self.floor - 1)

    def ended_by(self, tag: str) -> int:
        """Where HTML's rule for the end tag ``tag`` in HTML content ends the stack:
        the position of the element it ends, or -1 when it is ignored."""
        if tag in HEADING_NAMES:
            found = self.last_kind("heading")
            return found if found > self.bound(tag) else -1
        if tag in IN_SCOPE or tag in SCOPE_EXTRA or tag in TABLE_SCOPE:
            found = self.last(tag)
            return found if found > self.bound(tag) else -1
        if tag == "template":
            return self.last(tag)
        if tag == "br":
            return -1  # read as <br>
        found = self.last(tag)
        return found if found >= 0 and found >= self.last_kind("special") else -1


class _Reader(HTMLParser):
    def __init__(
        self,
        base: str,
        max_characters: int,
        should_stop: Callable[[], bool] | None,
        max_tag: int = MAX_TAG_CHARACTERS,
        whole: bool = False,
    ) -> None:
        super().__init__(convert_charrefs=True)
        self.base: str | None = base  # None after a <base> too long to resolve links against
        self.max_characters = max_characters
        self.should_stop = should_stop
        self.max_tag = max_tag
        # True when the whole page is fed at once: a construct that does not end
        # in it never will, so conversion stops there and says so. Otherwise the
        # parser waits for more of the page.
        self.whole = whole
        # The start tag of a raw-text element, held until its content is read.
        self.raw_start: tuple[str, list[tuple[str, str | None]]] | None = None
        # Raw-text elements without an end tag from a position of the page on:
        # (the page, {name: position}). Asked again, the answer is known, so an
        # unclosed title repeated many times is searched for once.
        self.no_end: tuple[str, dict[str, int]] = ("", {})
        # Inside a noscript element, read as a part of its own (see _noscript).
        self.inner = False
        # The open elements, HTML's and SVG's and MathML's.
        self.open = _OpenElements()
        self.closing = False  # the start tag just read ends with "/>"
        self.html_element = True  # the start tag just read is an HTML element
        self.events = 0
        self.title: list[str] | None = None
        self.title_size = 0
        self.title_done = False
        # Lines of the whole page, and lines inside <main>. Once <main> has text,
        # only it is kept, so the whole-page lines are dropped.
        self.all_lines: _Lines | None = _Lines()
        self.main_lines = _Lines()
        self.last_had_text = False  # the last finished line was not blank
        self.line: list[str] = []
        self.line_size = 0
        self.line_number = 0  # changes whenever the current line is finished
        self.prefix = ""  # heading or list marker for the next text
        # The outermost open element whose content is left out, and how many
        # elements of its name are open inside it, itself included.
        self.skipped: str | None = None
        self.skipped_depth = 0
        self.main = 0  # open <main> elements
        self.content = 0  # open <main> and <article> elements
        self.lists: list[list] = []  # [ordered, next number] per open list
        # Open link and inline code spans: at most one of each kind, so closing
        # one joins each piece of the line at most twice.
        self.spans: list[tuple[str, str | None, int, int]] = []
        self.nested_code = 0  # <code> elements open inside the open code span
        self.pre: list[str] | None = None
        self.pre_size = 0
        self.cells = 0

    # Bounds

    def _check(self) -> None:
        """Stop when the text passes the limit or the caller asks; run after each event."""
        held = self.line_size + self.pre_size + self.main_lines.size
        if self.all_lines is not None:
            held += self.all_lines.size
        if held > self.max_characters:
            raise _Cut("size")
        self.events += 1
        if self.should_stop is not None and self.events % CHECK_EVERY == 0 and self.should_stop():
            raise _Cut("stopped")

    def _ended(self, end: int) -> int:
        """end, the position after a construct, or -1 when it does not end in
        what the parser holds: then the parser waits for more of the page, or,
        when all of the text is there, the construct is unfinished."""
        if end < 0 and self.whole:
            return self._unfinished()
        return end

    def _unfinished(self) -> int:
        """A construct runs to the end of the text read. In the page, conversion
        stops before it and says so; in a noscript element, it ends there."""
        if self.inner:
            return len(self.rawdata)
        raise _Cut("malformed")

    # html.parser calls these methods for each construct that starts with "<"
    # at index i of self.rawdata, which holds the rest of the page; each returns
    # where the construct ends, or -1. They, and the content of raw-text
    # elements, are read here, as HTML's tokenizer reads them, not by the
    # parser's own methods, whose reading differs between Python releases.

    def parse_starttag(self, i: int) -> int:
        self.raw_start = None
        end = self._ended(self._start_tag(i))
        if end < 0 or self.raw_start is None:
            return end
        tag, attrs = self.raw_start
        self.raw_start = None
        if tag == "noscript":
            return self._noscript(attrs, end)
        return self._raw_text(tag, attrs, end)

    def _start_tag(self, i: int) -> int:
        """Read the start tag at i, "<" and a letter; return the position after it, or -1
        when the page ends inside it.

        A tag is read to its end, however long. Past its first max_tag
        characters, only the attributes this module uses are kept, and a tag
        without any of their names there is passed over in one step.
        """
        page = self.rawdata
        named = START_TAG_NAME.match(page, i)
        position = named.end()
        limit = i + self.max_tag
        found: dict[str, str | None] = {}  # in order; a repeated attribute is dropped
        rest = None
        while (part := START_TAG_PART.match(page, position)).end() > position:
            if position >= limit and rest is None:
                rest = START_TAG_REST.match(page, position).end()
                if not USED_NAME.search(page, position, rest):
                    position = rest
                    break
            name, value = part.group(1, 2)
            position = part.end()
            if name is None:
                continue
            name = name.lower()
            if "\x00" in name:
                name = name.replace("\x00", "\ufffd")
            if name in found or rest is not None and name not in USED_ATTRIBUTES:
                continue
            if value is not None:
                if value[:1] in ('"', "'"):
                    value = value[1:-1] if len(value) > 1 and value[-1] == value[0] else value[1:]
                if "\x00" in value:
                    value = value.replace("\x00", "\ufffd")
                if "&" in value:
                    value = ATTRIBUTE_REFERENCE.sub(_attribute_reference, value)
            found[name] = value
        if page.startswith(">", position):
            end, self.closing = position + 1, False
        elif page.startswith("/>", position):
            end, self.closing = position + 2, True
        else:
            return -1
        attrs = list(found.items())
        tag = named.group(1).lower()
        if "\x00" in tag:
            tag = tag.replace("\x00", "\ufffd")
        foreign = self._foreign_rules(tag)
        if foreign and (
            tag in BREAKOUT or tag == "font" and found.keys() & {"color", "face", "size"}
        ):
            self._break_out()
            foreign = False
        # Raw text, a <base> and the other rules of HTML elements hold outside
        # SVG and MathML, and in their integration points.
        self.html_element = not foreign and tag not in FOREIGN
        # In HTML, "/>" closes only a void element; in SVG and MathML, any.
        if self.closing and (tag in VOID or not self.html_element):
            self.handle_startendtag(tag, attrs)
        else:
            if not self.html_element:
                # An SVG or MathML element: in the current node's namespace, or
                # the one <svg> or <math> starts.
                namespace = self.open.entries[-1][1] if foreign else tag
                integration = tag in HTML_INTEGRATION_POINTS.get(namespace, ()) or (
                    namespace == "math"
                    and tag == "annotation-xml"
                    and (found.get("encoding") or "").lower() in HTML_ENCODINGS
                )
                self.open.push(tag, namespace, integration)
            elif not (
                tag in VOID or tag in RAW_TEXT_ELEMENTS or tag == "noscript" or tag in NOT_STACKED
            ):
                # Raw-text elements and noscript are read whole, start to end.
                self.open.push(tag, "html")
            self.handle_starttag(tag, attrs)
        return end

    def _in_foreign(self) -> bool:
        """Whether the current node is an SVG or MathML element (HTML's adjusted
        current node is not an HTML one)."""
        current = self.open.current()
        return current is not None and current[1] != "html"

    def _foreign_rules(self, tag: str) -> bool:
        """Whether a start tag is read by HTML's rules for foreign content: the
        current node is an SVG or MathML element, and not an integration point
        that holds HTML."""
        current = self.open.current()
        if current is None or current[1] == "html" or current[2]:
            return False
        name, namespace, _ = current
        if namespace == "math" and name in TEXT_INTEGRATION_POINTS:
            return tag in {"mglyph", "malignmark"}
        return not (namespace == "math" and name == "annotation-xml" and tag == "svg")

    def _at_html(self) -> bool:
        """Whether the current node is HTML, an integration point or the stack's bottom."""
        current = self.open.current()
        return (
            current is None
            or current[1] == "html"
            or current[2]
            or current[1] == "math"
            and current[0] in TEXT_INTEGRATION_POINTS
        )

    def _close_to(self, position: int) -> None:
        """End the open elements from the current node down to position, innermost first."""
        while len(self.open) > max(position, self.open.floor):
            self._end(self.open.pop())

    def _break_out(self) -> None:
        """End the SVG and MathML elements down to HTML or an integration point, as an
        HTML element such as <p> does there."""
        while not self._at_html():
            self._end(self.open.pop())

    def _end_element(self, tag: str) -> None:
        """Read an end tag as HTML's tree does: end the element it ends, and every
        element left open inside it; or, when it ends none, as HTML ends it here."""
        if tag in {"body", "html"}:
            # The page's end: what is open in SVG and MathML ends, and the text after
            # it is read again, so an element left open cannot hide the rest.
            lowest = self.open.lowest_foreign()
            if lowest >= 0:
                while len(self.open) > lowest:
                    self.open.pop()
            self.handle_endtag(tag)
            return
        if self._in_foreign():
            if tag in {"br", "p"}:
                self._break_out()
            else:
                # The innermost SVG or MathML element of this name, above the first
                # HTML element; failing that, HTML's rule for the end tag below.
                above = self.open.last_html()
                found = max(self.open.last(tag, "svg"), self.open.last(tag, "math"))
                if found > above:
                    self._close_to(found)
                    self._check()
                    return
        found = self.open.ended_by(tag)
        if found < 0:
            # HTML's tree ignores it: nothing ends, so content left out stays left
            # out. Elsewhere it still ends a line, a list or a link, as before.
            if self.skipped is None:
                self.handle_endtag(tag)
            else:
                self._check()
            return
        self._close_to(found)
        self._check()

    def parse_endtag(self, i: int) -> int:
        page = self.rawdata
        if END_TAG_OPEN.match(page, i):
            tag, end = self._end_tag(i)
            if end >= 0:
                self._end_element(tag)
            return self._ended(end)
        if page.startswith("</>", i):
            return i + 3  # HTML ignores it
        if len(page) == i + 2:  # "</" ends the page: it is text
            if not self.whole:
                return -1
            self.handle_data("</")
            return i + 2
        return self._up_to_gt(i, self.handle_comment)  # such as "</ p>": a comment

    def parse_comment(self, i: int, report: bool = True) -> int:
        page = self.rawdata
        found = EMPTY_COMMENT_END.match(page, i + 4) or COMMENT_END.search(page, i + 4)
        if found is None:
            return self._ended(-1)
        if report:
            self.handle_comment(page[i + 4 : found.start()])
        return found.end()

    def parse_html_declaration(self, i: int) -> int:
        page = self.rawdata
        if page.startswith("<!--", i):
            return self.parse_comment(i)
        if page.startswith("<![CDATA[", i) and self._in_foreign():
            end = page.find("]]>", i + 9)
            if end < 0:
                return self._ended(-1)
            self.handle_data(page[i + 9 : end])  # text, in SVG or MathML
            return end + 3
        # A DOCTYPE, or a comment such as "<!x>", or "<![CDATA[" outside SVG and
        # MathML, which HTML reads as a comment up to the next ">".
        return self._up_to_gt(i, self.handle_decl)

    def parse_pi(self, i: int) -> int:
        return self._up_to_gt(i, self.handle_pi)

    def _up_to_gt(self, i: int, report: Callable[[str], None]) -> int:
        """A construct at i that ends at the next ">"; report gets its text after "<!", "</" or "<?"."""
        end = self.rawdata.find(">", i + 2)
        if end < 0:
            return self._ended(-1)
        report(self.rawdata[i + 2 : end])
        return end + 1

    def _end_tag(self, i: int) -> tuple[str, int]:
        """The name of the end tag at i, "</" and a letter, and the position after
        it, or -1 when the page ends inside the tag. The tag is read to its end
        in one step, holding nothing for each attribute."""
        page = self.rawdata
        named = END_TAG_NAME.match(page, i)
        end = TAG_REST.match(page, named.end()).end()
        return named.group(1).lower().replace("\x00", "\ufffd"), end if page[end - 1] == ">" else -1

    def _raw_text(self, tag: str, attrs: list[tuple[str, str | None]], start: int) -> int:
        """Read a raw-text element whose start tag ends at start: its content, up to the
        end tag HTML ends it at, and that end tag. Return the position after it."""
        page = self.rawdata
        close = -1 if tag == PLAINTEXT else self._raw_text_end(tag, start)
        end = self._end_tag(close)[1] if close >= 0 else -1
        if end < 0 and not self.whole:
            return -1  # nothing was read: the parser waits for more of the page
        self._start(tag, attrs)
        self._check()
        if close < 0 and tag == "title":
            # An unclosed title must not swallow the page: the rest is read as HTML.
            return start
        text = page[start : close if close >= 0 else len(page)].replace("\x00", "\ufffd")
        if text:
            self.handle_data(unescape(text) if tag in ESCAPABLE_RAW_TEXT else text)
        if end >= 0:
            self.handle_endtag(tag)
            return end
        # The page ends inside the end tag, or inside content that is not shown.
        if close >= 0 or (tag != PLAINTEXT and self.skipped is not None):
            return self._unfinished()
        return len(page)

    def _raw_text_end(self, tag: str, start: int) -> int:
        """Where the raw text of tag from start ends, or -1 when it does not end."""
        if tag == "script":
            return self._script_end(start)
        page = self.rawdata
        if self.no_end[0] is not page:
            self.no_end = (page, {})
        known = self.no_end[1]
        if known.get(tag, len(page) + 1) <= start:
            return -1
        found = RAW_TEXT_END[tag].search(page, start)
        if found is None:
            known[tag] = start
            return -1
        return found.start()

    def _script_end(self, start: int) -> int:
        """Where a script's text from start ends, as HTML's script data states read it.

        "</script" ends it, except in a part that "<!--" and then "<script" start
        (escaped, then double escaped): there "</script" returns to the escaped
        part, and "-->" ends both. Returns -1 when the script does not end.
        """
        page = self.rawdata
        escaped = double = False
        position = start
        while (mark := SCRIPT_MARKS.search(page, position)) is not None:
            text = mark.group()
            position = mark.end()
            if text == "<!--":
                escaped = True  # in an escaped part already, it changes nothing
                position = mark.start() + 2  # its "--" can end the part at once: "<!-->"
            elif text == "-->":
                escaped = double = False
            elif mark.group(1):  # "</script"
                if not double:
                    return mark.start()
                double = False
            elif escaped:  # "<script" in an escaped part
                double = True
        return -1

    def _noscript(self, attrs: list[tuple[str, str | None]], start: int) -> int:
        """Read a noscript element whose start tag ends at start.

        Gear Fifth runs no script, so it reads what a browser without scripts
        shows: the content, as HTML. The content ends at the element's first
        end tag, where a browser with scripts ends it, and is read as a part of
        its own: an element left open in it, such as an iframe without its end
        tag, ends with it and cannot hide the rest of the page.
        """
        close = self._raw_text_end("noscript", start)
        end = self._end_tag(close)[1] if close >= 0 else -1
        if end < 0 and not self.whole:
            return -1  # nothing was read: the parser waits for more of the page
        self._start("noscript", attrs)
        self._check()
        if close < 0:
            return start  # no end tag: the rest of the page is read as HTML
        self._read_part(start, close)
        if end < 0:
            return self._unfinished()
        self.handle_endtag("noscript")
        return end

    def _read_part(self, start: int, end: int) -> None:
        """Read page[start:end] as HTML on its own; what opens in it ends with it."""
        page, inner = self.rawdata, self.inner
        skipped, depth, main, content = self.skipped, self.skipped_depth, self.main, self.content
        lists, spans, opened = len(self.lists), len(self.spans), len(self.open)
        pre, title = self.pre is not None, self.title is not None and not self.title_done
        floor, self.open.floor = self.open.floor, opened
        self.rawdata, self.inner = page[start:end], True
        try:
            self.goahead(True)
        finally:
            self.rawdata, self.inner = page, inner
            while len(self.open) > opened:
                self.open.pop()
            self.open.floor = floor
        if self.pre is not None and not pre:
            self._end_pre()
        while len(self.spans) > spans:
            self._close_span()
        del self.lists[lists:]
        if self.title is not None and not title:
            self.title_done = True
        self.skipped, self.skipped_depth, self.main, self.content = skipped, depth, main, content

    # Building lines

    def _commit(self, text: str) -> None:
        self.last_had_text = bool(text)
        if self.main > 0:
            self.main_lines.add(text)
        if self.main_lines.size:
            self.all_lines = None
        elif self.all_lines is not None:
            self.all_lines.add(text)

    def _finish(self, blank: bool = False) -> None:
        text = "".join(self.line).strip()
        self.line = []
        self.line_size = 0
        self.line_number += 1
        if text:
            self._commit(self.prefix + text)
            self.prefix = ""
        # A pending list marker waits for its text, so no blank line comes between.
        if blank and not self.prefix and self.last_had_text:
            self._commit("")

    def _add(self, text: str) -> None:
        text = SPACE.sub(" ", text)
        if not self.line or self.line[-1].endswith(" "):
            text = text.lstrip(" ")
        if text:
            self.line.append(text)
            self.line_size += len(text)

    def _open_span(self, kind: str, target: str | None) -> None:
        for index, (open_kind, _, line_number, _) in enumerate(self.spans):
            if open_kind != kind:
                continue
            if line_number != self.line_number:
                # A span that crossed a line break keeps its text as it is.
                del self.spans[index]
                if kind == "code":
                    self.nested_code = 0
            elif kind == "code":
                self.nested_code += 1  # code inside code is part of the open span
                return
            else:
                self._end_span("link")  # a new link ends the open one, as in a browser
            break
        self.spans.append((kind, target, self.line_number, len(self.line)))

    def _end_span(self, kind: str) -> None:
        """Close the open span of this kind, and any span opened inside it."""
        if kind == "code" and self.nested_code:
            self.nested_code -= 1
            return
        if not any(open_kind == kind for open_kind, *_ in self.spans):
            return
        while self.spans:
            closed = self.spans[-1][0]
            self._close_span()
            if closed == kind:
                return

    def _close_span(self) -> None:
        """Wrap the text of the innermost open link or inline code span."""
        kind, target, line_number, start = self.spans.pop()
        if kind == "code":
            self.nested_code = 0
        # A span that crossed a line break keeps its text as it is.
        if line_number != self.line_number or start > len(self.line):
            return
        fragment = "".join(self.line[start:])
        text = fragment.strip()
        if kind == "code":
            shown = f"`{text}`" if text else ""
        elif target is None or text == target:
            shown = text
        else:
            shown = f"[{text}]({target})" if text else ""
        if not shown:
            del self.line[start:]
            self.line_size -= len(fragment)
            return
        lead = " " if fragment[:1] == " " else ""
        trail = " " if fragment[-1:] == " " else ""
        self.line[start:] = [lead + shown + trail]
        self.line_size += len(self.line[start]) - len(fragment)

    def _target(self, href: str) -> str | None:
        """The absolute target of a link, or None when it points within this page, nowhere
        or to something that is not a URL."""
        href = clean(href)
        if not href or href.startswith("#") or len(href) > MAX_TARGET_CHARACTERS:
            return None
        # Without a base, only an absolute target resolves. None: not a URL, such
        # as "http://[" or a host holding a character that reads as "/".
        target = resolve(self.base, href)
        if target is None or len(target) > MAX_TARGET_CHARACTERS:
            return None
        return target if target.partition(":")[0] in LINK_SCHEMES else None

    # Parser callbacks: each runs one step, then checks the bounds.

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self.html_element and (tag in RAW_TEXT_ELEMENTS or tag == "noscript"):
            # Started by _raw_text or _noscript once its content is found.
            self.raw_start = (tag, attrs)
            return
        self._start(tag, attrs)
        self._check()

    def handle_endtag(self, tag: str) -> None:
        self._end(tag)
        self._check()

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs)
        if tag not in VOID:
            self._end(tag)
        self._check()

    def handle_data(self, data: str) -> None:
        self._data(data)
        self._check()

    def handle_comment(self, data: str) -> None:
        self._check()

    def handle_decl(self, decl: str) -> None:
        self._check()

    def handle_pi(self, data: str) -> None:
        self._check()

    def unknown_decl(self, data: str) -> None:
        self._check()

    def _start(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {name: value or "" for name, value in attrs}
        if self.skipped is not None:
            # Count nested elements of the skipped name, so its own end tag ends the skip.
            if tag == self.skipped and tag not in VOID:
                self.skipped_depth += 1
            return
        if tag == "title" and not self.title_done:
            self.title = []
            return
        if tag == "base":
            return  # the page's base, from its first <base href>, is found first (_BaseFinder)
        hidden = (
            "hidden" in values
            or values.get("aria-hidden", "").strip().lower() == "true"
            or "display:none" in values.get("style", "").replace(" ", "").lower()
        )
        if (
            tag in NOT_TEXT
            or hidden
            or values.get("role", "").strip().lower() in FURNITURE_ROLES
            or tag in FURNITURE
            and not self.content
        ):
            if tag not in VOID:
                self.skipped, self.skipped_depth = tag, 1
            return
        if self.pre is not None:
            if tag == "br":
                self.pre.append("\n")
                self.pre_size += 1
            return
        if tag == "main":
            self.main += 1
        if tag in {"main", "article"}:
            self.content += 1
        if tag in HEADINGS:
            self._finish(blank=True)
            self.prefix = "#" * HEADINGS[tag] + " "
        elif tag == "pre":
            self._finish(blank=True)
            self.pre = []
        elif tag in {"ul", "ol"}:
            self._finish(blank=not self.lists)
            self.lists.append([tag == "ol", 1])
        elif tag == "li":
            self._finish()
            marker = "- "
            if self.lists:
                ordered, number = self.lists[-1]
                self.lists[-1][1] += 1
                marker = f"{number}. " if ordered else "- "
            depth = min(max(0, len(self.lists) - 1), MAX_LIST_INDENT)
            self.prefix = "  " * depth + marker
        elif tag == "tr":
            self._finish()
            self.cells = 0
        elif tag in {"td", "th"}:
            if self.cells:
                self.line.append(" | ")
                self.line_size += 3
            self.cells += 1
        elif tag == "a":
            self._open_span("link", self._target(values.get("href", "")))
        elif tag == "code":
            self._open_span("code", None)
        elif tag in PARAGRAPHS:
            self._finish(blank=True)
        elif tag in LINES:
            self._finish()

    def _end(self, tag: str) -> None:
        if tag in {"body", "html"}:
            self.skipped, self.skipped_depth = None, 0
        if self.skipped is not None:
            if tag == self.skipped:
                self.skipped_depth -= 1
                if not self.skipped_depth:
                    self.skipped = None
            return
        if tag == "title" and self.title is not None and not self.title_done:
            self.title_done = True
            return
        if self.pre is not None:
            if tag == "pre":
                self._end_pre()
            return
        if tag == "main" and self.main:
            self.main -= 1
        if tag in {"main", "article"} and self.content:
            self.content -= 1
        if tag in HEADINGS:
            self._finish(blank=True)
        elif tag in {"ul", "ol"}:
            if self.lists:
                self.lists.pop()
            self._finish(blank=not self.lists)
        elif tag == "a":
            self._end_span("link")
        elif tag == "code":
            self._end_span("code")
        elif tag in PARAGRAPHS:
            self._finish(blank=True)
        elif tag in LINES:
            self._finish()

    def _data(self, data: str) -> None:
        if self.skipped is not None:
            return
        if "\x00" in data:
            data = data.replace("\x00", "")  # HTML drops a NUL character from page text
        if self.title is not None and not self.title_done:
            # An unclosed title must not swallow the page: past the limit, the
            # rest is page text.
            room = MAX_TITLE_CHARACTERS - self.title_size
            self.title.append(data[:room])
            self.title_size += min(room, len(data))
            if self.title_size < MAX_TITLE_CHARACTERS:
                return
            self.title_done = True
            data = data[room:]
        if self.pre is not None:
            self.pre.append(data)
            self.pre_size += len(data)
        else:
            self._add(data)

    def _end_pre(self) -> None:
        text = "".join(self.pre or [])
        self.pre = None
        self.pre_size = 0
        text = text[1:] if text.startswith("\n") else text  # as browsers do
        if not text.strip():
            return
        fence = "````" if "```" in text else "```"
        for line in [fence, *text.rstrip().split("\n"), fence, ""]:
            self._commit(line.rstrip())

    def text(self) -> str:
        if self.pre is not None:
            self._end_pre()
        self._finish()
        lines = self.main_lines if self.main_lines.size else self.all_lines
        title = SPACE.sub(" ", "".join(self.title or [])).strip()
        head = f"Title: {title}\n\n" if title else ""
        return (head + (lines.value() if lines is not None else "")).strip()


class _Found(Exception):
    def __init__(self, href: str):
        super().__init__(href)
        self.href = href


class _BaseFinder(_Reader):
    """Reads a page as _Reader does, only to find its first <base href>.

    HTML takes the page's base address from the first base element with an
    href attribute, outside a template and SVG or MathML, and applies it to
    every link of the page, those before it too; later base elements count for
    nothing.
    """

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.templates = 0  # open <template> elements, whose content is not part of the page

    def _start(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "template":
            self.templates += 1
        elif tag == "base" and self.html_element and not self.templates:
            for name, value in attrs:
                if name == "href":
                    raise _Found(value or "")

    def _end(self, tag: str) -> None:
        if tag == "template" and self.templates:
            self.templates -= 1

    def _data(self, data: str) -> None:
        pass


def _page_base(html: str, page_url: str, should_stop, max_tag: int) -> str | None:
    """The address the page's links are resolved against: page_url, or its first
    <base href> read against page_url; None when that address is too long for
    a link target to fit."""
    if not BASE_TAG.search(html):
        return page_url
    finder = _BaseFinder(page_url, MAX_TEXT_CHARACTERS, should_stop, max_tag, whole=True)
    try:
        finder.feed(html)
        finder.close()
    except _Found as found:
        base = resolve(page_url, found.href)
        # Not a URL, or a data: or javascript: one, which HTML does not use as
        # a base: links are read against the page's own address.
        if base is None or base.partition(":")[0] in {"data", "javascript"}:
            return page_url
        return base if len(base) <= MAX_TARGET_CHARACTERS else None
    except (_Cut, ValueError, AssertionError):
        pass  # the page itself is read next, and ends in the same way
    return page_url


def convert(
    html: str,
    base_url: str,
    *,
    max_characters: int = MAX_TEXT_CHARACTERS,
    should_stop: Callable[[], bool] | None = None,
    max_tag_characters: int = MAX_TAG_CHARACTERS,
) -> Conversion:
    """Convert an HTML document; links are resolved against base_url, or the
    address of its first <base href>.

    The text is at most max_characters long. Conversion ends early, with what
    was converted so far, when the text reaches that limit (cut "size"), when
    should_stop returns true (cut "stopped"), or before a construct that the
    page ends inside, such as a tag, a comment or a script without its end tag
    (cut "malformed"). Of a start tag longer than max_tag_characters, only the
    attributes this module uses are kept past that point. The page is given to
    the parser in one piece, so a tag's end is always in what the parser holds.
    """
    # As HTML reads a page: a carriage return, alone or before a line feed, is a line feed.
    html = LONG_REFERENCE.sub(_short_reference, html.replace("\r\n", "\n").replace("\r", "\n"))
    base = _page_base(html, base_url, should_stop, max_tag_characters)
    reader = _Reader(base, max_characters, should_stop, max_tag_characters, whole=True)
    cut = None
    try:
        reader.feed(html)
        reader.close()
    except _Cut as stop:
        cut = stop.reason
    except (ValueError, AssertionError):
        # A construct that could not be read, though none is known to fail:
        # this module reads every construct itself. The text before it is kept.
        cut = "malformed"
    text = reader.text()
    if len(text) > max_characters:
        text, cut = text[:max_characters], cut or "size"
    return Conversion(text, cut)


def html_to_text(html: str, base_url: str) -> str:
    """Return the readable text of an HTML document; links are resolved against base_url."""
    return convert(html, base_url).text
