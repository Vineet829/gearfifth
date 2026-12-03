"""Readers for Word, Excel, PowerPoint, OpenDocument and EPUB: ZIP archives of XML.

Only the standard library is used: zipfile for the archive and expat for the
XML, as a stream, so a large sheet is never held as a tree. Safety bounds:

- An XML part with a document type declaration or an entity declaration is
  refused: these formats never need one, and refusing it rules out entity
  expansion whatever the Expat version.
- Each member is read up to MAX_MEMBER_BYTES and all members of one file up to
  MAX_ARCHIVE_BYTES, counted as they expand, whatever the archive claims; an
  archive with more than MAX_MEMBERS entries is refused. Member names are
  never used as paths: nothing is written to disk.
- An encrypted member or a password-protected Office file is left out; no
  password is tried.
"""

from __future__ import annotations

import io
import posixpath
import re
import zipfile
from datetime import datetime, timedelta
from urllib.parse import unquote
from xml.parsers import expat

from . import kinds
from .formats import (
    Budget,
    Document,
    Full,
    Outline,
    Unreadable,
    decode_html,
    html_outline,
    table_unit,
)
from .passages import Block, Unit

OLE_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"
REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


class Archive:
    """A ZIP archive read with bounds; see the module notes."""

    def __init__(self, data: bytes, display: str):
        self.display = display
        try:
            self.zip = zipfile.ZipFile(io.BytesIO(data))
            infos = self.zip.infolist()
        except (zipfile.BadZipFile, zipfile.LargeZipFile, ValueError, EOFError) as error:
            if data.startswith(OLE_MAGIC):
                raise Unreadable(
                    "password-protected, or an older format saved under a new name"
                ) from error
            raise Unreadable(f"damaged or not a valid {display} file") from error
        if len(infos) > kinds.MAX_MEMBERS:
            raise Unreadable(f"has more than {kinds.MAX_MEMBERS:,} parts")
        self.members = {info.filename: info for info in infos}
        self.folded = {info.filename.lower(): info for info in infos}
        self.used = 0

    def has(self, name: str) -> bool:
        return name in self.members or name.lower() in self.folded

    def read(self, name: str) -> bytes | None:
        """A member's bytes, or None when there is no such member."""
        info = self.members.get(name) or self.folded.get(name.lower())
        if info is None:
            return None
        if info.flag_bits & 0x1:
            raise Unreadable("password-protected")
        if info.file_size > kinds.MAX_MEMBER_BYTES:
            raise Unreadable(
                f"a part expands to more than {kinds.megabytes(kinds.MAX_MEMBER_BYTES)}"
            )
        try:
            with self.zip.open(info) as stream:
                data = stream.read(kinds.MAX_MEMBER_BYTES + 1)
        except NotImplementedError as error:
            raise Unreadable("uses a compression method that cannot be read") from error
        except (zipfile.BadZipFile, EOFError, OSError, ValueError) as error:
            raise Unreadable(f"damaged or not a valid {self.display} file") from error
        except RuntimeError as error:  # zipfile's "password required"
            raise Unreadable("password-protected") from error
        if len(data) > kinds.MAX_MEMBER_BYTES:
            raise Unreadable(
                f"a part expands to more than {kinds.megabytes(kinds.MAX_MEMBER_BYTES)}"
            )
        self.used += len(data)
        if self.used > kinds.MAX_ARCHIVE_BYTES:
            raise Unreadable(f"expands to more than {kinds.megabytes(kinds.MAX_ARCHIVE_BYTES)}")
        return data


def _refuse(*_) -> None:
    raise Unreadable("contains an XML document type declaration, which is refused for safety")


def scan(data: bytes, start=None, end=None, text=None, *, part: str = "") -> None:
    """Stream XML events: start(name, attrs), end(name), text(characters).

    Names are "namespace local" (a space between), or just "local" without a
    namespace; attribute names likewise.
    """
    parser = expat.ParserCreate(namespace_separator=" ")
    parser.StartDoctypeDeclHandler = _refuse
    parser.EntityDeclHandler = _refuse
    parser.SetParamEntityParsing(expat.XML_PARAM_ENTITY_PARSING_NEVER)
    parser.buffer_text = True
    if start:
        parser.StartElementHandler = start
    if end:
        parser.EndElementHandler = end
    if text:
        parser.CharacterDataHandler = text
    try:
        parser.Parse(data, True)
    except expat.ExpatError as error:
        raise Unreadable(f"damaged XML in {part or 'the file'} ({error})") from None


