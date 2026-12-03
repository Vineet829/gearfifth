"""Docs mode's readers and passage rules: text, locations and refusals for each format."""

import io
import zipfile

import pytest
from docstore_fixtures import make

from gearfifth.docstore import kinds
from gearfifth.docstore.passages import MAX_BYTES, Block, Unit, size, split
from gearfifth.docstore.reader import read_document


def passages(kind: str, name: str, data: bytes) -> list[tuple[str, str, str]]:
    reply = read_document(kind, name, data)
    assert reply["ok"], reply
    return [tuple(item) for item in reply["passages"]]


def reason(kind: str, name: str, data: bytes) -> str:
    reply = read_document(kind, name, data)
    assert not reply["ok"], reply
    return reply["reason"]


def test_plain_text_is_located_by_lines_and_split_at_paragraphs():
    text = "First paragraph line one.\nline two.\n\n\nSecond paragraph.\n"
    assert passages("text", "notes.txt", text.encode()) == [
        ("lines 1-5", "", "First paragraph line one.\nline two.\n\nSecond paragraph.")
    ]
    long = "\n\n".join(f"Paragraph {n} " + "word " * 60 for n in range(1, 9))
    result = passages("text", "long.txt", long.encode())
    assert len(result) > 1
    assert result[0][0] == "lines 1-5" and result[1][0].startswith("lines 7-")
    assert all(size(text) <= MAX_BYTES for _, _, text in result)


def test_text_encodings_and_binary_content():
    assert passages("text", "a.txt", "café\r\nnaïve\rend".encode("utf-16"))[0][2] == (
        "café\nnaïve\nend"
    )
    assert passages("text", "b.txt", "Grüße".encode("cp1252"))[0][2] == "Grüße"
    assert passages("text", "c.txt", b"\xef\xbb\xbfwith a mark")[0][2] == "with a mark"
    assert reason("text", "d.txt", b"PNG\0\0\0data") == "binary content, not text"
    assert read_document("text", "e.txt", b"")["passages"] == []


def test_markdown_headings_give_locations_and_the_only_top_heading_is_the_title():
    source = (
        "---\ntitle: not a heading\n---\n\n# Kettle guide\n\nIntro.\n\n## Descaling\n\n"
        "Use citric acid.\n\n```\n# a comment, not a heading\n```\n\nSetext\n------\n\nBody.\n"
    )
    reply = read_document("markdown", "guide.md", source.encode())
    assert reply["title"] == "Kettle guide"
    assert [(location, head) for location, head, _ in reply["passages"]] == [
        ("lines 1-3", ""),
        ("Kettle guide", "Kettle guide"),
        ("Descaling", "Kettle guide › Descaling"),
        ("Setext", "Kettle guide › Setext"),
    ]
    assert "# a comment, not a heading" in reply["passages"][2][2]
    # Two top-level headings: both stay in the paths.
    two = passages("markdown", "two.md", b"# One\n\na\n\n## Sub\n\nb\n\n# Two\n\nc\n")
    assert [location for location, _, _ in two] == ["One", "One › Sub", "Two"]


def test_html_keeps_headings_and_its_title():
    page = (
        b"<html><head><meta charset='iso-8859-1'><title>FAQ</title></head><body>"
        b"<nav>Menu</nav><h1>Questions</h1><p>Shipping takes five days.</p>"
        b"<h2>Returns</h2><p>Within 30 days, caf\xe9 receipts too.</p>"
        b"<table><tr><th>Size</th><th>Price</th></tr><tr><td>S</td><td>3</td></tr></table>"
        b"<script>alert(1)</script></body></html>"
    )
    reply = read_document("html", "faq.html", page)
    assert reply["title"] == "FAQ"
    assert [location for location, _, _ in reply["passages"]] == ["Questions", "Returns"]
    returns = reply["passages"][1][2]
    assert "café receipts" in returns and "Size | Price" in returns
    assert not any("alert" in text or "Menu" in text for _, _, text in reply["passages"])


