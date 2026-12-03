"""PDF files without the optional pdf extra: left out with one reason that says how to add it.

These tests run with and without pypdf installed: its absence is simulated where
it is installed.
"""

import sys
import types

import pytest
from docstore_fixtures import make

import gearfifth.docstore as docstore
from gearfifth.docstore import kinds, pdf, reader
from gearfifth.docstore.reader import read_document

# The smallest file that is a PDF: without pypdf its content is never looked at.
SMALL_PDF = b"%PDF-1.4\n1 0 obj << /Type /Catalog >> endobj\ntrailer << /Root 1 0 R >>\n%%EOF\n"


@pytest.fixture
def without_pypdf(monkeypatch):
    """This process behaves as if pypdf were not installed."""
    monkeypatch.setattr(pdf, "installed", lambda: False)
    monkeypatch.setitem(sys.modules, "pypdf", None)  # import pypdf now raises ImportError


def test_pdf_is_a_kind_of_document():
    assert kinds.kind_of("Manual.PDF") == "pdf" and kinds.DISPLAY["pdf"] == "PDF"


def test_the_reason_names_the_command_that_adds_pdf_reading(tmp_path, monkeypatch):
    # Run from a checkout: the extra goes into the checkout's .venv.
    checkout = tmp_path / "checkout"
    (checkout / "src" / "gearfifth" / "docstore").mkdir(parents=True)
    (checkout / "pyproject.toml").write_text("[project]\n")
    monkeypatch.setattr(pdf, "__file__", str(checkout / "src/gearfifth/docstore/pdf.py"))
    assert pdf.not_installed() == (
        "PDF reading is not installed; run uv sync --extra pdf in the checkout to add it"
    )
    # Installed with uv as a tool: the one-command install, with the extra.
    installed = tmp_path / "tool/lib/python3.13/site-packages/gearfifth/docstore/pdf.py"
    monkeypatch.setattr(pdf, "__file__", str(installed))
    assert pdf.not_installed() == (
        'PDF reading is not installed; run uv tool install "gearfifth[pdf] @ '
        'git+https://github.com/Vineet829/gearfifth" to add it'
    )


def test_without_pypdf_pdfs_are_left_out_and_everything_else_is_read(tmp_path, without_pypdf):
    folder, home = tmp_path / "docs", tmp_path / "home"
    (folder / "manuals").mkdir(parents=True)
    home.mkdir()
    (folder / "manuals" / "kettle.pdf").write_bytes(SMALL_PDF)
    (folder / "manuals" / "router.PDF").write_bytes(SMALL_PDF)
    (folder / "notes.md").write_text("# Notes\n\nThe kettle is in the kitchen.\n")
    (folder / "plan.docx").write_bytes(make.docx([(None, "Buy a kettle filter.")]))
    survey = docstore.survey(folder)
    assert survey.documents == 2 and survey.kinds == {"Markdown": 1, "Word": 1}
    assert survey.left_out == [
        ("manuals/kettle.pdf", pdf.not_installed()),
        ("manuals/router.PDF", pdf.not_installed()),
    ]
    index = docstore.build(folder, home=home)
    try:
        assert index.documents == 2
        assert index.last_report.left_out == survey.left_out
        assert {passage.file for passage in index.search("kettle")} == {"notes.md", "plan.docx"}
    finally:
        index.close()


def test_without_pypdf_the_pdf_reader_says_how_to_add_it(without_pypdf):
    assert read_document("pdf", "kettle.pdf", SMALL_PDF) == {
        "ok": False,
        "reason": pdf.not_installed(),
    }


def test_a_pypdf_older_than_the_extra_requires_counts_as_missing(monkeypatch):
    # A pypdf without the limits docs mode sets (before 7.1) is never used.
    monkeypatch.setitem(sys.modules, "pypdf", types.ModuleType("pypdf"))
    assert read_document("pdf", "kettle.pdf", SMALL_PDF) == {
        "ok": False,
        "reason": pdf.not_installed(),
    }


def test_a_reader_process_without_pypdf_reads_every_other_format(monkeypatch):
    # The indexer found pypdf but the reader process cannot import it: the file is
    # left out with the same reason, and the reader keeps reading other files.
    real = reader.command()
    hidden = (
        "import runpy, sys; sys.modules['pypdf'] = None; "
        "runpy.run_module('gearfifth.docstore.reader', run_name='__main__')"
    )
    monkeypatch.setattr(reader, "command", lambda: [*real[:3], "-c", hidden])
    pool = reader.ReaderPool(1)
    try:
        left_out = pool.read("pdf", "kettle.pdf", SMALL_PDF)
        markdown = pool.read("markdown", "notes.md", b"# Notes\n\nDescale monthly.\n")
    finally:
        pool.close()
    assert left_out == {"ok": False, "reason": pdf.not_installed()}
    assert markdown["ok"] and markdown["passages"][0][2] == "Notes\n\nDescale monthly."


def test_looking_for_pypdf_does_not_import_it(monkeypatch):
    monkeypatch.delitem(sys.modules, "pypdf", raising=False)
    found = pdf.installed()
    assert "pypdf" not in sys.modules
    assert found == (pdf.missing() is None)