def local(name: str) -> str:
    return name.rpartition(" ")[2]


def attribute(attrs: dict, name: str, namespace: str | None = None) -> str | None:
    """An attribute by local name; with namespace, only in that namespace."""
    if namespace is not None:
        return attrs.get(f"{namespace} {name}")
    for key, value in attrs.items():
        if local(key) == name:
            return value
    return None


def relationships(archive: Archive, part: str) -> dict[str, tuple[str, str]]:
    """The relationships of part: id -> (type, target member name)."""
    folder, name = posixpath.split(part)
    data = archive.read(posixpath.join(folder, "_rels", name + ".rels"))
    result: dict[str, tuple[str, str]] = {}
    if data is None:
        return result

    def start(element, attrs):
        if local(element) == "Relationship" and attrs.get("TargetMode") != "External":
            target = attrs.get("Target", "")
            member = (
                target.lstrip("/") if target.startswith("/") else posixpath.join(folder, target)
            )
            result[attrs.get("Id", "")] = (attrs.get("Type", ""), posixpath.normpath(member))

    scan(data, start, part=part)
    return result


def core_title(archive: Archive, member: str = "docProps/core.xml") -> str:
    """The title in an Office or OpenDocument metadata part."""
    data = archive.read(member)
    if data is None:
        return ""
    pieces: list[str] = []
    depth = [0]

    def start(name, attrs):
        if local(name) == "title":
            depth[0] += 1

    def end(name):
        if local(name) == "title":
            depth[0] -= 1

    def text(characters):
        if depth[0] > 0 and len(pieces) < 200:
            pieces.append(characters)

    scan(data, start, end, text, part=member)
    return " ".join("".join(pieces).split())


class Paragraphs:
    """Collects the text of paragraphs as an XML stream passes, nested ones apart.

    The caller says when a paragraph starts and ends; text and breaks between
    go to the innermost open paragraph.
    """

    def __init__(self, budget: Budget):
        self.budget = budget
        self.stack: list[list[str]] = []

    def open(self) -> None:
        self.stack.append([])

    def add(self, text: str) -> None:
        if self.stack:
            self.stack[-1].append(text)

    def close(self) -> str:
        text = "".join(self.stack.pop()) if self.stack else ""
        text = "\n".join(" ".join(line.split()) for line in text.split("\n")).strip()
        if text:
            self.budget.add(text)
        return text


# --- Word ------------------------------------------------------------------------------------

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
HEADING_NAME = re.compile(r"heading\s*([1-9])$", re.I)


def _word_levels(archive: Archive) -> dict[str, int]:
    """Paragraph style id -> heading level, from the styles part; Title is level 0."""
    data = archive.read("word/styles.xml")
    levels: dict[str, int] = {}
    if data is None:
        return levels
    current: dict[str, str | None] = {}

    def start(name, attrs):
        name = local(name)
        if name == "style":
            current.clear()
            current["id"] = attribute(attrs, "styleId", W)
        elif name == "name" and "id" in current:
            current["name"] = attribute(attrs, "val", W)
        elif name == "outlineLvl" and "id" in current:
            current["outline"] = attribute(attrs, "val", W)

    def end(name):
        if local(name) != "style" or not current.get("id"):
            return
        level = _level(current.get("name") or "", current.get("outline"))
        if level is not None:
            levels[current["id"]] = level

    scan(data, start, end, part="word/styles.xml")
    return levels


def _level(name: str, outline: str | None) -> int | None:
    if outline is not None and outline.isdigit() and int(outline) < 9:
        return int(outline) + 1
    match = HEADING_NAME.match(name.strip())
    if match:
        return int(match[1])
    if name.strip().lower() == "title":
        return 0
    return None


