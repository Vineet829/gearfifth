"""PDF reading: text by page, locations a person can find again, and what is left out.

Every PDF here is written byte by byte by docstore_fixtures/pdfs.py inside the
test. These tests need the optional pdf extra (pypdf) and are skipped without
it; test_docstore_pdf_missing.py checks what a person sees then. The oversized
files are in test_docstore_pdf_bounds.py.
"""

import base64
import json
import os
import socket
import subprocess
import sys
import threading
import zlib
from pathlib import Path

import pytest
from docstore_fixtures import make, pdfs

import gearfifth.docstore as docstore
from gearfifth.docstore import kinds, pdf, reader
from gearfifth.docstore.reader import read_document

pytestmark = pytest.mark.skipif(
    not pdf.installed(), reason="PDF reading needs the pdf extra: uv sync --extra pdf"
)

SOURCE = str(Path(pdf.__file__).resolve().parents[2])


def passages(data: bytes) -> list[tuple[str, str]]:
    """(location, text) of each passage of a PDF, read in this process."""
    reply = read_document("pdf", "file.pdf", data)
    assert reply["ok"], reply
    return [(location, text) for location, _head, text in reply["passages"]]


def reason(data: bytes) -> str:
    reply = read_document("pdf", "file.pdf", data)
    assert not reply["ok"], reply
    return reply["reason"]


# --- Text and locations ----------------------------------------------------------------------


def test_pages_are_read_in_order_and_each_passage_names_its_page():
    data = pdfs.text_document(
        [
            ["The kettle boils 1.7 litres.", "Descale it every three months."],
            ["The warranty covers parts for 24 months."],
            ["Keep the receipt."],
        ],
        title="Kettle manual",
    )
    reply = read_document("pdf", "kettle.pdf", data)
    assert reply["ok"] and reply["title"] == "Kettle manual" and not reply["truncated"]
    assert [(location, text) for location, _, text in reply["passages"]] == [
        ("page 1", "The kettle boils 1.7 litres.\nDescale it every three months."),
        ("page 2", "The warranty covers parts for 24 months."),
        ("page 3", "Keep the receipt."),
    ]


def test_a_long_page_becomes_several_passages_that_never_leave_the_page():
    sentence = "The pump drains the tub through the filter at the end of every program. "
    data = pdfs.text_document([[sentence * 6] * 8, ["Second page."]])
    found = passages(data)
    first = [text for location, text in found if location == "page 1"]
    assert len(first) > 2 and all(len(text.encode()) <= 1200 for text in first)
    assert " ".join(" ".join(first).split()).count("pump drains") == 48
    assert found[-1] == ("page 2", "Second page.")


def test_the_outline_names_the_section_of_each_passage_and_cuts_pages_at_its_headings():
    data = pdfs.document(
        [
            pdfs.lines(
                ["Dishwasher manual", "Installation", "Connect the inlet hose to a cold tap."]
            ),
            pdfs.lines(
                [
                    "The drain hose must not be higher than 1 metre.",
                    "2.1 Warranty",
                    "Parts are covered for 2 years.",
                    "Exclusions",
                    "Damage from frost is not covered.",
                ]
            ),
            pdfs.lines(["Limescale damage is not covered either."]),
        ],
        outline=[
            (
                "Dishwasher manual",
                0,
                792,
                [
                    ("Installation", 0, 760, []),
                    ("Warranty", 1, 740, [("Exclusions", 1, 700, [])]),
                ],
            )
        ],
    )
    reply = read_document("pdf", "manual.pdf", data)
    assert reply["title"] == "Dishwasher manual"  # the outline's lone top entry
    assert [(location, head, text) for location, head, text in reply["passages"]] == [
        ("page 1", "Dishwasher manual", "Dishwasher manual"),
        (
            "page 1 · Installation",
            "Dishwasher manual › Installation",
            "Installation\nConnect the inlet hose to a cold tap.",
        ),
        (
            "page 2 · Installation",
            "Dishwasher manual › Installation",
            "The drain hose must not be higher than 1 metre.",
        ),
        (
            "page 2 · Warranty",
            "Dishwasher manual › Warranty",
            "2.1 Warranty\nParts are covered for 2 years.",
        ),
        (
            "page 2 · Warranty › Exclusions",
            "Dishwasher manual › Warranty › Exclusions",
            "Exclusions\nDamage from frost is not covered.",
        ),
        (
            "page 3 · Warranty › Exclusions",
            "Dishwasher manual › Warranty › Exclusions",
            "Limescale damage is not covered either.",
        ),
    ]


