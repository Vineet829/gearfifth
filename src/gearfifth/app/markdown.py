"""A small Markdown reader for the model's answers. No Qt here.

It turns text into blocks (headings, paragraphs, lists, quotes, tables, rules and
code) and each line of words into spans with a style. It never produces markup:
the window builds its documents from these values with plain-text calls, so
nothing in the model's text can run, load anything or become a link by itself.
A link is a span with an address; it is shown with that address and opened only
when the person clicks it. An image is shown as a link to its address, never
loaded. All text is passed through ``presentation.sanitize`` first.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from .text import shown

# Longer answers are shown as plain text, so a huge reply stays quick to draw.
MARKDOWN_CHARACTERS = 200_000


@dataclass(frozen=True)
class Span:
    text: str
    bold: bool = False
    italic: bool = False
    code: bool = False
    strike: bool = False
    href: str | None = None


@dataclass
class Block:
    kind: str  # heading, paragraph, list, quote, code, rule, table
    spans: list[Span] = field(default_factory=list)
    level: int = 0  # heading level
    ordered: bool = False
    start: int = 1
    items: list[list[Block]] = field(default_factory=list)  # list items
    children: list[Block] = field(default_factory=list)  # quote contents
    language: str = ""
    text: str = ""  # code
    closed: bool = True  # a code fence still open while the answer streams
    rows: list[list[list[Span]]] = field(default_factory=list)  # table cells


_FENCE = re.compile(r"^( {0,3})(`{3,}|~{3,})[ \t]*([^`\s]*)[^`]*$")
_HEADING = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
_RULE = re.compile(r"^ {0,3}([-*_])(?:[ \t]*\1){2,}[ \t]*$")
_QUOTE = re.compile(r"^ {0,3}> ?(.*)$")
_ITEM = re.compile(r"^( *)([-*+]|\d{1,9}[.)])([ \t]+(.*)|[ \t]*$)")
_TABLE_RULE = re.compile(r"^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$")


def parse(text: str) -> list[Block]:
    """Blocks of an answer; the text is made safe first."""
    text = shown(text).replace("\t", "    ")
    if len(text) > MARKDOWN_CHARACTERS:
        return [Block("paragraph", spans=[Span(text)])]
    return _blocks(text.split("\n"))


def _starts_block(line: str) -> bool:
    return bool(
        _FENCE.match(line)
        or _HEADING.match(line)
        or _RULE.match(line)
        or _QUOTE.match(line)
        or _ITEM.match(line)
    )


def _blocks(lines: list[str]) -> list[Block]:
    blocks: list[Block] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        fence = _FENCE.match(line)
        if fence:
            marker, language = fence.group(2), fence.group(3)
            body, index, closed = [], index + 1, False
            indent = len(fence.group(1))
            while index < len(lines):
                stripped = lines[index].strip()
                if stripped.startswith(marker[0] * len(marker)) and not stripped.strip(marker[0]):
                    closed, index = True, index + 1
                    break
                body.append(
                    lines[index][indent:] if lines[index][:indent].isspace() else lines[index]
                )
                index += 1
            blocks.append(Block("code", language=language, text="\n".join(body), closed=closed))
            continue
        if not line.strip():
            index += 1
            continue
        heading = _HEADING.match(line)
        if heading:
            blocks.append(
                Block("heading", spans=inline(heading.group(2) or ""), level=len(heading.group(1)))
            )
            index += 1
            continue
        if _RULE.match(line):
            blocks.append(Block("rule"))
            index += 1
            continue
        if _QUOTE.match(line):
            quoted = []
            while index < len(lines) and (quote := _QUOTE.match(lines[index])):
                quoted.append(quote.group(1))
                index += 1
            blocks.append(Block("quote", children=_blocks(quoted)))
            continue
        if _ITEM.match(line):
            block, index = _list(lines, index)
            blocks.append(block)
            continue
        if "|" in line and index + 1 < len(lines) and _TABLE_RULE.match(lines[index + 1]):
            rows = [_cells(line)]
            index += 2
            while index < len(lines) and "|" in lines[index] and lines[index].strip():
                rows.append(_cells(lines[index]))
                index += 1
            blocks.append(Block("table", rows=rows))
            continue
        paragraph = [line.strip()]
        index += 1
        while index < len(lines) and lines[index].strip() and not _starts_block(lines[index]):
            paragraph.append(lines[index].strip())
            index += 1
        blocks.append(Block("paragraph", spans=inline("\n".join(paragraph))))
    return blocks


def _cells(line: str) -> list[list[Span]]:
    line = line.strip()
    if line.startswith("|"):
        line = line[1:]
    if line.endswith("|") and not line.endswith("\\|"):
        line = line[:-1]
    return [inline(cell.strip()) for cell in re.split(r"(?<!\\)\|", line)]


def _list(lines: list[str], index: int) -> tuple[Block, int]:
    first = _ITEM.match(lines[index])
    indent = len(first.group(1))
    ordered = first.group(2)[0].isdigit()
    start = int(first.group(2)[:-1]) if ordered else 1
    items: list[list[str]] = []
    while index < len(lines):
        line = lines[index]
        item = _ITEM.match(line)
        if item and len(item.group(1)) <= indent + 1 and item.group(2)[0].isdigit() == ordered:
            content = len(item.group(1)) + len(item.group(2)) + 1
            items.append([item.group(4) or ""])
            index += 1
            # The item's other lines: indented ones, and plain lines that follow it.
            while index < len(lines):
                follow = lines[index]
                if not follow.strip():
                    after = lines[index + 1] if index + 1 < len(lines) else ""
                    if after.strip() and len(after) - len(after.lstrip()) >= content:
                        items[-1].append("")
                        index += 1
                        continue
                    break
                depth = len(follow) - len(follow.lstrip())
                if depth >= content:
                    items[-1].append(follow[content:])
                elif depth > indent and _ITEM.match(follow):
                    items[-1].append(follow[min(depth, content) :])
                elif not _starts_block(follow) and depth > indent:
                    items[-1].append(follow.strip())
                elif not _starts_block(follow) and items[-1][-1].strip():
                    items[-1].append(follow.strip())
                else:
                    break
                index += 1
            continue
        if not line.strip():
            after = lines[index + 1] if index + 1 < len(lines) else ""
            follow = _ITEM.match(after)
            if follow and len(follow.group(1)) <= indent + 1:
                index += 1
                continue
        break
    return Block(
        "list", ordered=ordered, start=start, items=[_blocks(item) for item in items]
    ), index


_URL_END = ".,;:!?'\")]*_~"
_INLINE = re.compile(
    r"(?P<escape>\\[\\`*_{}\[\]()#+\-.!|~<>])"
    r"|(?P<code>`+)"
    r"|(?P<image>!\[(?P<alt>[^\]\n]*)\]\((?P<src>[^()\s]+)(?:\s+\"[^\"\n]*\")?\))"
    r"|(?P<link>\[(?P<label>(?:[^\[\]\n]|\[[^\[\]\n]*\])+)\]\((?P<href>[^()\s]+)(?:\s+\"[^\"\n]*\")?\))"
    r"|(?P<auto><(?P<autohref>(?:https?|mailto):[^<>\s]+)>)"
    r"|(?P<url>(?<![\w/])(?:https?://|www\.)[^\s<>`]+)"
    r"|(?P<strong>\*\*|__)"
    r"|(?P<strike>~~)"
    r"|(?P<em>\*|_)"
)


def inline(text: str, style: dict | None = None) -> list[Span]:
    """Spans of one paragraph's words; ``style`` is what surrounds them."""
    style = dict(style or {})
    spans: list[Span] = []
    plain: list[str] = []

    def flush():
        if plain:
            spans.append(Span("".join(plain), **style))
            plain.clear()

    position = 0
    while position < len(text):
        match = _INLINE.search(text, position)
        if match is None:
            plain.append(text[position:])
            break
        plain.append(text[position : match.start()])
        position = match.end()
        kind = match.lastgroup
        if kind == "escape":
            plain.append(match.group()[1])
        elif kind == "code":
            ticks = match.group("code")
            end = text.find(ticks, position)
            while end >= 0 and text[end + len(ticks) : end + len(ticks) + 1] == "`":
                end = text.find(ticks, end + len(ticks) + 1)
            if end < 0:
                plain.append(ticks)
                continue
            flush()
            body = text[position:end].replace("\n", " ")
            if body.startswith(" ") and body.endswith(" ") and body.strip():
                body = body[1:-1]
            spans.append(Span(body, **{**style, "code": True}))
            position = end + len(ticks)
        elif kind == "image":
            flush()
            alt = match.group("alt") or "image"
            spans.append(Span(f"[image: {alt}]", **{**style, "href": match.group("src")}))
        elif kind == "link":
            flush()
            href = match.group("href")
            spans.extend(inline(match.group("label"), {**style, "href": href}))
        elif kind == "auto":
            flush()
            href = match.group("autohref")
            spans.append(Span(href, **{**style, "href": href}))
        elif kind == "url":
            address = match.group("url")
            kept = address.rstrip(_URL_END)
            # A closing bracket that the address opened stays with it.
            while address[len(kept) : len(kept) + 1] == ")" and kept.count("(") > kept.count(")"):
                kept += ")"
            position = match.start() + len(kept)
            flush()
            href = kept if "://" in kept else "https://" + kept
            spans.append(Span(kept, **{**style, "href": style.get("href") or href}))
        else:
            marker = match.group()
            name = {"strong": "bold", "strike": "strike", "em": "italic"}[kind]
            end = _closing(text, position, marker)
            if end is None or (marker[0] == "_" and _inside_word(text, match.start(), end, marker)):
                plain.append(marker)
                continue
            flush()
            spans.extend(inline(text[position:end], {**style, name: True}))
            position = end + len(marker)
    flush()
    return [span for span in spans if span.text]