def read_docx(data: bytes, name: str) -> Document:
    archive = Archive(data, "Word")
    document = Document()
    budget = Budget()
    body = archive.read("word/document.xml")
    if body is None:
        raise Unreadable("damaged or not a valid Word file")
    levels = _word_levels(archive)
    document.title = core_title(archive)
    outline = Outline(budget, numbering="paragraph")
    paragraphs = Paragraphs(budget)
    styles: list[int | None] = []  # the heading level of each open paragraph
    cells: list[list[str]] = []  # paragraphs of each open table cell
    rows: list[list[str]] = []  # cells of each open table row
    state = {"text": 0, "properties": 0}

    def emit(text: str, level: int | None) -> None:
        if cells:
            cells[-1].append(text)
        elif level is not None:
            outline.heading(level, text)
        else:
            outline.paragraph(text)

    def start(element, attrs):
        name = local(element)
        if name == "p":
            paragraphs.open()
            styles.append(None)
        elif name == "pPr":
            state["properties"] += 1
        elif name == "t":
            state["text"] += 1
        elif state["properties"]:
            if name == "pStyle" and styles:
                style = attribute(attrs, "val", W) or ""
                styles[-1] = levels.get(style, _level(style, None))
            elif name == "outlineLvl" and styles:
                styles[-1] = _level("", attribute(attrs, "val", W))
        elif name == "tab":
            paragraphs.add("\t")
        elif name in ("br", "cr"):
            paragraphs.add("\n")
        elif name == "noBreakHyphen":
            paragraphs.add("-")
        elif name == "tr":
            rows.append([])
        elif name == "tc":
            cells.append([])

    def end(element):
        name = local(element)
        if name == "p":
            level = styles.pop() if styles else None
            text = paragraphs.close()
            if text:
                emit(text, level)
        elif name == "pPr":
            state["properties"] -= 1
        elif name == "t":
            state["text"] -= 1
        elif name == "tc" and cells:
            cell = " ".join(cells.pop())
            if rows:
                rows[-1].append(cell)
        elif name == "tr" and rows:
            line = " | ".join(rows.pop())
            if line.strip(" |"):
                budget.add(line)
                emit(line, None)

    def text(characters):
        if state["text"]:
            paragraphs.add(characters)

    try:
        scan(body, start, end, text, part="word/document.xml")
    except Full:
        document.truncated = True
    document.units = outline.finish()
    return document


# --- Excel -----------------------------------------------------------------------------------

# Built-in number formats that show a date or a time, East Asian ones included.
DATE_FORMATS = frozenset([*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59)])
QUOTED_FORMAT = re.compile(r'"[^"]*"|\[[^\]]*\]|\\.')
CELL_COLUMN = re.compile(r"([A-Za-z]{1,3})")
MAX_COLUMNS = 16_384


def _column(reference: str | None, previous: int) -> int:
    if reference:
        match = CELL_COLUMN.match(reference)
        if match:
            number = 0
            for letter in match[1].upper():
                number = number * 26 + ord(letter) - 64
            return number - 1
    return previous + 1


def _number(value: str) -> str:
    try:
        number = float(value)
    except ValueError:
        return value
    if number != number or number in (float("inf"), float("-inf")):
        return value
    if number.is_integer() and abs(number) < 1e15:
        return str(int(number))
    return f"{number:.10g}"


def _date(value: str, base: datetime) -> str:
    try:
        serial = float(value)
        moment = base + timedelta(days=serial)
    except (ValueError, OverflowError):
        return value
    if serial < 1:
        return moment.strftime("%H:%M")
    if abs(serial - int(serial)) < 1e-9:
        return moment.strftime("%Y-%m-%d")
    return moment.strftime("%Y-%m-%d %H:%M")


def _excel_styles(archive: Archive) -> set[int]:
    """The indexes of cell formats that show a date or a time."""
    data = archive.read("xl/styles.xml")
    if data is None:
        return set()
    custom: dict[int, str] = {}
    formats: list[int] = []
    inside = {"cellXfs": 0}

    def start(element, attrs):
        name = local(element)
        if name == "numFmt":
            identifier = attribute(attrs, "numFmtId") or ""
            if identifier.isdigit():
                custom[int(identifier)] = attribute(attrs, "formatCode") or ""
        elif name == "cellXfs":
            inside["cellXfs"] += 1
        elif name == "xf" and inside["cellXfs"]:
            identifier = attribute(attrs, "numFmtId") or "0"
            formats.append(int(identifier) if identifier.isdigit() else 0)

    def end(element):
        if local(element) == "cellXfs":
            inside["cellXfs"] -= 1

    scan(data, start, end, part="xl/styles.xml")

    def is_date(identifier: int) -> bool:
        if identifier in DATE_FORMATS:
            return True
        code = QUOTED_FORMAT.sub("", custom.get(identifier, "")).lower()
        return bool(code) and bool(re.search(r"[dy]|h|m{3,}|ss", code))

    return {index for index, identifier in enumerate(formats) if is_date(identifier)}


