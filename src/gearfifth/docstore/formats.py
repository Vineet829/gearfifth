"""Readers for plain text, Markdown, HTML, CSV, source code and email.

These run in the reader process (see reader.py), on the bytes of one file. Each
returns a Document: a title and the units passages are cut from. A file that
cannot be read raises Unreadable with a plain reason for the person.
"""

from __future__ import annotations

import codecs
import csv
import email.policy
import io
import re
from dataclasses import dataclass, field
from email.parser import BytesParser

from ..tools import html_text
from . import kinds
from .passages import Block, Unit, heading_path, short_heading


class Unreadable(Exception):
    """A file that cannot be read; the message is the reason shown to the person."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class Full(Exception):
    """The extracted text reached MAX_TEXT_BYTES; what was read so far is kept."""


class Budget:
    """Counts the extracted text of one file against MAX_TEXT_BYTES."""

    def __init__(self, limit: int | None = None):
        self.limit = kinds.MAX_TEXT_BYTES if limit is None else limit
        self.used, self.full = 0, False

    def add(self, text: str) -> None:
        self.used += len(text) if text.isascii() else len(text.encode("utf-8"))
        if self.used > self.limit:
            self.full = True
            raise Full()


@dataclass
class Document:
    title: str = ""
    units: list[Unit] = field(default_factory=list)
    truncated: bool = False


class Outline:
    """Builds units from headings and paragraphs, in document order.

    A heading starts a unit located by its heading path. Text before the first
    heading forms a unit located by `base` and, when `numbering` is set, by the
    numbers of its lines or paragraphs. When the first heading is the only one
    at its level or above, it is the document's title: it stays in the searched
    head but is left out of the other locations ("Descaling", not
    "Kettle guide › Descaling").
    """

    def __init__(
        self,
        budget: Budget,
        numbering: str = "paragraph",
        base: str = "",
        top: str = "",
        within: str = "",
    ):
        # top: searched with every heading path (a chapter or message title);
        # within: shown before every heading path (the message a heading is in).
        self.budget, self.numbering, self.base, self.top = budget, numbering, base, top
        self.within = within
        self.path: list[tuple[int, str]] = []
        self.units: list[Unit] = []
        self.current: Unit | None = None
        self.count = 0
        self._headed: list[tuple[int, Unit, list[str]]] = []  # level, unit, heading path

    def heading(self, level: int, text: str, first: int = 0, last: int = 0) -> None:
        text = " ".join(text.split())
        if not text:
            return
        self.budget.add(text)
        while self.path and self.path[-1][0] >= level:
            self.path.pop()
        self.path.append((level, short_heading(text)))
        names = [name for _, name in self.path]
        self.current = Unit(head=heading_path([self.top, *names] if self.top else names))
        self._headed.append((level, self.current, names))
        self.units.append(self.current)
        self.count += 1
        self.current.blocks.append(Block(text, first or self.count, last or first or self.count))

    def paragraph(self, text: str, first: int = 0, last: int = 0) -> None:
        """Add a paragraph; first and last are its line numbers, used when numbering lines."""
        if not text.strip():
            return
        self.budget.add(text)
        self.count += 1
        if self.current is None:
            self.current = Unit(location=self.base, head=self.top, numbering=self.numbering)
            self.units.append(self.current)
        if self.numbering != "line" or not first:
            first = last = self.count
        self.current.blocks.append(Block(text, first, last or first))

    def finish(self) -> list[Unit]:
        """The units, with the locations of headed ones set; see the class notes."""
        title = False
        if len(self._headed) > 1:
            first = self._headed[0][0]
            title = sum(1 for level, _, _ in self._headed if level <= first) == 1
        for _, unit, names in self._headed:
            shown = names[1:] if title and len(names) > 1 else names
            unit.location = heading_path([self.within, *shown] if self.within else shown)
        return self.units


# --- Text -----------------------------------------------------------------------------

MAX_SNIFF = 8192


def decode(data: bytes) -> str:
    """Text from bytes: a byte-order mark if there is one, else UTF-8, else Windows-1252."""
    if data.startswith(codecs.BOM_UTF8):
        return data[3:].decode("utf-8", "replace")
    if data.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return data.decode("utf-16", "replace")
    if b"\0" in data[:MAX_SNIFF]:
        raise Unreadable("binary content, not text")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("cp1252", "replace")


def lines_of(text: str) -> list[str]:
    """Lines as an editor numbers them: split at CRLF, CR or LF only."""
    return text.replace("\r\n", "\n").replace("\r", "\n").split("\n")


def read_text(data: bytes, name: str) -> Document:
    budget = Budget()
    document = Document()
    unit = Unit(numbering="line")
    document.units.append(unit)
    paragraph: list[str] = []
    first = 0
    try:
        for number, line in enumerate(lines_of(decode(data)), 1):
            line = line.rstrip()
            if line:
                budget.add(line)
                if not paragraph:
                    first = number
                paragraph.append(line)
            elif paragraph:
                unit.blocks.append(Block("\n".join(paragraph), first, number - 1))
                paragraph = []
        if paragraph:
            unit.blocks.append(Block("\n".join(paragraph), first, first + len(paragraph) - 1))
    except Full:
        document.truncated = True
    return document


# --- Markdown and HTML ------------------------------------------------------------------

ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
SETEXT = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def markdown_outline(text: str, outline: Outline) -> str:
    """Feed Markdown to outline; returns the text of the first level-one heading."""
    lines = lines_of(text)
    title = ""
    fence: tuple[str, int] | None = None
    # YAML front matter is text, not headings.
    front = 0
    if lines and lines[0].strip() == "---":
        for index in range(1, min(len(lines), 200)):
            if lines[index].strip() in ("---", "..."):
                front = index + 1
                break
    paragraph: list[str] = []
    first = 0

    def flush(end: int) -> None:
        nonlocal paragraph
        if paragraph:
            outline.paragraph("\n".join(paragraph), first, end)
            paragraph = []

    for index, raw in enumerate(lines):
        number = index + 1
        line = raw.rstrip()
        if index >= front:
            marker = FENCE.match(line)
            if marker:
                kind = (marker[1][0], len(marker[1]))
                if fence is None:
                    fence = kind
                elif kind[0] == fence[0] and kind[1] >= fence[1]:
                    fence = None
            elif fence is None:
                heading = ATX.match(line)
                if heading:
                    flush(number - 1)
                    level = len(heading[1])
                    outline.heading(level, heading[2] or "", number, number)
                    if level == 1 and not title:
                        title = heading[2] or ""
                    continue
                underline = SETEXT.match(line)
                if (
                    underline
                    and len(paragraph) == 1
                    and not paragraph[0].lstrip().startswith((">", "-", "*", "+", "|"))
                ):
                    level = 1 if underline[1][0] == "=" else 2
                    text = paragraph[0]
                    paragraph = []
                    outline.heading(level, text, number - 1, number)
                    if level == 1 and not title:
                        title = text.strip()
                    continue
        if line:
            if not paragraph:
                first = number
            paragraph.append(line)
        else:
            flush(number - 1)
    flush(len(lines))
    return title.strip()


def read_markdown(data: bytes, name: str) -> Document:
    budget = Budget()
    outline = Outline(budget, numbering="line")
    document = Document()
    try:
        document.title = markdown_outline(decode(data), outline)
    except Full:
        document.truncated = True
    document.units = outline.finish()
    return document


CHARSET = re.compile(rb"""<meta[^>]{0,200}?charset\s*=\s*["']?\s*([A-Za-z0-9_.:-]{1,40})""", re.I)