def test_a_heading_whose_text_is_not_on_its_page_starts_at_the_top_of_the_page():
    data = pdfs.document(
        [pdfs.lines(["Intro text."]), pdfs.lines(["Text under a heading drawn as an image."])],
        outline=[("Start", 0, 792, []), ("Cleaning the filter", 1, 792, [])],
    )
    assert passages(data) == [
        ("page 1 · Start", "Intro text."),
        ("page 2 · Cleaning the filter", "Text under a heading drawn as an image."),
    ]


def test_page_labels_are_shown_after_the_page_number_when_they_differ():
    data = pdfs.text_document(
        [["Title page."], ["Contents."], ["Chapter one."], ["Chapter two."], ["Index."]],
        labels=b"0 << /S /r >> 2 << /S /D >> 4 << /P (A-) /S /D >>",
    )
    assert [location for location, _ in passages(data)] == [
        "page 1, labelled i",
        "page 2, labelled ii",
        "page 3, labelled 1",
        "page 4, labelled 2",
        "page 5, labelled A-1",
    ]
    same = pdfs.text_document([["One."], ["Two."]], labels=b"0 << /S /D >>")
    assert [location for location, _ in passages(same)] == ["page 1", "page 2"]


def test_a_location_with_a_label_is_found_by_its_page(tmp_path):
    folder, home = tmp_path / "docs", tmp_path / "home"
    folder.mkdir()
    home.mkdir()
    (folder / "book.pdf").write_bytes(
        pdfs.text_document([["Preface text."], ["Body text."]], labels=b"0 << /S /r >>")
    )
    index = docstore.build(folder, home=home)
    try:
        assert [p.text for p in index.read("book.pdf", "page 2")] == ["Body text."]
        assert index.search("preface")[0].location == "page 1, labelled i"
    finally:
        index.close()


def test_two_columns_come_out_one_after_the_other():
    left = [
        "Glass is collected on the first Monday of each month.",
        "Garden waste is collected every second Thursday.",
    ]
    right = ["The library opens at 9:30 on weekdays.", "Overdue books cost 20 cents a day."]
    text = "\n".join(text for _, text in passages(pdfs.document([pdfs.two_columns(left, right)])))
    flat = " ".join(text.split())
    for paragraph in left + right:
        assert paragraph in flat
    assert flat.index("second Thursday") < flat.index("The library opens")


def test_columns_drawn_line_by_line_and_tables_come_out_as_lines_of_cell_text():
    # Some producers draw both columns of a row before the next row: their lines are
    # then read side by side. A table has no grid in the text, only its cells in order.
    rows = b"".join(
        pdfs.show(72, 700 - 14 * row, f"Left {row} kettles.")
        + pdfs.show(320, 700 - 14 * row, f"Right {row} routers.")
        for row in range(2)
    )
    assert passages(pdfs.document([rows])) == [
        ("page 1", "Left 0 kettles. Right 0 routers.\nLeft 1 kettles. Right 1 routers.")
    ]
    cells = [["Sign", "Meaning", "Action"], ["Red light", "Overheated", "Unplug"]]
    grid = b"".join(
        pdfs.show(72 + 150 * column, 700 - 14 * row, cell)
        for row, line in enumerate(cells)
        for column, cell in enumerate(line)
    )
    assert passages(pdfs.document([grid])) == [
        ("page 1", "Sign Meaning Action\nRed light Overheated Unplug")
    ]


# The fi and fl ligatures, a no-break space, a thin space, a zero-width space, a byte-order mark.
LIGATURES_AND_SPACES = (0xFB01, 0xFB02, 0xA0, 0x2009, 0x200B, 0xFEFF)