def _shared_strings(archive: Archive, budget: Budget) -> list[str]:
    data = archive.read("xl/sharedStrings.xml")
    strings: list[str] = []
    if data is None:
        return strings
    pieces: list[str] = []
    state = {"t": 0, "phonetic": 0}

    def start(element, attrs):
        name = local(element)
        if name == "si":
            pieces.clear()
        elif name == "t":
            state["t"] += 1
        elif name == "rPh":
            state["phonetic"] += 1

    def end(element):
        name = local(element)
        if name == "si":
            value = "".join(pieces)
            budget.add(value)
            strings.append(value)
        elif name == "t":
            state["t"] -= 1
        elif name == "rPh":
            state["phonetic"] -= 1

    def text(characters):
        if state["t"] and not state["phonetic"]:
            pieces.append(characters)

    scan(data, start, end, text, part="xl/sharedStrings.xml")
    return strings


def read_xlsx(data: bytes, name: str) -> Document:
    archive = Archive(data, "Excel")
    document = Document()
    budget = Budget()
    workbook = archive.read("xl/workbook.xml")
    if workbook is None:
        raise Unreadable("damaged or not a valid Excel file")
    sheets: list[tuple[str, str]] = []
    settings = {"date1904": False}

    def start(element, attrs):
        tag = local(element)
        if tag == "sheet":
            sheets.append((attribute(attrs, "name") or "", attribute(attrs, "id", REL) or ""))
        elif tag == "workbookPr":
            settings["date1904"] = (attribute(attrs, "date1904") or "").lower() in ("1", "true")

    scan(workbook, start, part="xl/workbook.xml")
    links = relationships(archive, "xl/workbook.xml")
    document.title = core_title(archive)
    base = datetime(1904, 1, 1) if settings["date1904"] else datetime(1899, 12, 30)
    try:
        shared = _shared_strings(archive, Budget())
        dates = _excel_styles(archive)
        for sheet_name, link in sheets:
            kind, member = links.get(link, ("", ""))
            if not member or not kind.endswith("/worksheet"):
                continue
            part = archive.read(member)
            if part is None:
                continue
            rows = _sheet_rows(part, member, shared, dates, base, budget)
            unit = _table(f"sheet {sheet_name}".strip(), rows)
            if unit is not None:
                document.units.append(unit)
    except Full:
        document.truncated = True
    return document


def _table(location: str, rows: list[tuple[int, list[str]]]) -> Unit | None:
    # The rows were counted against the file's budget as they were read.
    return table_unit(location, rows, Budget(limit=1 << 62))


def _sheet_rows(
    data: bytes, part: str, shared: list[str], dates: set[int], base: datetime, budget: Budget
) -> list[tuple[int, list[str]]]:
    rows: list[tuple[int, list[str]]] = []
    state: dict = {"row": None, "number": 0, "column": -1, "cell": None, "value": [], "in": None}

    def start(element, attrs):
        name = local(element)
        if name == "row":
            reference = attribute(attrs, "r") or ""
            state["number"] = int(reference) if reference.isdigit() else state["number"] + 1
            state["row"] = {}
            state["column"] = -1
        elif name == "c" and state["row"] is not None:
            state["column"] = _column(attribute(attrs, "r"), state["column"])
            style = attribute(attrs, "s") or ""
            state["cell"] = (attribute(attrs, "t") or "n", int(style) if style.isdigit() else -1)
            state["value"] = []
        elif name in ("v", "t") and state["cell"] is not None:
            state["in"] = name

    def end(element):
        name = local(element)
        if name in ("v", "t"):
            state["in"] = None
        elif name == "c" and state["cell"] is not None:
            kind, style = state["cell"]
            raw = "".join(state["value"])
            if kind == "s":
                index = int(raw) if raw.strip().isdigit() else -1
                value = shared[index] if 0 <= index < len(shared) else ""
            elif kind == "b":
                value = "TRUE" if raw.strip() == "1" else "FALSE"
            elif kind in ("str", "inlineStr", "e"):
                value = raw
            elif style in dates:
                value = _date(raw, base)
            else:
                value = _number(raw)
            if value.strip() and 0 <= state["column"] < MAX_COLUMNS:
                state["row"][state["column"]] = value
            state["cell"] = None
        elif name == "row" and state["row"] is not None:
            cells = state["row"]
            if cells:
                width = max(cells) + 1
                values = [cells.get(index, "") for index in range(width)]
                budget.add(" ".join(values))
                rows.append((state["number"], values))
            state["row"] = None

    def text(characters):
        if state["in"] is not None:
            state["value"].append(characters)

    scan(data, start, end, text, part=part)
    return rows