def test_csv_rows_repeat_the_header_and_name_their_rows():
    rows = ["name;price;note"] + [f"item {n};{n}.50;{'x' * 40}" for n in range(1, 61)]
    result = passages("csv", "stock.csv", "\n".join(rows).encode())
    assert result[0][0] == "rows 2-" + result[0][0].split("-")[1]
    assert all(text.startswith("name | price | note\n") for _, _, text in result)
    assert len(result) > 1 and all(size(text) <= MAX_BYTES for _, _, text in result)
    numbers = [int(n) for location, _, _ in result for n in location[5:].split("-")]
    assert numbers[0] == 2 and numbers[-1] == 61
    tsv = passages("csv", "t.tsv", b"a\tb\n1\t2\n")
    assert tsv == [("row 2", "", "a | b\n1 | 2")]


def test_email_headers_body_and_attachment_names():
    message = make.eml(
        "Budget for the fence",
        "Hi Sam,\n\nThe fence costs 400.\n\nRobin",
        attachments=(("quote.pdf", b"%PDF"),),
    )
    reply = read_document("email", "fence.eml", message)
    assert reply["title"] == "Budget for the fence"
    location, head, text = reply["passages"][0]
    assert location == "Budget for the fence" and head == "Budget for the fence"
    assert "From: Robin Example <robin@example.test>" in text
    assert "Attachments (not read): quote.pdf" in text and "The fence costs 400." in text
    html = make.eml("Notice", "plain version", html="<h2>Rota</h2><p>Tuesday is free</p>")
    assert "plain version" in passages("email", "n.eml", html)[0][2]


def test_mbox_messages_are_located_by_number_and_subject():
    box = make.mbox(
        [
            make.eml("Seeds", "From now on we buy local seeds."),
            make.eml("Tools", "The shed key is under the pot."),
        ]
    )
    result = passages("mbox", "club.mbox", box)
    assert [location for location, _, _ in result] == ["message 1 · Seeds", "message 2 · Tools"]
    assert "From now on we buy local seeds." in result[0][2]
    assert reason("mbox", "x.mbox", b"garbage first\nFrom a b\n") == "not a valid mailbox file"


def test_word_headings_from_styles_tables_and_breaks():
    data = make.docx(
        [
            ("Title", "Kettle Manual"),
            (None, "Read this first."),
            ("Heading1", "Safety"),
            (None, "Never immerse the base.\nUnplug after use."),
            ("berschrift2", "Children"),
            ("table", [["Part", "Price"], ["Lid", "4 EUR"]]),
            ("Heading1", "Care"),
            (None, "Wipe with a dry cloth."),
        ],
        title="Kettle KX-2",
        style_names={"berschrift2": "heading 2"},
    )
    reply = read_document("docx", "manual.docx", data)
    assert reply["title"] == "Kettle KX-2"
    located = [(location, text) for location, _, text in reply["passages"]]
    assert located == [
        ("Kettle Manual", "Kettle Manual\n\nRead this first."),
        ("Safety", "Safety\n\nNever immerse the base.\nUnplug after use."),
        ("Safety › Children", "Children\n\nPart | Price\n\nLid | 4 EUR"),
        ("Care", "Care\n\nWipe with a dry cloth."),
    ]
    plain = make.docx([(None, f"Paragraph {n}. " + "text " * 200) for n in range(1, 5)])
    assert [location for location, _, _ in passages("docx", "p.docx", plain)] == [
        "paragraph 1",
        "paragraph 2",
        "paragraph 3",
        "paragraph 4",
    ]


def test_excel_sheets_rows_shared_strings_and_dates():
    data = make.xlsx(
        {
            "Costs": [["Item", "Cost", "Paid on"], ["Paint", 12.5, 46000], ["Nails", 3, None]],
            "Empty": [],
            "Rota": [["Day", "Who"], ["Tuesday", "Robin"]],
        },
        date_cells=[("Costs", "C2")],
    )
    assert passages("xlsx", "budget.xlsx", data) == [
        (
            "sheet Costs, rows 2-3",
            "",
            "Item | Cost | Paid on\nPaint | 12.5 | 2025-12-09\nNails | 3",
        ),
        ("sheet Rota, row 2", "", "Day | Who\nTuesday | Robin"),
    ]