def test_broken_words_ligatures_and_unusual_spaces_are_made_plain():
    writer = pdfs.Writer()
    # Codes 1 to 6 stand for the characters of LIGATURES_AND_SPACES; 0xAD is a soft hyphen.
    font = pdfs.mapped_font(writer, dict(zip(range(1, 7), map(chr, LIGATURES_AND_SPACES))))
    page = b"".join(
        pdfs.show(72, 700 - 14 * row, text, font=b"/F2")
        for row, text in enumerate(
            [
                b"Con\x01gure the \x02ow\x03rate\x04now\x05 and\x06 more in-",
                b"formation about the self-",
                b"Service desk and the hyphen\xad",
                b"ation rules.",
            ]
        )
    )
    assert passages(pdfs.document([page], fonts={b"/F2": font}, writer=writer)) == [
        (
            "page 1",
            "Configure the flow rate now and more information about the self-\n"
            "Service desk and the hyphenation rules.",
        )
    ]


def test_pdf_text_is_cleaned_line_by_line():
    assert pdf.clean("in-\nformation\n\n  two   spaces \n") == ["information", "two spaces"]
    assert pdf.clean("co-\nOperate\nwell-\n-known") == ["co-\nOperate\nwell-\n-known"]
    assert pdf.clean("\x00\x07tab\there\r\nend") == ["tab here\nend"]
    assert pdf.clean("") == [] and pdf.clean(" \n" + chr(0x200B) + "\n") == []


def test_a_page_that_is_only_an_image_gives_no_text():
    data = pdfs.document(
        [pdfs.lines(["First page text."]), pdfs.DRAW_IMAGE, pdfs.lines(["Third page text."])],
        image=True,
    )
    assert passages(data) == [("page 1", "First page text."), ("page 3", "Third page text.")]


def test_a_document_past_the_text_limit_keeps_its_first_pages(monkeypatch):
    monkeypatch.setattr(kinds, "MAX_TEXT_BYTES", 2500)
    data = pdfs.text_document([[f"Page {number} " + "word " * 180] for number in range(1, 6)])
    reply = read_document("pdf", "long.pdf", data)
    assert reply["ok"] and reply["truncated"]
    assert {location for location, _, _ in reply["passages"]} == {"page 1", "page 2"}


# --- What is left out, and why ---------------------------------------------------------------


def test_a_scanned_pdf_with_no_text_is_left_out():
    scanned = pdfs.document([pdfs.DRAW_IMAGE, pdfs.DRAW_IMAGE], image=True)
    assert reason(scanned) == "a scanned PDF with no text" == pdf.SCANNED
    inline = pdfs.document([b"q 100 0 0 100 0 0 cm BI /W 1 /H 1 /CS /G /BPC 8 ID \x80 EI Q\n"])
    assert reason(inline) == pdf.SCANNED


def test_a_pdf_with_neither_text_nor_images_is_listed_as_having_no_text(tmp_path):
    folder, home = tmp_path / "docs", tmp_path / "home"
    folder.mkdir()
    home.mkdir()
    (folder / "blank.pdf").write_bytes(pdfs.document([b"0 0 m 100 100 l S\n"]))
    index = docstore.build(folder, home=home)
    try:
        assert index.last_report.left_out == [("blank.pdf", "no text found")]
    finally:
        index.close()


def test_a_password_is_never_asked_for_or_tried():
    locked = pdfs.encrypted_document(["The secret plan."], user=b"tulip", owner=b"owner")
    assert reason(locked) == "password-protected" == pdf.PASSWORD
    # Only printing or copying is restricted: every viewer opens it without a password.
    restricted = pdfs.encrypted_document(["Readable text."], user=b"", owner=b"owner")
    assert passages(restricted) == [("page 1", "Readable text.")]


@pytest.mark.skipif(
    any(__import__("importlib").util.find_spec(name) for name in ("cryptography", "Crypto")),
    reason="a cryptography library is installed, so pypdf could decrypt AES",
)
def test_a_pdf_encrypted_with_aes_is_left_out_with_its_reason():
    aes = pdfs.encrypted_document(["Readable text."], user=b"", owner=b"owner", aes=True)
    assert reason(aes) == "encrypted with AES, which Gear Fifth cannot decrypt" == pdf.AES


@pytest.mark.parametrize(
    "data",
    [
        b"",
        b"%PDF-1.4\n",
        b"%PDF-1.7\n" + bytes(range(256)) * 40,
        b"\xff\xd8\xff\xe0 a photo with the wrong name",
        b"PK\x03\x04 an archive with the wrong name",
    ],
)
def test_a_damaged_file_is_left_out(data):
    assert reason(data) == "damaged or not a valid PDF file" == pdf.DAMAGED