def _closing(text: str, start: int, marker: str) -> int | None:
    """Where an emphasis that opens just before ``start`` closes, or None."""
    if start >= len(text) or text[start].isspace():
        return None
    index = start
    while True:
        index = text.find(marker, index + 1)
        if index < 0:
            return None
        if text[index - 1] == "\\":
            continue
        if len(marker) == 1 and text[index + 1 : index + 2] == marker:
            # "**" closes a strong span, not this one.
            index += 1
            continue
        if not text[index - 1].isspace():
            return index


def _inside_word(text: str, start: int, end: int, marker: str) -> bool:
    """Underscores inside words, as in snake_case names, are not emphasis."""
    before = text[start - 1] if start > 0 else " "
    after = text[end + len(marker)] if end + len(marker) < len(text) else " "
    return before.isalnum() or after.isalnum()


def plain_text(blocks: list[Block]) -> str:
    """The words of blocks without styling, for copying and tests."""
    parts = []
    for block in blocks:
        if block.kind == "code":
            parts.append(block.text)
        elif block.kind in {"heading", "paragraph"}:
            parts.append("".join(span.text for span in block.spans))
        elif block.kind == "list":
            parts.extend(plain_text(item) for item in block.items)
        elif block.kind == "quote":
            parts.append(plain_text(block.children))
        elif block.kind == "table":
            parts.extend(
                " | ".join("".join(span.text for span in cell) for cell in row)
                for row in block.rows
            )
    return "\n".join(parts)