def test_powerpoint_slides_in_presentation_order_with_notes():
    data = make.pptx(
        [
            ("Kickoff", ["Goals for the third quarter", "Budget"], "Mention the deadline"),
            ("Risks", ["Supplier delay"], None),
        ]
    )
    assert passages("pptx", "deck.pptx", data) == [
        (
            "slide 1",
            "Kickoff",
            "Kickoff\n\nGoals for the third quarter\n\nBudget\n\nNotes: Mention the deadline",
        ),
        ("slide 2", "Risks", "Risks\n\nSupplier delay"),
    ]


def test_opendocument_text_spreadsheet_and_presentation():
    text = make.odt(
        [(1, "Minutes"), (None, "Five attended."), (2, "Decisions"), (None, "Fence approved.")],
        title="Club minutes",
    )
    reply = read_document("odt", "minutes.odt", text)
    assert reply["title"] == "Club minutes"
    assert [location for location, _, _ in reply["passages"]] == ["Minutes", "Decisions"]
    sheet = make.ods({"Plants": [["Name", "Count"], ["Rose", 4]]}, gap_rows=1_000_000)
    assert passages("ods", "plants.ods", sheet) == [
        ("sheet Plants, row 1000002", "", "Name | Count\nRose | 4")
    ]
    slides = make.odp([("Spring plan", ["Sow beans"], "Bring seeds")])
    assert passages("odp", "plan.odp", slides) == [
        ("slide 1", "Spring plan", "Spring plan\n\nSow beans\n\nNotes: Bring seeds")
    ]


def test_epub_chapters_in_spine_order():
    book = make.epub(
        "Winter Tales",
        [
            ("one.xhtml", "<h1>The Frost</h1><p>It was cold.</p><h2>Morning</h2><p>Ice.</p>"),
            ("two.xhtml", "<p>A chapter without a heading.</p>"),
        ],
    )
    reply = read_document("epub", "tales.epub", book)
    assert reply["title"] == "Winter Tales"
    assert [(location, head) for location, head, _ in reply["passages"]] == [
        ("The Frost", "Winter Tales › The Frost"),
        ("Morning", "Winter Tales › The Frost › Morning"),
        ("chapter 2", "Winter Tales"),
    ]


def zipped(parts: dict[str, bytes], *, compress=zipfile.ZIP_DEFLATED) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compress) as package:
        for name, data in parts.items():
            package.writestr(name, data)
    return buffer.getvalue()


def test_xml_with_a_document_type_declaration_is_refused():
    declared = (
        b'<?xml version="1.0"?><!DOCTYPE d [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;">]>'
        b'<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        b"<w:body><w:p><w:r><w:t>&b;</w:t></w:r></w:p></w:body></w:document>"
    )
    assert "document type declaration" in reason(
        "docx", "declared.docx", zipped({"word/document.xml": declared})
    )
    # The same in UTF-16, which a byte search for "<!DOCTYPE" would miss.
    wide = declared.decode().replace('version="1.0"', 'version="1.0" encoding="UTF-16"')
    assert "document type declaration" in reason(
        "docx", "wide.docx", zipped({"word/document.xml": wide.encode("utf-16")})
    )


def test_archive_bounds(monkeypatch):
    monkeypatch.setattr(kinds, "MAX_MEMBER_BYTES", 1000)
    big = zipped({"word/document.xml": b"<a>" + b" " * 5000 + b"</a>"})
    assert reason("docx", "big.docx", big) == "a part expands to more than 0 MB"
    monkeypatch.setattr(kinds, "MAX_MEMBER_BYTES", 64 << 20)
    monkeypatch.setattr(kinds, "MAX_ARCHIVE_BYTES", 3000)
    parts = {"word/document.xml": b"<a>" + b" " * 2000 + b"</a>", "word/styles.xml": b" " * 2000}
    assert reason("docx", "many.docx", zipped(parts)).startswith("expands to more than")
    monkeypatch.setattr(kinds, "MAX_MEMBERS", 3)
    assert reason("docx", "parts.docx", zipped({f"p{n}": b"" for n in range(4)})) == (
        "has more than 3 parts"
    )