def test_a_pdf_over_the_size_limit_is_left_out_before_it_is_read(tmp_path):
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "small.pdf").write_bytes(pdfs.text_document([["Small."]]))
    with open(folder / "huge.pdf", "wb") as huge:  # sparse: no space is used
        huge.truncate(kinds.MAX_PDF_BYTES + 1)
    with open(folder / "large.pdf", "wb") as large:  # over the limit of other files
        large.truncate(kinds.MAX_FILE_BYTES + 1)
    survey = docstore.survey(folder)
    assert survey.kinds == {"PDF": 2}
    assert survey.left_out == [("huge.pdf", "larger than 100 MB")]


def test_in_a_folder_each_pdf_is_read_or_left_out_with_its_reason(tmp_path):
    folder, home = tmp_path / "docs", tmp_path / "home"
    (folder / "manuals").mkdir(parents=True)
    files = {
        "manuals/kettle.pdf": pdfs.text_document([["Descale the kettle every three months."]]),
        "manuals/scan.pdf": pdfs.document([pdfs.DRAW_IMAGE], image=True),
        "manuals/locked.pdf": pdfs.encrypted_document(["x"], user=b"tulip", owner=b"owner"),
        "manuals/broken.pdf": b"%PDF-1.4\n",
        "notes.md": b"# Notes\n\nThe kettle is in the kitchen.\n",
        "plan.docx": make.docx([("Heading1", "Plan"), (None, "Buy a new kettle filter.")]),
    }
    for name, data in files.items():
        (folder / name).write_bytes(data)
    home.mkdir()
    index = docstore.build(folder, home=home)
    try:
        assert index.last_report.left_out == [
            ("manuals/broken.pdf", pdf.DAMAGED),
            ("manuals/locked.pdf", pdf.PASSWORD),
            ("manuals/scan.pdf", pdf.SCANNED),
        ]
        assert {p.file for p in index.search("kettle")} == {
            "manuals/kettle.pdf",
            "notes.md",
            "plan.docx",
        }
        assert index.search("descale")[0].location == "page 1"
    finally:
        index.close()


# --- The reader process ----------------------------------------------------------------------