# --- PowerPoint ------------------------------------------------------------------------------

P = "http://schemas.openxmlformats.org/presentationml/2006/main"
NOT_NOTES = frozenset({"sldNum", "sldImg", "dt", "ftr", "hdr"})


def _slide_text(data: bytes, part: str, budget: Budget, notes: bool) -> tuple[str, list[str]]:
    """A slide's title and its other paragraphs; table rows joined with " | "."""
    paragraphs = Paragraphs(budget)
    shapes: list[dict] = []
    title: list[str] = []
    body: list[str] = []
    rows: list[list[str]] = []
    cells: list[list[str]] = []
    state = {"t": 0}

    def start(element, attrs):
        name = local(element)
        if name == "sp":
            shapes.append({"kind": None})
        elif name == "ph" and shapes:
            shapes[-1]["kind"] = attribute(attrs, "type") or "body"
        elif name == "p" and element.startswith("http://schemas.openxmlformats.org/drawingml"):
            paragraphs.open()
        elif name == "t":
            state["t"] += 1
        elif name == "br":
            paragraphs.add("\n")
        elif name == "tr":
            rows.append([])
        elif name == "tc":
            cells.append([])

    def end(element):
        name = local(element)
        if name == "sp" and shapes:
            shapes.pop()
        elif name == "t":
            state["t"] -= 1
        elif name == "p" and element.startswith("http://schemas.openxmlformats.org/drawingml"):
            text = paragraphs.close()
            if not text:
                return
            kind = shapes[-1]["kind"] if shapes else None
            if cells:
                cells[-1].append(text)
            elif kind in ("title", "ctrTitle") and not notes:
                title.append(text)
            elif not (notes and kind in NOT_NOTES):
                body.append(text)
        elif name == "tc" and cells:
            cell = " ".join(cells.pop())
            if rows:
                rows[-1].append(cell)
        elif name == "tr" and rows:
            line = " | ".join(rows.pop())
            if line.strip(" |"):
                body.append(line)

    def text(characters):
        if state["t"]:
            paragraphs.add(characters)

    scan(data, start, end, text, part=part)
    return " ".join(title), body


def read_pptx(data: bytes, name: str) -> Document:
    archive = Archive(data, "PowerPoint")
    document = Document()
    budget = Budget()
    presentation = archive.read("ppt/presentation.xml")
    if presentation is None:
        raise Unreadable("damaged or not a valid PowerPoint file")
    order: list[str] = []

    def start(element, attrs):
        if local(element) == "sldId":
            order.append(attribute(attrs, "id", REL) or "")

    scan(presentation, start, part="ppt/presentation.xml")
    links = relationships(archive, "ppt/presentation.xml")
    members = [links[link][1] for link in order if link in links]
    if not members:  # no slide list: the slide parts in number order
        members = sorted(
            (
                member
                for member in archive.members
                if re.fullmatch(r"ppt/slides/slide\d+\.xml", member)
            ),
            key=lambda member: int(re.sub(r"\D", "", member)),
        )
    document.title = core_title(archive)
    try:
        for number, member in enumerate(members, 1):
            part = archive.read(member)
            if part is None:
                continue
            title, body = _slide_text(part, member, budget, notes=False)
            for kind, target in relationships(archive, member).values():
                if kind.endswith("/notesSlide"):
                    notes = archive.read(target)
                    if notes is not None:
                        _, lines = _slide_text(notes, target, budget, notes=True)
                        if lines:
                            body.append("Notes: " + "\n".join(lines))
            blocks = [Block(text) for text in ([title] if title else []) + body]
            if blocks:
                document.units.append(Unit(f"slide {number}", head=title, blocks=blocks))
    except Full:
        document.truncated = True
    return document


# --- OpenDocument ----------------------------------------------------------------------------

TEXT = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
TABLE = "urn:oasis:names:tc:opendocument:xmlns:table:1.0"
DRAW = "urn:oasis:names:tc:opendocument:xmlns:drawing:1.0"
PRESENTATION = "urn:oasis:names:tc:opendocument:xmlns:presentation:1.0"
OFFICE = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
MAX_REPEAT = 100  # copies of a repeated non-empty cell or row that are kept


