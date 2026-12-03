"""Write small, valid documents of each format with the standard library only.

Office, OpenDocument and EPUB files are ZIP archives of XML; these writers put
in the parts the readers use and the parts the formats require. Every writer
returns bytes and is deterministic: the same input gives the same file.
"""

from __future__ import annotations

import io
import zipfile
from email.message import EmailMessage
from xml.sax.saxutils import escape, quoteattr

STAMP = (2026, 1, 2, 3, 4, 5)


def archive(parts: dict[str, str | bytes], *, stored_first: str | None = None) -> bytes:
    """A ZIP archive of parts, in order; stored_first is written uncompressed first."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as package:
        names = list(parts)
        if stored_first is not None:
            names.remove(stored_first)
            names.insert(0, stored_first)
        for name in names:
            data = parts[name]
            info = zipfile.ZipInfo(name, STAMP)
            info.compress_type = (
                zipfile.ZIP_STORED if name == stored_first else zipfile.ZIP_DEFLATED
            )
            package.writestr(info, data.encode() if isinstance(data, str) else data)
    return buffer.getvalue()


XML = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
DOC_REL = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def _core(title: str | None) -> str:
    inner = f"<dc:title>{escape(title)}</dc:title>" if title else ""
    return (
        XML + '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/'
        'metadata/core-properties" xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f"{inner}</cp:coreProperties>"
    )


def _relationships(items: list[tuple[str, str, str]]) -> str:
    body = "".join(
        f'<Relationship Id="{identifier}" Type="{kind}" Target="{target}"/>'
        for identifier, kind, target in items
    )
    return XML + f'<Relationships xmlns="{RELS}">{body}</Relationships>'


def _types(overrides: dict[str, str]) -> str:
    body = "".join(
        f'<Override PartName="/{name}" ContentType="{kind}"/>' for name, kind in overrides.items()
    )
    return (
        XML + '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.'
        'relationships+xml"/><Default Extension="xml" ContentType="application/xml"/>'
        f"{body}</Types>"
    )


# --- Word ----------------------------------------------------------------------------------


def _run(text: str) -> str:
    pieces = []
    for index, line in enumerate(text.split("\n")):
        if index:
            pieces.append("<w:br/>")
        pieces.append(f'<w:t xml:space="preserve">{escape(line)}</w:t>')
    return "<w:r>" + "".join(pieces) + "</w:r>"


def docx(
    blocks: list, title: str | None = None, style_names: dict[str, str] | None = None
) -> bytes:
    """A Word document. Each block is ("Heading1", text), (None, text) or ("table", rows).

    style_names maps a style id to its name, for documents whose style ids are
    not English (a German Word names Heading 1's id "berschrift1").
    """
    styles = {"Title": "Title", **{f"Heading{n}": f"heading {n}" for n in range(1, 4)}}
    styles.update(style_names or {})
    body = []
    for style, content in blocks:
        if style == "table":
            rows = "".join(
                "<w:tr>"
                + "".join(f"<w:tc><w:p>{_run(cell)}</w:p></w:tc>" for cell in row)
                + "</w:tr>"
                for row in content
            )
            body.append(f"<w:tbl>{rows}</w:tbl>")
            continue
        properties = (
            f'<w:pPr><w:pStyle w:val="{style}"/><w:tabs><w:tab w:val="left" w:pos="720"/>'
            "</w:tabs></w:pPr>"
            if style
            else ""
        )
        body.append(f"<w:p>{properties}{_run(content)}</w:p>")
    document = (
        XML + f'<w:document xmlns:w="{W}"><w:body>{"".join(body)}<w:sectPr/></w:body></w:document>'
    )
    style_xml = (
        XML
        + f'<w:styles xmlns:w="{W}">'
        + "".join(
            f'<w:style w:type="paragraph" w:styleId="{identifier}"><w:name w:val="{name}"/></w:style>'
            for identifier, name in styles.items()
        )
        + "</w:styles>"
    )
    main = "application/vnd.openxmlformats-officedocument.wordprocessingml"
    return archive(
        {
            "[Content_Types].xml": _types(
                {
                    "word/document.xml": f"{main}.document.main+xml",
                    "word/styles.xml": f"{main}.styles+xml",
                }
            ),
            "_rels/.rels": _relationships(
                [("rId1", f"{DOC_REL}/officeDocument", "word/document.xml")]
            ),
            "word/_rels/document.xml.rels": _relationships(
                [("rId1", f"{DOC_REL}/styles", "styles.xml")]
            ),
            "word/document.xml": document,
            "word/styles.xml": style_xml,
            "docProps/core.xml": _core(title),
        }
    )


# --- Excel ---------------------------------------------------------------------------------


def _column(index: int) -> str:
    letters = ""
    index += 1
    while index:
        index, remainder = divmod(index - 1, 26)
        letters = chr(65 + remainder) + letters
    return letters


def xlsx(sheets: dict[str, list[list]], title: str | None = None, date_cells=()) -> bytes:
    """An Excel workbook; strings go to the shared strings table, numbers stay numbers.

    date_cells lists (sheet, "B2") cells whose numbers are Excel date serials,
    shown with the built-in date format 14.
    """
    shared: list[str] = []
    index: dict[str, int] = {}
    parts: dict[str, str] = {}
    sheet_entries, links = [], []
    dates = set(date_cells)
    for number, (name, rows) in enumerate(sheets.items(), 1):
        row_xml = []
        for row_number, row in enumerate(rows, 1):
            cells = []
            for column, value in enumerate(row):
                if value is None or value == "":
                    continue
                reference = f"{_column(column)}{row_number}"
                if isinstance(value, (int, float)) and not isinstance(value, bool):
                    style = ' s="1"' if (name, reference) in dates else ""
                    cells.append(f'<c r="{reference}"{style}><v>{value}</v></c>')
                else:
                    text = str(value)
                    if text not in index:
                        index[text] = len(shared)
                        shared.append(text)
                    cells.append(f'<c r="{reference}" t="s"><v>{index[text]}</v></c>')
            row_xml.append(f'<row r="{row_number}">{"".join(cells)}</row>')
        parts[f"xl/worksheets/sheet{number}.xml"] = (
            XML + '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f"<sheetData>{''.join(row_xml)}</sheetData></worksheet>"
        )
        sheet_entries.append(
            f'<sheet name={quoteattr(name)} sheetId="{number}" r:id="rId{number}"/>'
        )
        links.append((f"rId{number}", f"{DOC_REL}/worksheet", f"worksheets/sheet{number}.xml"))
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    workbook = (
        XML + f'<workbook xmlns="{main}" xmlns:r="{DOC_REL}"><sheets>{"".join(sheet_entries)}'
        "</sheets></workbook>"
    )
    strings = "".join(f"<si><t>{escape(text)}</t></si>" for text in shared)
    count = len(sheets)
    links += [
        (f"rId{count + 1}", f"{DOC_REL}/sharedStrings", "sharedStrings.xml"),
        (f"rId{count + 2}", f"{DOC_REL}/styles", "styles.xml"),
    ]
    styles = (
        XML + f'<styleSheet xmlns="{main}"><cellXfs count="2"><xf numFmtId="0"/>'
        '<xf numFmtId="14" applyNumberFormat="1"/></cellXfs></styleSheet>'
    )
    kind = "application/vnd.openxmlformats-officedocument.spreadsheetml"
    return archive(
        {
            "[Content_Types].xml": _types(
                {
                    "xl/workbook.xml": f"{kind}.sheet.main+xml",
                    **{name: f"{kind}.worksheet+xml" for name in parts},
                }
            ),
            "_rels/.rels": _relationships(
                [("rId1", f"{DOC_REL}/officeDocument", "xl/workbook.xml")]
            ),
            "xl/workbook.xml": workbook,
            "xl/_rels/workbook.xml.rels": _relationships(links),
            "xl/sharedStrings.xml": XML
            + f'<sst xmlns="{main}" count="{len(shared)}" uniqueCount="{len(shared)}">{strings}</sst>',
            "xl/styles.xml": styles,
            **parts,
            "docProps/core.xml": _core(title),
        }
    )


# --- PowerPoint ----------------------------------------------------------------------------

A = "http://schemas.openxmlformats.org/drawingml/2006/main"
P = "http://schemas.openxmlformats.org/presentationml/2006/main"


def _shape(kind: str | None, paragraphs: list[str]) -> str:
    placeholder = f'<p:ph type="{kind}"/>' if kind else ""
    text = "".join(f"<a:p><a:r><a:t>{escape(line)}</a:t></a:r></a:p>" for line in paragraphs)
    return (
        f'<p:sp><p:nvSpPr><p:cNvPr id="1" name="s"/><p:cNvSpPr/><p:nvPr>{placeholder}</p:nvPr>'
        f"</p:nvSpPr><p:txBody><a:bodyPr/>{text}</p:txBody></p:sp>"
    )


def pptx(slides: list[tuple[str, list[str], str | None]], title: str | None = None) -> bytes:
    """A presentation: each slide is (title, body paragraphs, speaker notes or None)."""
    parts: dict[str, str] = {}
    entries, links = [], []
    for number, (heading, body, notes) in enumerate(slides, 1):
        shapes = _shape("title", [heading]) + _shape(None, body)
        parts[f"ppt/slides/slide{number}.xml"] = (
            XML + f'<p:sld xmlns:a="{A}" xmlns:p="{P}" xmlns:r="{DOC_REL}"><p:cSld><p:spTree>'
            f"{shapes}</p:spTree></p:cSld></p:sld>"
        )
        slide_links = []
        if notes:
            parts[f"ppt/notesSlides/notesSlide{number}.xml"] = (
                XML + f'<p:notes xmlns:a="{A}" xmlns:p="{P}"><p:cSld><p:spTree>'
                f"{_shape('sldImg', [])}{_shape('body', [notes])}{_shape('sldNum', [str(number)])}"
                "</p:spTree></p:cSld></p:notes>"
            )
            slide_links.append(
                ("rId1", f"{DOC_REL}/notesSlide", f"../notesSlides/notesSlide{number}.xml")
            )
        parts[f"ppt/slides/_rels/slide{number}.xml.rels"] = _relationships(slide_links)
        # Slide ids in the list run in a different order from the part numbers on purpose.
        entries.append(f'<p:sldId id="{255 + number}" r:id="rId{100 + number}"/>')
        links.append((f"rId{100 + number}", f"{DOC_REL}/slide", f"slides/slide{number}.xml"))
    presentation = (
        XML + f'<p:presentation xmlns:p="{P}" xmlns:r="{DOC_REL}"><p:sldIdLst>{"".join(entries)}'
        "</p:sldIdLst></p:presentation>"
    )
    kind = "application/vnd.openxmlformats-officedocument.presentationml"
    return archive(
        {
            "[Content_Types].xml": _types(
                {"ppt/presentation.xml": f"{kind}.presentation.main+xml"}
            ),
            "_rels/.rels": _relationships(
                [("rId1", f"{DOC_REL}/officeDocument", "ppt/presentation.xml")]
            ),
            "ppt/presentation.xml": presentation,
            "ppt/_rels/presentation.xml.rels": _relationships(links),
            **parts,
            "docProps/core.xml": _core(title),
        }
    )


# --- OpenDocument --------------------------------------------------------------------------

ODF = (
    'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
    'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" '
    'xmlns:table="urn:oasis:names:tc:opendocument:xmlns:table:1.0" '
    'xmlns:draw="urn:oasis:names:tc:opendocument:xmlns:drawing:1.0" '
    'xmlns:presentation="urn:oasis:names:tc:opendocument:xmlns:presentation:1.0" '
    'office:version="1.3"'
)


def _odf(mimetype: str, body: str, title: str | None) -> bytes:
    meta_title = f"<dc:title>{escape(title)}</dc:title>" if title else ""
    return archive(
        {
            "mimetype": mimetype,
            "META-INF/manifest.xml": XML
            + '<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:'
            'manifest:1.0"><manifest:file-entry manifest:full-path="/" '
            f'manifest:media-type="{mimetype}"/><manifest:file-entry '
            'manifest:full-path="content.xml" manifest:media-type="text/xml"/>'
            "</manifest:manifest>",
            "content.xml": XML + f"<office:document-content {ODF}><office:body>{body}"
            "</office:body></office:document-content>",
            "meta.xml": XML + '<office:document-meta xmlns:office="urn:oasis:names:tc:'
            'opendocument:xmlns:office:1.0" xmlns:dc="http://purl.org/dc/elements/1.1/">'
            f"<office:meta>{meta_title}</office:meta></office:document-meta>",
        },
        stored_first="mimetype",
    )


def _odf_cells(row: list) -> str:
    return "".join(
        "<table:table-cell/>"
        if value in (None, "")
        else f"<table:table-cell><text:p>{escape(str(value))}</text:p></table:table-cell>"
        for value in row
    )


def odt(blocks: list, title: str | None = None) -> bytes:
    """A text document: (level, text) for a heading, (None, text), or ("table", rows)."""
    body = []
    for level, content in blocks:
        if level == "table":
            rows = "".join(
                f"<table:table-row>{_odf_cells(row)}</table:table-row>" for row in content
            )
            body.append(f'<table:table table:name="T">{rows}</table:table>')
        elif level:
            body.append(f'<text:h text:outline-level="{level}">{escape(content)}</text:h>')
        else:
            body.append(f"<text:p>{escape(content)}</text:p>")
    return _odf(
        "application/vnd.oasis.opendocument.text",
        f"<office:text>{''.join(body)}</office:text>",
        title,
    )


def ods(sheets: dict[str, list[list]], title: str | None = None, gap_rows: int = 0) -> bytes:
    """A spreadsheet; gap_rows empty repeated rows are put after each sheet's first row."""
    tables = []
    for name, rows in sheets.items():
        row_xml = []
        for number, row in enumerate(rows):
            row_xml.append(f"<table:table-row>{_odf_cells(row)}</table:table-row>")
            if number == 0 and gap_rows:
                row_xml.append(
                    f'<table:table-row table:number-rows-repeated="{gap_rows}">'
                    '<table:table-cell table:number-columns-repeated="1024"/></table:table-row>'
                )
        tables.append(f"<table:table table:name={quoteattr(name)}>{''.join(row_xml)}</table:table>")
    return _odf(
        "application/vnd.oasis.opendocument.spreadsheet",
        f"<office:spreadsheet>{''.join(tables)}</office:spreadsheet>",
        title,
    )


def odp(slides: list[tuple[str, list[str], str | None]], title: str | None = None) -> bytes:
    """A presentation: each slide is (title, body paragraphs, speaker notes or None)."""
    pages = []
    for number, (heading, body, notes) in enumerate(slides, 1):
        frames = (
            f'<draw:frame presentation:class="title"><draw:text-box><text:p>{escape(heading)}'
            "</text:p></draw:text-box></draw:frame>"
            '<draw:frame presentation:class="outline"><draw:text-box>'
            + "".join(f"<text:p>{escape(line)}</text:p>" for line in body)
            + "</draw:text-box></draw:frame>"
        )
        if notes:
            frames += (
                "<presentation:notes><draw:frame><draw:text-box>"
                f"<text:p>{escape(notes)}</text:p></draw:text-box></draw:frame>"
                "</presentation:notes>"
            )
        pages.append(f'<draw:page draw:name="page{number}">{frames}</draw:page>')
    return _odf(
        "application/vnd.oasis.opendocument.presentation",
        f"<office:presentation>{''.join(pages)}</office:presentation>",
        title,
    )


# --- EPUB ----------------------------------------------------------------------------------


def epub(title: str, chapters: list[tuple[str, str]], language: str = "en") -> bytes:
    """A book: each chapter is (file name, XHTML body)."""
    manifest, spine, parts = [], [], {}
    for number, (name, body) in enumerate(chapters, 1):
        parts[f"OEBPS/text/{name}"] = (
            XML + '<!DOCTYPE html>\n<html xmlns="http://www.w3.org/1999/xhtml"><head>'
            f"<title>{escape(title)}</title></head><body>{body}</body></html>"
        )
        manifest.append(
            f'<item id="c{number}" href="text/{name}" media-type="application/xhtml+xml"/>'
        )
        spine.append(f'<itemref idref="c{number}"/>')
    package = (
        XML + '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="id">'
        '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
        f'<dc:identifier id="id">urn:uuid:0</dc:identifier><dc:title>{escape(title)}</dc:title>'
        f"<dc:language>{language}</dc:language></metadata>"
        f"<manifest>{''.join(manifest)}</manifest><spine>{''.join(spine)}</spine></package>"
    )
    return archive(
        {
            "mimetype": "application/epub+zip",
            "META-INF/container.xml": XML
            + '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
            '<rootfiles><rootfile full-path="OEBPS/content.opf" '
            'media-type="application/oebps-package+xml"/></rootfiles></container>',
            "OEBPS/content.opf": package,
            **parts,
        },
        stored_first="mimetype",
    )


# --- Email ---------------------------------------------------------------------------------


def eml(
    subject: str,
    body: str,
    *,
    sender: str = "Robin Example <robin@example.test>",
    to: str = "Sam Example <sam@example.test>",
    date: str = "Mon, 02 Mar 2026 09:30:00 +0000",
    html: str | None = None,
    attachments: tuple[tuple[str, bytes], ...] = (),
) -> bytes:
    message = EmailMessage()
    message["From"], message["To"], message["Date"], message["Subject"] = sender, to, date, subject
    message.set_content(body)
    if html is not None:
        message.add_alternative(html, subtype="html")
    for name, data in attachments:
        message.add_attachment(data, maintype="application", subtype="octet-stream", filename=name)
    return bytes(message)


def mbox(messages: list[bytes]) -> bytes:
    """A mailbox in the mboxrd form: "From " lines in bodies are quoted with ">"."""
    out = []
    for raw in messages:
        lines = raw.replace(b"\r\n", b"\n").split(b"\n")
        quoted = [b">" + line if line.lstrip(b">").startswith(b"From ") else line for line in lines]
        out.append(b"From sender@example.test Mon Mar  2 09:30:00 2026\n" + b"\n".join(quoted))
    return b"\n".join(part.rstrip(b"\n") + b"\n" for part in out)