def _lzw(data: bytes) -> bytes:
    """LZW as PDF writes it, kept to 9-bit codes by clearing the table often."""
    codes, table, word = [256], {bytes([i]): i for i in range(256)}, b""
    for value in data:
        grown = word + bytes([value])
        if grown in table:
            word = grown
            continue
        codes.append(table[word])
        table[grown] = len(table) + 2  # 256 and 257 are the clear and end codes
        word = bytes([value])
        if len(table) + 2 >= 500:
            codes.append(256)
            table = {bytes([i]): i for i in range(256)}
    codes += [table[word], 257]
    bits = "".join(format(code, "09b") for code in codes)
    bits += "0" * (-len(bits) % 8)
    return int(bits, 2).to_bytes(len(bits) // 8, "big")


def _run_length(data: bytes) -> bytes:
    chunks = [data[start : start + 128] for start in range(0, len(data), 128)]
    return b"".join(bytes([len(chunk) - 1]) + chunk for chunk in chunks) + b"\x80"


def _predicted(data: bytes, columns: int = 16) -> bytes:
    """Rows of columns bytes, each stored as its difference from the row above (PNG Up)."""
    data += b" " * (-len(data) % columns)
    rows = [data[start : start + columns] for start in range(0, len(data), columns)]
    above = bytes(columns)
    out = bytearray()
    for row in rows:
        out += b"\x02" + bytes((value - up) % 256 for value, up in zip(row, above))
        above = row
    return zlib.compress(bytes(out), 9)


def filtered_document() -> bytes:
    """A page for each filter a content stream can use, with an outline and labels."""
    texts = [f"Page {number} uses the {name} filter." for number, name in enumerate(FILTERS, 1)]
    writer = pdfs.Writer()
    root, tree, font = writer.reserve(), writer.reserve(), writer.add(pdfs.HELVETICA)
    kids = []
    for text, (name, (entries, encode)) in zip(texts, FILTERS.items()):
        data = encode(pdfs.show(72, 720, text))
        content = writer.add(
            b"<< %s /Length %d >>\nstream\n%s\nendstream" % (entries, len(data), data)
        )
        kids.append(
            writer.add(
                b"<< /Type /Page /Parent %d 0 R /MediaBox [0 0 612 792] "
                b"/Resources << /Font << /F1 %d 0 R >> >> /Contents %d 0 R >>"
                % (tree, font, content)
            )
        )
    writer.set(
        tree,
        b"<< /Type /Pages /Kids [%s] /Count %d >>"
        % (b" ".join(b"%d 0 R" % kid for kid in kids), len(kids)),
    )
    item, outline = writer.reserve(), writer.reserve()
    writer.set(
        item, b"<< /Title (Filters) /Parent %d 0 R /Dest [%d 0 R /Fit] >>" % (outline, kids[0])
    )
    writer.set(outline, b"<< /Type /Outlines /First %d 0 R /Last %d 0 R /Count 1 >>" % (item, item))
    writer.set(
        root,
        b"<< /Type /Catalog /Pages %d 0 R /Outlines %d 0 R /PageLabels << /Nums [0 << /S /R >>] >> >>"
        % (tree, outline),
    )
    return writer.build(root)


FILTERS = {
    "Flate": (b"/Filter /FlateDecode", lambda data: zlib.compress(data, 9)),
    "ASCIIHex": (b"/Filter /ASCIIHexDecode", lambda data: data.hex().encode() + b">"),
    "ASCII85": (b"/Filter /ASCII85Decode", lambda data: base64.a85encode(data) + b"~>"),
    "LZW": (b"/Filter /LZWDecode", _lzw),
    "RunLength": (b"/Filter /RunLengthDecode", _run_length),
    "predictor": (
        b"/Filter /FlateDecode /DecodeParms << /Predictor 12 /Colors 1 /BitsPerComponent 8 "
        b"/Columns 16 >>",
        _predicted,
    ),
    "chained": (
        b"/Filter [/ASCIIHexDecode /FlateDecode]",
        lambda data: zlib.compress(data, 9).hex().encode() + b">",
    ),
}


def test_the_reader_process_reads_pdfs_after_it_can_no_longer_open_files():
    # Everything pypdf loads is loaded before the reader gives up opening files; a
    # module loaded later would fail. Each filter, the outline and labels go through.
    pool = reader.ReaderPool(1)
    try:
        assert pool.probe() == {"ok": True, "network_refused": True, "files_refused": True}
        reply = pool.read("pdf", "filters.pdf", filtered_document())
        writer = pdfs.Writer()
        font = pdfs.mapped_font(writer, {1: "ﬁ"})
        mapped = pool.read(
            "pdf",
            "mapped.pdf",
            pdfs.document([pdfs.show(72, 700, b"Con\x01gure", font=b"/F2")], fonts={b"/F2": font},
                          writer=writer, compress=True),
        )  # fmt: skip
        restricted = pool.read(
            "pdf", "restricted.pdf", pdfs.encrypted_document(["Readable."], user=b"", owner=b"o")
        )
    finally:
        pool.close()
    assert reply["ok"], reply
    assert [(location, text) for location, _, text in reply["passages"]] == [
        (f"page {number}, labelled {label} · Filters", f"Page {number} uses the {name} filter.")
        for number, (label, name) in enumerate(
            zip(("I", "II", "III", "IV", "V", "VI", "VII"), FILTERS), 1
        )
    ]
    assert [text for _, _, text in mapped["passages"]] == ["Configure"]
    assert [text for _, _, text in restricted["passages"]] == ["Readable."]


def _python(code: str, data: bytes = b"") -> dict:
    environment = {**os.environ, "PYTHONPATH": SOURCE, "PYTHONSAFEPATH": "1"}
    result = subprocess.run(
        [sys.executable, "-c", code],
        input=data,
        capture_output=True,
        env=environment,
        cwd="/",
        timeout=120,
    )
    assert result.returncode == 0, result.stderr.decode()
    return json.loads(result.stdout)


def test_gear_fifths_own_process_never_imports_pypdf(tmp_path):
    folder, home = tmp_path / "docs", tmp_path / "home"
    folder.mkdir()
    home.mkdir()
    (folder / "manual.pdf").write_bytes(pdfs.text_document([["The warranty lasts two years."]]))
    code = (
        "import json, sys\n"
        "from pathlib import Path\n"
        "import gearfifth.docstore as docstore\n"
        f"survey = docstore.survey(Path({str(folder)!r}))\n"
        f"index = docstore.build(Path({str(folder)!r}), home=Path({str(home)!r}))\n"
        "found = [p.file for p in index.search('warranty')]\n"
        "index.close()\n"
        "print(json.dumps({'kinds': survey.kinds, 'found': found,\n"
        "                  'pypdf': sorted(m for m in sys.modules if m.split('.')[0] == 'pypdf')}))\n"
    )
    assert _python(code) == {"kinds": {"PDF": 1}, "found": ["manual.pdf"], "pypdf": []}


def test_an_ordinary_start_loads_neither_the_document_store_nor_pypdf():
    code = (
        "import json, sys\n"
        "import gearfifth.cli\n"
        "print(json.dumps(sorted(m for m in sys.modules\n"
        "                        if m.startswith(('pypdf', 'gearfifth.docstore')))))\n"
    )
    assert _python(code) == []


# --- Nothing in a PDF is fetched, run or read beyond its page text ---------------------------


def test_a_pdf_that_refers_to_an_address_causes_no_request():
    listener = socket.create_server(("127.0.0.1", 0))
    listener.settimeout(0.2)
    port = listener.getsockname()[1]
    connections = []
    stop = threading.Event()

    def accept():
        while not stop.is_set():
            try:
                connection, address = listener.accept()
            except TimeoutError:
                continue
            except OSError:
                return
            connections.append(address)
            connection.close()

    watcher = threading.Thread(target=accept, daemon=True)
    watcher.start()
    pool = reader.ReaderPool(1)
    try:
        reply = pool.read("pdf", "links.pdf", pdfs.outside_references(f"http://127.0.0.1:{port}/x"))
        # The same file pointing at an address outside the machine (a documentation range).
        outside = pool.read("pdf", "away.pdf", pdfs.outside_references("http://192.0.2.10/x"))
    finally:
        pool.close()
        stop.set()
        watcher.join(5)
        listener.close()
    assert connections == []
    for answer in (reply, outside):
        assert [(location, text) for location, _, text in answer["passages"]] == [
            ("page 1", "The visible text of the page.\nNothing else in this file is read.")
        ]


def test_reading_a_pdf_opens_no_file_or_connection_and_starts_no_program():
    # The read is watched by Python's audit hooks in a new process, after pypdf is
    # loaded as the reader process loads it: no file, socket, program or module.
    code = (
        "import json, sys\n"
        "from gearfifth.docstore import pdf\n"
        "pdf.prepare()\n"
        "data = sys.stdin.buffer.read()\n"
        "seen = []\n"
        "watched = ('open', 'socket.', 'subprocess.', 'os.system', 'os.exec', 'os.posix_spawn',\n"
        "           'os.spawn', 'os.fork', 'os.startfile', 'urllib.', 'http.', 'webbrowser.',\n"
        "           'ctypes.', 'import')\n"
        "sys.addaudithook(lambda event, args: event.startswith(watched) and seen.append(event))\n"
        "document = pdf.read_pdf(data, 'links.pdf')\n"
        "text = [block.text for unit in document.units for block in unit.blocks]\n"
        "print(json.dumps({'events': sorted(set(seen)), 'text': text}))\n"
    )
    result = _python(code, pdfs.outside_references("http://192.0.2.10/x"))
    assert result == {
        "events": [],
        "text": ["The visible text of the page.\nNothing else in this file is read."],
    }


def test_attachments_forms_comments_and_scripts_are_not_read():
    text = " ".join(text for _, text in passages(pdfs.outside_references("http://192.0.2.10/x")))
    for word in ("ATTACHMENTWORD", "FORMWORD", "COMMENTWORD", "SCRIPTWORD", "192.0.2.10"):
        assert word not in text


def test_pypdf_never_starts_a_program_for_images():
    assert pdf.LIMITS["jbig2dec_binary"] is None
    import pypdf

    with pypdf.apply_configuration(**pdf.LIMITS) as configuration:
        assert configuration.jbig2dec_binary is None
        assert configuration.zlib_maximum_output_length == kinds.MAX_MEMBER_BYTES
    assert pypdf.get_configuration() == pypdf.Configuration()  # nothing left behind