def test_encrypted_and_damaged_files_are_left_out_with_a_reason():
    data = bytearray(zipped({"word/document.xml": b"<a/>"}, compress=zipfile.ZIP_STORED))
    # Set the "encrypted" flag in the local and central headers.
    for signature, offset in ((b"PK\x03\x04", 6), (b"PK\x01\x02", 8)):
        start = data.find(signature)
        data[start + offset] |= 1
    assert reason("docx", "locked.docx", bytes(data)) == "password-protected"
    protected = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 504
    assert reason("xlsx", "locked.xlsx", protected).startswith("password-protected")
    assert reason("pptx", "junk.pptx", b"\x00\x01garbage") == (
        "damaged or not a valid PowerPoint file"
    )
    assert reason("docx", "nodoc.docx", zipped({"other.xml": b"<a/>"})) == (
        "damaged or not a valid Word file"
    )
    broken = zipped({"word/document.xml": b"<w:document><unclosed>"})
    assert reason("docx", "broken.docx", broken).startswith("damaged XML in word/document.xml")
    drm = make.epub("Locked", [("c.xhtml", "<p>secret</p>")])
    package = zipfile.ZipFile(io.BytesIO(drm))
    parts = {name: package.read(name) for name in package.namelist()}
    parts["META-INF/encryption.xml"] = (
        b'<encryption xmlns="urn:oasis:names:tc:opendocument:xmlns:container" '
        b'xmlns:enc="http://www.w3.org/2001/04/xmlenc#"><enc:EncryptedData>'
        b'<enc:EncryptionMethod Algorithm="http://www.w3.org/2001/04/xmlenc#aes128-cbc"/>'
        b'<enc:CipherData><enc:CipherReference URI="OEBPS/text/c.xhtml"/></enc:CipherData>'
        b"</enc:EncryptedData></encryption>"
    )
    assert reason("epub", "locked.epub", zipped(parts)) == "DRM-protected"


def test_extracted_text_is_capped_and_marked(monkeypatch):
    monkeypatch.setattr(kinds, "MAX_TEXT_BYTES", 2000)
    reply = read_document("text", "big.txt", ("word " * 2000).encode())
    assert reply["ok"] and reply["truncated"]
    assert sum(size(text) for _, _, text in reply["passages"]) <= 2000


def test_passages_never_cross_units_and_never_cut_a_character():
    units = [
        Unit("page 1", blocks=[Block("é" * 1000)]),
        Unit("page 2", blocks=[Block("short")]),
        Unit(numbering="line", blocks=[Block("\n".join(["日本語のテキスト" * 20] * 4), 10, 13)]),
    ]
    pieces = split(units)
    assert [piece.location for piece in pieces[:3]] == ["page 1", "page 1", "page 2"]
    assert "".join(piece.text for piece in pieces[:2]) == "é" * 1000
    assert all(size(piece.text) <= MAX_BYTES for piece in pieces)
    lines = [piece.location for piece in pieces[3:]]
    assert lines[0].startswith("line") and lines[-1].endswith("13")
    assert "".join(piece.text.replace("\n", "") for piece in pieces[3:]) == "日本語のテキスト" * 80
    # A table whose rows overflow: every passage starts with the header.
    rows = Unit(
        "sheet S",
        numbering="row",
        prefix="Name | Notes",
        joiner="\n",
        blocks=[Block(f"r{n} | " + "n" * 100, n, n) for n in range(2, 40)],
    )
    table = split([rows])
    assert all(piece.text.startswith("Name | Notes\n") for piece in table)
    assert table[0].location == "sheet S, rows 2-12" and table[-1].location.endswith("-39")


@pytest.mark.parametrize("kind", sorted(kinds.DISPLAY))
def test_every_reader_survives_garbage(kind):
    for data in (b"", b"\x00" * 64, b"PK\x03\x04" + b"\xff" * 64, "ünïcode".encode() * 50):
        reply = read_document(kind, f"garbage.{kind}", data)
        assert isinstance(reply["ok"], bool)
        if not reply["ok"]:
            assert reply["reason"]