def decode_html(data: bytes) -> str:
    if data.startswith((codecs.BOM_UTF8, codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)):
        return decode(data)
    declared = CHARSET.search(data[:4096])
    if declared:
        try:
            codec = codecs.lookup(declared[1].decode("ascii"))
        except (LookupError, UnicodeDecodeError):
            codec = None
        if codec is not None and codec.name not in ("utf-16", "utf-32"):
            return data.decode(codec.name, "replace")
    return decode(data)


def html_outline(markup: str, outline: Outline, budget: Budget) -> str:
    """Feed an HTML page to outline; returns the page title."""
    conversion = html_text.convert(markup, "", max_characters=kinds.MAX_TEXT_BYTES)
    text = conversion.text
    title = ""
    if text.startswith("Title: "):
        head, _, text = text.partition("\n")
        title = head[len("Title: ") :].strip()
    if conversion.cut == "size":
        budget.full = True
    markdown_outline(text, outline)
    return title


def read_html(data: bytes, name: str) -> Document:
    budget = Budget()
    outline = Outline(budget, numbering="paragraph")
    document = Document()
    try:
        document.title = html_outline(decode_html(data), outline, budget)
    except Full:
        pass
    document.truncated = budget.full
    document.units = outline.finish()
    return document


# --- CSV -----------------------------------------------------------------------------------

DELIMITERS = (",", ";", "\t", "|")


def table_unit(location: str, rows: list[tuple[int, list[str]]], budget: Budget) -> Unit | None:
    """A table as one unit: its first row is the header, repeated in each passage."""
    rows = [(number, cells) for number, cells in rows if any(cell.strip() for cell in cells)]
    if not rows:
        return None
    lines = []
    for number, cells in rows:
        while cells and not cells[-1].strip():
            cells = cells[:-1]
        line = " | ".join(" ".join(cell.split()) for cell in cells)
        budget.add(line)
        lines.append((number, line))
    header_number, header = lines[0]
    if len(lines) == 1:
        return Unit(location, numbering="row", blocks=[Block(header, header_number, header_number)])
    return Unit(
        location,
        numbering="row",
        prefix=header,
        joiner="\n",
        blocks=[Block(line, number, number) for number, line in lines[1:]],
    )


