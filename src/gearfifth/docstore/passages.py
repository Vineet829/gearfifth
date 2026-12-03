"""Cut a document's structure into passages a person can find again.

A reader turns a document into units: a section under one heading, a page, a
slide, a sheet, or the whole of a plain text file. Each unit holds blocks
(paragraphs, or rows of a table), and each block may carry the number of its
first and last line, row or paragraph.

The rule: passages never cross a unit. Inside a unit, blocks are packed in
order up to MAX_BYTES of UTF-8 text; a block that is too long on its own is
cut at line ends, then at spaces, and only as a last resort inside a word,
never inside a character. There is no overlap: neighbours are shown at display
time instead. A table's header row is repeated at the top of each of its
passages, within the same limit.
"""

from __future__ import annotations

from dataclasses import dataclass, field

MAX_BYTES = 1200  # about 300 tokens at four bytes a token
MAX_HEADING = 80  # characters of one heading kept in a location
MAX_LOCATION = 200  # characters of a location

PLURAL = {"line": "lines", "row": "rows", "paragraph": "paragraphs"}


@dataclass
class Block:
    text: str
    first: int = 0  # number of its first line, row or paragraph; 0 when not numbered
    last: int = 0


@dataclass
class Unit:
    location: str = ""  # the part of the location every passage of the unit shares
    head: str = ""  # heading path or title, searched with extra weight
    numbering: str = ""  # "line", "row" or "paragraph": passages also name their numbers
    blocks: list[Block] = field(default_factory=list)
    prefix: str = ""  # repeated at the top of every passage: a table's header row
    joiner: str = "\n\n"  # between blocks: a blank line between paragraphs, a newline between rows


@dataclass(frozen=True)
class Piece:
    location: str
    head: str
    text: str


def size(text: str) -> int:
    return len(text) if text.isascii() else len(text.encode("utf-8"))


def cut(text: str, limit: int) -> str:
    """The longest start of text within limit bytes that ends on a whole character."""
    if size(text) <= limit:
        return text
    return text.encode("utf-8")[:limit].decode("utf-8", "ignore")


def short_heading(text: str) -> str:
    text = " ".join(text.split())
    return text if len(text) <= MAX_HEADING else text[: MAX_HEADING - 1].rstrip() + "…"


def heading_path(parts: list[str]) -> str:
    """Headings joined outermost first; a long path keeps its innermost headings."""
    parts = [short_heading(part) for part in parts if part.strip()]
    path = " › ".join(parts)
    while len(path) > MAX_LOCATION and len(parts) > 1:
        parts = parts[1:]
        path = "… › " + " › ".join(parts)
    return path[:MAX_LOCATION]


def _numbers(numbering: str, first: int, last: int) -> str:
    if not numbering or first <= 0:
        return ""
    if last <= first:
        return f"{numbering} {first}"
    return f"{PLURAL[numbering]} {first}-{last}"


def _location(unit: Unit, first: int, last: int) -> str:
    numbers = _numbers(unit.numbering, first, last)
    if unit.location and numbers:
        return f"{unit.location}, {numbers}"
    return unit.location or numbers or "text"


def _words(text: str, limit: int) -> list[str]:
    """Cut one line into parts within limit bytes, at spaces where there are any."""
    parts = []
    while size(text) > limit:
        start = cut(text, limit)
        space = start.rfind(" ")
        if space > len(start) // 2:
            start = start[:space]
        parts.append(start)
        text = text[len(start) :].lstrip(" ")
    if text:
        parts.append(text)
    return parts


def _fit(block: Block, limit: int, numbering: str) -> list[Block]:
    """The block as parts within limit bytes, each with its own line numbers."""
    if size(block.text) <= limit:
        return [block]
    by_line = numbering == "line" and block.first > 0
    parts: list[Block] = []
    lines: list[str] = []
    used = 0
    first = last = block.first
    for offset, line in enumerate(block.text.split("\n")):
        number = block.first + offset if by_line else block.first
        pieces = _words(line, limit) or [""]
        for piece in pieces:
            piece_size = size(piece)
            if lines and used + 1 + piece_size > limit:
                parts.append(Block("\n".join(lines), first, last if by_line else block.last))
                lines, used = [], 0
            if not lines:
                first = number
                used = piece_size
            else:
                used += 1 + piece_size
            lines.append(piece)
            last = number
    if lines:
        parts.append(Block("\n".join(lines), first, last if by_line else block.last))
    return [part for part in parts if part.text.strip()]


def split(units: list[Unit], limit: int = MAX_BYTES) -> list[Piece]:
    """Passages of at most limit bytes, in document order."""
    result: list[Piece] = []
    for unit in units:
        prefix = cut(unit.prefix.strip(), limit // 2)
        budget = limit - (size(prefix) + len(unit.joiner) if prefix else 0)
        texts: list[str] = []
        used = first = last = 0

        def flush() -> None:
            nonlocal texts, used
            if texts:
                body = unit.joiner.join(texts)
                text = f"{prefix}{unit.joiner}{body}" if prefix else body
                result.append(Piece(_location(unit, first, last), unit.head, text))
            texts, used = [], 0

        for block in unit.blocks:
            if not block.text.strip():
                continue
            for part in _fit(block, budget, unit.numbering):
                part_size = size(part.text)
                if texts and used + len(unit.joiner) + part_size > budget:
                    flush()
                if not texts:
                    first, used = part.first, part_size
                else:
                    used += len(unit.joiner) + part_size
                texts.append(part.text)
                last = max(last, part.last) if texts[:-1] else part.last
        flush()
    return result