def _repeat(attrs: dict, name: str) -> int:
    value = attribute(attrs, name, TABLE) or "1"
    return max(1, int(value)) if value.isdigit() else 1


def read_opendocument(data: bytes, name: str) -> Document:
    archive = Archive(data, "OpenDocument")
    document = Document()
    budget = Budget()
    mimetype = (archive.read("mimetype") or b"").decode("ascii", "replace").strip()
    lowered = name.lower()
    if "spreadsheet" in mimetype or (not mimetype and lowered.endswith(".ods")):
        mode = "sheets"
    elif "presentation" in mimetype or (not mimetype and lowered.endswith(".odp")):
        mode = "slides"
    else:
        mode = "text"
    content = archive.read("content.xml")
    if content is None:
        raise Unreadable("damaged or not a valid OpenDocument file")
    document.title = core_title(archive, "meta.xml")
    outline = Outline(budget, numbering="paragraph")
    paragraphs = Paragraphs(budget)
    levels: list[int | None] = []
    cells: list[list[str]] = []
    rows: list[list[str]] = []
    row_repeats: list[int] = []
    cell_repeats: list[int] = []
    tables: list[dict] = []  # each open table: name, rows, and the next row number
    frames: list[bool] = []  # each open drawing frame: whether it holds a slide title
    slide: dict = {"number": 0, "unit": None, "notes": 0, "title": 0}
    state = {"skip": 0}

    def emit(text: str, level: int | None) -> None:
        if cells:
            cells[-1].append(text)
        elif mode == "slides":
            unit = slide["unit"]
            if unit is not None:
                if slide["title"] and not slide["notes"] and not unit.head:
                    unit.head = text
                unit.blocks.append(Block(("Notes: " if slide["notes"] else "") + text))
        elif level is not None:
            outline.heading(level, text)
        else:
            outline.paragraph(text)

    def start(element, attrs):
        name = local(element)
        namespace = element.rpartition(" ")[0]
        if state["skip"]:
            state["skip"] += 1
            return
        if namespace == OFFICE and name == "annotation":
            state["skip"] = 1
        elif namespace == TEXT and name in ("p", "h"):
            paragraphs.open()
            level = attribute(attrs, "outline-level", TEXT) if name == "h" else None
            levels.append(int(level) if level and level.isdigit() else (1 if name == "h" else None))
        elif namespace == TEXT and name == "s":
            count = attribute(attrs, "c", TEXT) or "1"
            paragraphs.add(" " * min(int(count) if count.isdigit() else 1, 100))
        elif namespace == TEXT and name == "tab":
            paragraphs.add("\t")
        elif namespace == TEXT and name == "line-break":
            paragraphs.add("\n")
        elif namespace == TABLE and name == "table":
            tables.append({"name": attribute(attrs, "name", TABLE) or "", "rows": [], "next": 1})
        elif namespace == TABLE and name == "table-row":
            rows.append([])
            row_repeats.append(_repeat(attrs, "number-rows-repeated"))
        elif namespace == TABLE and name in ("table-cell", "covered-table-cell"):
            cells.append([])
            cell_repeats.append(_repeat(attrs, "number-columns-repeated"))
        elif namespace == DRAW and name == "page" and mode == "slides":
            slide["number"] += 1
            title = attribute(attrs, "name", DRAW) or ""
            # Generated page names ("page1") are not titles.
            head = "" if re.fullmatch(r"page\d+", title) else title
            slide["unit"] = Unit(f"slide {slide['number']}", head=head)
            document.units.append(slide["unit"])
        elif namespace == PRESENTATION and name == "notes":
            slide["notes"] += 1
        elif namespace == DRAW and name == "frame":
            title = attribute(attrs, "class", PRESENTATION) == "title"
            frames.append(title)
            slide["title"] += title

    def end(element):
        name = local(element)
        namespace = element.rpartition(" ")[0]
        if state["skip"]:
            state["skip"] -= 1
            return
        if namespace == TEXT and name in ("p", "h"):
            level = levels.pop() if levels else None
            text = paragraphs.close()
            if text:
                emit(text, level)
        elif namespace == TABLE and name in ("table-cell", "covered-table-cell") and cells:
            cell = " ".join(cells.pop())
            repeat = cell_repeats.pop() if cell_repeats else 1
            if rows:
                rows[-1].extend([cell] * min(repeat, MAX_REPEAT))
        elif namespace == TABLE and name == "table-row" and rows:
            values = rows.pop()
            repeat = row_repeats.pop() if row_repeats else 1
            while values and not values[-1]:
                values.pop()
            table = tables[-1] if tables else None
            if table is None:
                return
            if values and mode == "sheets" and not cells:
                for copy in range(min(repeat, MAX_REPEAT)):
                    budget.add(" ".join(values))
                    table["rows"].append((table["next"] + copy, values))
            elif values:
                emit(" | ".join(values), None)
            table["next"] += repeat
        elif namespace == TABLE and name == "table" and tables:
            table = tables.pop()
            if mode == "sheets" and not tables:
                unit = _table(f"sheet {table['name']}".strip(), table["rows"])
                if unit is not None:
                    document.units.append(unit)
        elif namespace == DRAW and name == "page":
            slide["unit"] = None
        elif namespace == PRESENTATION and name == "notes":
            slide["notes"] -= 1
        elif namespace == DRAW and name == "frame" and frames:
            slide["title"] -= frames.pop()

    def text(characters):
        if not state["skip"]:
            paragraphs.add(characters)

    try:
        scan(content, start, end, text, part="content.xml")
    except Full:
        document.truncated = True
    if mode == "text":
        document.units = outline.finish()
    else:
        document.units = [unit for unit in document.units if unit.blocks]
    return document