def read_csv(data: bytes, name: str) -> Document:
    budget = Budget()
    document = Document()
    text = decode(data)
    if name.lower().endswith(".tsv"):
        delimiter = "\t"
    else:
        sample = next((line for line in lines_of(text[:MAX_SNIFF]) if line.strip()), "")
        delimiter = max(DELIMITERS, key=sample.count)
    csv.field_size_limit(kinds.MAX_TEXT_BYTES)
    rows: list[tuple[int, list[str]]] = []
    try:
        for number, row in enumerate(
            csv.reader(io.StringIO(text, newline=""), delimiter=delimiter), 1
        ):
            rows.append((number, row))
            budget.add(" ".join(row))
    except Full:
        document.truncated = True
    except csv.Error as error:
        raise Unreadable(f"damaged CSV ({error})") from None
    try:
        unit = table_unit("", rows, Budget())
    except Full:
        unit = None
    if unit is not None:
        document.units.append(unit)
    return document


# --- Email ---------------------------------------------------------------------------------

HEADERS = ("From", "To", "Cc", "Date", "Subject")
MAX_SUBJECT = 80


def _header(message, name: str) -> str:
    try:
        value = message.get(name)
        return " ".join(str(value).split()) if value is not None else ""
    except Exception:  # a malformed header is left out, the message is kept
        return ""


def _body(message) -> tuple[str, bool]:
    """The message's text and whether it is HTML."""
    try:
        part = message.get_body(preferencelist=("plain", "html"))
    except Exception:
        part = None
    if part is None:
        return "", False
    html = part.get_content_subtype() == "html"
    try:
        content = part.get_content()
    except Exception:
        payload = part.get_payload(decode=True) or b""
        content = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else ""
    return (content if isinstance(content, str) else ""), html


def message_outline(raw: bytes, outline: Outline, budget: Budget) -> str:
    """Feed one email message to outline; returns its subject."""
    message = BytesParser(policy=email.policy.default).parsebytes(raw)
    subject = _header(message, "Subject")
    headers = [f"{name}: {_header(message, name)}" for name in HEADERS if _header(message, name)]
    attachments = []
    try:
        for part in message.iter_attachments():
            filename = part.get_filename()
            if filename:
                attachments.append(" ".join(str(filename).split()))
    except Exception:
        pass
    if attachments:
        headers.append("Attachments (not read): " + ", ".join(attachments))
    if headers:
        outline.paragraph("\n".join(headers))
    body, html = _body(message)
    if html:
        html_outline(body, outline, budget)
    else:
        paragraph: list[str] = []
        for line in lines_of(body):
            line = line.rstrip()
            if line:
                paragraph.append(line)
            elif paragraph:
                outline.paragraph("\n".join(paragraph))
                paragraph = []
        if paragraph:
            outline.paragraph("\n".join(paragraph))
    return subject


def _subject_location(subject: str) -> str:
    subject = " ".join(subject.split())
    if len(subject) > MAX_SUBJECT:
        subject = subject[: MAX_SUBJECT - 1].rstrip() + "…"
    return subject


def read_email(data: bytes, name: str) -> Document:
    budget = Budget()
    document = Document()
    subject = _header(
        BytesParser(policy=email.policy.default).parsebytes(data, headersonly=True), "Subject"
    )
    base = _subject_location(subject) or "message"
    outline = Outline(budget, numbering="", base=base, top=subject, within=base)
    try:
        document.title = message_outline(data, outline, budget)
    except Full:
        document.truncated = True
    document.units = outline.finish()
    return document


# A message starts at "From " at the start of the file or after a blank line.
MBOX_START = re.compile(rb"(?:\A|(?<=\n\n)|(?<=\n\r\n))From ")


def read_mbox(data: bytes, name: str) -> Document:
    budget = Budget()
    document = Document()
    starts = [match.start() for match in MBOX_START.finditer(data)]
    if not starts or starts[0] != 0 and data[: starts[0]].strip():
        raise Unreadable("not a valid mailbox file")
    try:
        for number, (start, end) in enumerate(zip(starts, [*starts[1:], len(data)]), 1):
            raw = data[start:end]
            raw = raw[raw.find(b"\n") + 1 :]  # the "From " separator line
            raw = re.sub(rb"(?m)^>(>*From )", rb"\1", raw)
            subject = _header(
                BytesParser(policy=email.policy.default).parsebytes(raw, headersonly=True),
                "Subject",
            )
            location = f"message {number}"
            if subject:
                location += f" · {_subject_location(subject)}"
            outline = Outline(budget, numbering="", base=location, top=subject, within=location)
            try:
                message_outline(raw, outline, budget)
            finally:
                document.units.extend(outline.finish())
    except Full:
        document.truncated = True
    return document