# --- EPUB ------------------------------------------------------------------------------------

ENCRYPTION = "http://www.w3.org/2001/04/xmlenc#"
FONT_OBFUSCATION = (
    "http://www.idpf.org/2008/embedding",
    "http://ns.adobe.com/pdf/enc#RC",
)


def read_epub(data: bytes, name: str) -> Document:
    archive = Archive(data, "EPUB")
    document = Document()
    budget = Budget()
    container = archive.read("META-INF/container.xml")
    if container is None:
        raise Unreadable("damaged or not a valid EPUB file")
    roots: list[str] = []

    def container_start(element, attrs):
        if local(element) == "rootfile" and attribute(attrs, "full-path"):
            roots.append(attribute(attrs, "full-path") or "")

    scan(container, container_start, part="META-INF/container.xml")
    if not roots:
        raise Unreadable("damaged or not a valid EPUB file")
    package = roots[0]
    opf = archive.read(package)
    if opf is None:
        raise Unreadable("damaged or not a valid EPUB file")
    _refuse_drm(archive)
    folder = posixpath.dirname(package)
    manifest: dict[str, str] = {}
    spine: list[str] = []
    title: list[str] = []
    state = {"title": 0}

    def start(element, attrs):
        tag = local(element)
        if tag == "item":
            href = unquote(attribute(attrs, "href") or "")
            manifest[attribute(attrs, "id") or ""] = posixpath.normpath(
                posixpath.join(folder, href)
            )
        elif tag == "itemref":
            spine.append(attribute(attrs, "idref") or "")
        elif tag == "title" and not title:
            state["title"] += 1

    def end(element):
        if local(element) == "title" and state["title"]:
            state["title"] -= 1

    def text(characters):
        if state["title"]:
            title.append(characters)

    scan(opf, start, end, text, part=package)
    document.title = " ".join("".join(title).split())
    chapter = 0
    try:
        for idref in spine:
            member = manifest.get(idref)
            part = archive.read(member) if member else None
            if part is None:
                continue
            chapter += 1
            outline = Outline(budget, numbering="", base=f"chapter {chapter}", top=document.title)
            html_outline(decode_html(part), outline, budget)
            if budget.full:
                raise Full()
            document.units.extend(outline.finish())
    except Full:
        document.truncated = True
    return document


def _refuse_drm(archive: Archive) -> None:
    """Refuse a book whose text is encrypted; obfuscated fonts alone are fine."""
    data = archive.read("META-INF/encryption.xml")
    if data is None:
        return
    methods: list[str] = []
    targets: list[str] = []

    def start(element, attrs):
        name = local(element)
        if name == "EncryptionMethod":
            methods.append(attribute(attrs, "Algorithm") or "")
        elif name == "CipherReference":
            targets.append(attribute(attrs, "URI") or "")

    scan(data, start, part="META-INF/encryption.xml")
    fonts = (".otf", ".ttf", ".woff", ".woff2")
    if any(method not in FONT_OBFUSCATION for method in methods) and not all(
        target.lower().endswith(fonts) for target in targets
    ):
        raise Unreadable("DRM-protected")
