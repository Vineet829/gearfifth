"""Documents in ordinary sessions: read opens them, grep searches inside them, and
list and glob name them; no command, flag, mode or index is needed.

Every test uses a temporary home and made-up documents; the model is scripted.
"""

import asyncio
import json
import os
import re
import sys
import threading
import time

import pytest
from docstore_fixtures import make, pdfs
from test_core import answer, call, setup

from gearfifth.docstore import pdf as pdf_reader
from gearfifth.tools import ToolRegistry, documents

# These read PDF files, which need the pdf extra; without it the gate still passes.
NEEDS_PDF = pytest.mark.skipif(
    not pdf_reader.installed(), reason="PDF reading needs the pdf extra: uv sync --extra pdf"
)

MANUAL_PAGES = [
    ["Dishwasher SMS6. It has three programs: eco, quick and intensive."],
    ["Warranty. Parts are covered for 24 months and labour for 12 months."],
    ["Cleaning. Rinse the filter under running water every week."],
]

DOCUMENTS = {
    "manual.pdf": (
        pdfs.text_document([["The warranty lasts two years."], ["Descale."]]),
        "[page 1]",
    ),
    "terms.docx": (
        make.docx([("Heading1", "Warranty"), (None, "Parts are covered for 24 months.")]),
        "[Warranty]",
    ),
    "costs.xlsx": (make.xlsx({"Costs": [["Item", "Price"], ["Pump", 40]]}), "[sheet Costs"),
    "intro.pptx": (make.pptx([("Overview", ["Three programs"], None)]), "[slide 1]"),
    "terms.odt": (make.odt([("Heading1", "Warranty"), (None, "Parts are covered.")]), "[Warranty]"),
    "costs.ods": (make.ods({"Costs": [["Item", "Price"], ["Pump", 40]]}), "[sheet Costs"),
    "intro.odp": (make.odp([("Overview", ["Three programs"], None)]), "[slide 1]"),
    "book.epub": (
        make.epub("Manual", [("Warranty", "<h1>Warranty</h1><p>Two years.</p>")]),
        "[Warranty]",
    ),
    "claim.eml": (make.eml("Warranty claim", "The pump failed after a year."), "[Warranty claim]"),
    "mail.mbox": (
        make.mbox([make.eml("First", "Hello one."), make.eml("Second", "Hello two.")]),
        "[message 2 · Second]",
    ),
}
TEXT = {
    "manual.pdf": "The warranty lasts two years.",
    "terms.docx": "Parts are covered for 24 months.",
    "costs.xlsx": "Pump | 40",
    "intro.pptx": "Three programs",
    "terms.odt": "Parts are covered.",
    "costs.ods": "Pump | 40",
    "intro.odp": "Three programs",
    "book.epub": "Two years.",
    "claim.eml": "The pump failed after a year.",
    "mail.mbox": "Hello two.",
}


def finished(session):
    return [e["kind"]["result"] for e in session.events if e["kind"]["type"] == "tool_finished"]


async def run(agent, session, prompt="work"):
    try:
        return await agent.run_task(prompt)
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


# ------------------------------------------------------------------------ read


@pytest.mark.asyncio
@pytest.mark.parametrize("name", list(DOCUMENTS))
@NEEDS_PDF
async def test_read_opens_each_kind_of_document_as_text_with_its_places(tmp_path, name):
    agent, _, session, workspace, _ = setup(tmp_path, [call("read", {"path": name}), answer()])
    data, marker = DOCUMENTS[name]
    (workspace / name).write_bytes(data)
    await run(agent, session)
    [result] = finished(session)
    output = result["output"]
    assert result["status"] == "success", output
    assert output.startswith(f"{name} (") and " as text, " in output.splitlines()[0]
    assert re.search(r"^\d+: " + re.escape(marker), output, re.M), output
    assert TEXT[name] in output
    # The text is not the file's bytes: it never counts as read for an edit.
    assert "observed" not in result


@pytest.mark.asyncio
@NEEDS_PDF
async def test_a_long_document_continues_at_start_line_like_a_text_file(tmp_path):
    pages = [[f"Page {number} says {number * 7}."] for number in range(1, 301)]
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call("read", {"path": "long.pdf"}, "a"),
            call("read", {"path": "long.pdf", "start_line": 801}, "b"),
            answer(),
        ],
    )
    (workspace / "long.pdf").write_bytes(pdfs.text_document(pages))
    await run(agent, session)
    first, second = finished(session)
    assert first["truncated"] and "[continue at start_line=201; " in first["output"]
    assert "lines total]" in first["output"] and "Page 300" not in first["output"]
    # Each page is its [page N] line, its text and an empty line.
    assert "[continue at start_line=201; 899 lines total]" in first["output"]
    assert "\n801: " in second["output"] and "899: Page 300 says 2100." in second["output"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "data", "reason"),
    [
        (
            "scan.pdf",
            pdfs.document([pdfs.DRAW_IMAGE], image=True),
            "a scanned PDF with no text",
        ),
        (
            "locked.pdf",
            pdfs.encrypted_document(["Secret."], user=b"pw", owner=b"owner"),
            "password-protected",
        ),
        ("old.doc", b"\xd0\xcf\x11\xe0", "older Word format (.doc); save it as .docx"),
    ],
)
@NEEDS_PDF
async def test_a_document_read_cannot_open_gives_the_stores_plain_reason(
    tmp_path, name, data, reason
):
    agent, _, session, workspace, _ = setup(tmp_path, [call("read", {"path": name}), answer()])
    (workspace / name).write_bytes(data)
    await run(agent, session)
    [result] = finished(session)
    assert result["status"] == "failed" and reason in result["error"]["message"], result


@pytest.mark.asyncio
async def test_without_the_pdf_extra_read_names_the_command_that_adds_it(tmp_path, monkeypatch):
    from gearfifth.docstore import pdf

    monkeypatch.setattr(pdf, "installed", lambda: False)
    agent, _, session, workspace, _ = setup(tmp_path, [call("read", {"path": "a.pdf"}), answer()])
    (workspace / "a.pdf").write_bytes(pdfs.text_document([["Text."]]))
    await run(agent, session)
    [result] = finished(session)
    assert "PDF reading is not installed; run uv sync --extra pdf" in result["error"]["message"]


@pytest.mark.asyncio
async def test_without_the_pdf_extra_grep_names_the_command_that_adds_it_once(
    tmp_path, monkeypatch
):
    from gearfifth.docstore import pdf

    monkeypatch.setattr(pdf, "installed", lambda: False)
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call("grep", {"pattern": "warranty"}, "a"),
            call("grep", {"pattern": "drain"}, "b"),
            answer(),
        ],
    )
    papers(workspace)
    for name in ("a.pdf", "b.pdf", "c.pdf"):
        (workspace / name).write_bytes(pdfs.text_document([["The warranty lasts."]]))
    await run(agent, session)
    first, second = finished(session)
    missing = pdf.not_installed()
    # The reason, with its command, once for every PDF that shares it.
    assert first["output"].splitlines() == [
        "app.py:1:def warranty_months():",
        "terms.docx:9:[Warranty] The warranty does not cover a blocked drain.",
        f"[4 documents not searched: a.pdf, b.pdf, c.pdf and 1 more ({missing}).]",
    ]
    assert second["output"].count(missing) == 1
    # The person is told once in the session, not only the model.
    warnings = [e["kind"]["message"] for e in session.events if e["kind"]["type"] == "warning"]
    assert warnings == [f"PDF files were not searched: {missing}"]


@pytest.mark.asyncio
async def test_a_document_read_runs_the_users_read_hooks(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [call("read", {"path": "terms.docx"}), answer()],
        hooks={
            "check": {
                "command": sys.executable,
                "args": ["-c", "raise SystemExit(2)"],
                "tools": ["read"],
            }
        },
    )
    (workspace / "terms.docx").write_bytes(DOCUMENTS["terms.docx"][0])
    await run(agent, session)
    kinds = [event["kind"] for event in session.events]
    assert any(item["type"] == "hook_finished" and item["status"] == "failed" for item in kinds)
    assert not any(item["type"] == "tool_started" for item in kinds)


@pytest.mark.asyncio
@pytest.mark.parametrize("passes", [True, False])
async def test_an_attached_file_passes_through_the_users_read_hooks(tmp_path, passes):
    # As a read the model asks for: before it, the hook decides; after it, it runs too.
    marker = tmp_path / "hook-ran"
    script = (
        f"import pathlib, sys; pathlib.Path({str(marker)!r}).open('a').write('x');"
        f" sys.exit({0 if passes else 2})"
    )
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [answer()],
        hooks={
            "check": {"command": sys.executable, "args": ["-c", script], "tools": ["read"]},
            "after": {
                "command": sys.executable,
                "args": ["-c", script],
                "tools": ["read"],
                "event": "after_tool",
            },
        },
    )
    (workspace / "notes.txt").write_text("private notes\n")
    agent.attach("notes.txt")
    await run(agent, session)
    kinds = [event["kind"] for event in session.events]
    finished_hooks = [item for item in kinds if item["type"] == "hook_finished"]
    (message,) = [item for item in kinds if item["type"] == "user_message"]
    if passes:
        assert [item["status"] for item in finished_hooks] == ["success", "success"]
        assert "private notes" in message["attachments"][0]["text"]
        assert marker.read_text() == "xx"
    else:
        assert [item["status"] for item in finished_hooks] == ["failed"]
        assert "attachments" not in message
        assert any(
            item["type"] == "warning" and item["message"].startswith("Could not attach ")
            for item in kinds
        )


def test_list_and_glob_show_documents_as_what_they_are(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "manual.pdf").write_bytes(b"%PDF-1.4\n")
    (workspace / "terms.docx").write_bytes(b"PK")
    (workspace / "main.py").write_text("print('hi')\n")
    (tmp_path / "home").mkdir()
    tools = ToolRegistry(workspace, {"home": str(tmp_path / "home")})
    listed = asyncio.run(tools.execute({"id": "l", "name": "list", "arguments": {}}))
    assert listed["output"].splitlines() == ["main.py", "manual.pdf  [PDF]", "terms.docx  [Word]"]
    globbed = asyncio.run(
        tools.execute({"id": "g", "name": "glob", "arguments": {"pattern": "*.pdf"}})
    )
    assert globbed["output"] == "manual.pdf  [PDF]"


# ------------------------------------------------------------------------ grep


def papers(workspace):
    """A folder of code with a PDF manual and a Word file of terms."""
    (workspace / "specs").mkdir(exist_ok=True)
    (workspace / "specs" / "manual.pdf").write_bytes(pdfs.text_document(MANUAL_PAGES))
    (workspace / "terms.docx").write_bytes(
        make.docx(
            [
                ("Heading1", "Returns"),
                (None, "Returns are accepted within 30 days of delivery."),
                ("Heading1", "Warranty"),
                (None, "The warranty does not cover a blocked drain."),
            ]
        )
    )
    (workspace / "app.py").write_text("def warranty_months():\n    return 24\n")


@pytest.mark.asyncio
@NEEDS_PDF
async def test_grep_finds_a_phrase_inside_a_pdf_and_a_word_file_and_read_follows(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call("grep", {"pattern": "covered for 24 months"}, "a"),
            call("grep", {"pattern": "blocked drain"}, "b"),
            call("read", {"path": "specs/manual.pdf", "start_line": 4, "max_lines": 2}, "c"),
            call("grep", {"pattern": "warranty", "literal": False}, "d"),
            answer(),
        ],
    )
    papers(workspace)
    await run(agent, session)
    pdf_hit, word_hit, read, pattern = finished(session)
    assert pdf_hit["output"] == (
        "specs/manual.pdf:5:[page 2] Warranty. Parts are covered for 24 months and labour "
        "for 12 months."
    )
    assert word_hit["output"] == (
        "terms.docx:9:[Warranty] The warranty does not cover a blocked drain."
    )
    assert read["output"].splitlines()[1:3] == [
        "4: [page 2]",
        "5: Warranty. Parts are covered for 24 months and labour for 12 months.",
    ]
    # A pattern search, as for text files: code and documents together.
    assert pattern["output"].splitlines() == [
        "app.py:1:def warranty_months():",
        "terms.docx:9:[Warranty] The warranty does not cover a blocked drain.",
    ]


@pytest.mark.asyncio
async def test_grep_in_a_folder_without_documents_is_unchanged(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path, [call("grep", {"pattern": "nothing here"}), answer()]
    )
    (workspace / "app.py").write_text("print('hi')\n")
    await run(agent, session)
    [result] = finished(session)
    assert result["output"] == "No matches"
    assert not (tmp_path / "home" / ".gearfifth" / "cache").exists()


@pytest.mark.asyncio
@NEEDS_PDF
async def test_grep_says_in_one_line_which_documents_it_did_not_search_and_why(
    tmp_path, monkeypatch
):
    monkeypatch.setattr(documents, "SEARCH_BYTES", 1)
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [call("grep", {"pattern": "blocked drain"}, "a"), answer()],
    )
    papers(workspace)
    (workspace / "scan.pdf").write_bytes(pdfs.document([pdfs.DRAW_IMAGE], image=True))
    (workspace / "old.doc").write_bytes(b"\xd0\xcf\x11\xe0")
    await run(agent, session)
    [result] = finished(session)
    assert result["output"].splitlines() == [
        "No matches",
        "[4 documents not searched: old.doc (older Word format (.doc); save it as .docx to "
        "include it); scan.pdf, specs/manual.pdf, terms.docx (over this search's size "
        "limit). grep again goes on with them; read opens one directly.]",
    ]
    # Within the budget, the next search reads them; a scanned PDF says why it has no text.
    monkeypatch.setattr(documents, "SEARCH_BYTES", 200 * 1024 * 1024)
    agent, _, session, workspace, _ = setup(
        tmp_path, [call("grep", {"pattern": "blocked drain"}, "b"), answer()]
    )
    await run(agent, session)
    [result] = finished(session)
    assert result["output"].splitlines()[0].startswith("terms.docx:9:[Warranty] ")
    assert "scan.pdf (a scanned PDF with no text)" in result["output"]
    assert "grep again" not in result["output"]


SLOW_GREP = {"id": "g", "name": "grep", "arguments": {"pattern": "Slow"}}


@pytest.fixture
def slow_pdf(tmp_path, monkeypatch):
    """The tools of a folder that holds a PDF which takes seconds to read, where one
    grep may spend half a second on documents; with the reader processes started."""
    from gearfifth.docstore import reader

    monkeypatch.setattr(documents, "SEARCH_SECONDS", 0.5)
    started = []
    start = reader._Reader._start

    def recorded(self):
        start(self)
        started.append(self.process)

    monkeypatch.setattr(reader._Reader, "_start", recorded)
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "slow.pdf").write_bytes(pdfs.slow_pages(2, 600_000))
    (tmp_path / "home").mkdir()
    tools = ToolRegistry(workspace, {"home": str(tmp_path / "home")})
    try:
        yield tools, started
    finally:
        asyncio.run(tools.close())


@NEEDS_PDF
def test_a_document_one_grep_cannot_finish_is_read_on_and_a_later_grep_searches_it(slow_pdf):
    tools, started = slow_pdf
    outputs = []
    give_up = time.monotonic() + 30
    while time.monotonic() < give_up:
        began = time.monotonic()
        result = asyncio.run(tools.execute(SLOW_GREP))
        assert time.monotonic() - began < 2.0, result  # never far past its half second
        outputs.append(result["output"])
        if not result["output"].startswith("No matches"):
            break
    assert outputs[0] == (
        "No matches\n[1 document not searched: slow.pdf (not finished in this search's "
        "time). grep again goes on with them; read opens one directly.]"
    )
    assert outputs[-1] == "slow.pdf:2:[page 1] Slow\nslow.pdf:5:[page 2] Slow"
    # One read went on from grep to grep, never started again, and its text is kept;
    # its reader process ends once it is done.
    assert asyncio.run(tools.execute(SLOW_GREP))["output"] == outputs[-1]
    [process] = started
    process.wait(timeout=10)


@NEEDS_PDF
def test_a_read_left_going_still_ends_at_the_readers_time_limit(slow_pdf, monkeypatch):
    from gearfifth.docstore import kinds, reader

    tools, started = slow_pdf
    monkeypatch.setattr(kinds, "READ_SECONDS", 1.0)
    output = asyncio.run(tools.execute(SLOW_GREP))["output"]
    assert "(not finished in this search's time)" in output
    give_up = time.monotonic() + 15
    while "(not finished in this search's time)" in output and time.monotonic() < give_up:
        output = asyncio.run(tools.execute(SLOW_GREP))["output"]
    assert output == f"No matches\n[1 document not searched: slow.pdf ({reader.TIMED_OUT}).]"
    assert len(started) == 1 and started[0].poll() is not None


@NEEDS_PDF
def test_cancelling_a_grep_ends_the_document_read_it_waits_for(slow_pdf):
    tools, started = slow_pdf
    cancel = threading.Event()
    threading.Timer(0.2, cancel.set).start()
    result = asyncio.run(tools.execute(SLOW_GREP, {"cancel": cancel}))
    assert result["status"] == "failed" and result["error"]["code"] == "cancelled", result
    [process] = started
    assert process.poll() is not None


@NEEDS_PDF
def test_closing_the_tools_ends_a_read_left_going(slow_pdf):
    tools, started = slow_pdf
    asyncio.run(tools.execute(SLOW_GREP))
    [process] = started
    assert process.poll() is None  # still reading, for the next grep
    asyncio.run(tools.close())
    assert process.poll() is not None


@pytest.mark.asyncio
@NEEDS_PDF
async def test_the_text_cache_is_reused_and_read_again_after_a_change(tmp_path, monkeypatch):
    from gearfifth.docstore import reader

    agent, _, session, workspace, _ = setup(
        tmp_path, [call("grep", {"pattern": "30 days"}), answer()]
    )
    papers(workspace)
    await run(agent, session)
    cache = tmp_path / "home" / ".gearfifth" / "cache" / "document-text"
    entries = sorted(cache.iterdir())
    assert len(entries) == 2  # the PDF and the Word file
    assert oct(cache.stat().st_mode & 0o777) == "0o700"
    assert {oct(entry.stat().st_mode & 0o777) for entry in entries} == {"0o600"}
    assert not any(path.name.endswith(".json") for path in workspace.rglob("*"))

    # Cached: no reader process is started for the next search.
    def no_reader(*args, **kwargs):
        raise AssertionError("the reader ran for a cached document")

    monkeypatch.setattr(reader.ReaderPool, "read", no_reader)
    agent, _, session, workspace, _ = setup(
        tmp_path, [call("grep", {"pattern": "30 days"}), answer()]
    )
    await run(agent, session)
    [result] = finished(session)
    assert result["output"].startswith("terms.docx:4:[Returns] Returns are accepted")

    # A changed file is read again.
    monkeypatch.undo()
    terms = workspace / "terms.docx"
    terms.write_bytes(make.docx([("Heading1", "Returns"), (None, "Returns within 60 days.")]))
    agent, _, session, workspace, _ = setup(
        tmp_path, [call("grep", {"pattern": "60 days"}), answer()]
    )
    await run(agent, session)
    [result] = finished(session)
    assert result["output"] == "terms.docx:4:[Returns] Returns within 60 days."
    assert len(list(cache.iterdir())) == 3


def test_the_text_cache_drops_the_least_recently_used_first(tmp_path):
    cache = documents.TextCache(tmp_path)
    for number in range(3):
        cache.put(f"k{number}", {"lines": ["x" * 1000], "places": []})
        path = cache.root / f"k{number}.json"
        os.utime(path, ns=(number * 10**9, number * 10**9))
    assert cache.get("k0") is not None  # used now: the newest
    cache.trim(limit=2500)
    assert sorted(path.name for path in cache.root.iterdir()) == ["k0.json", "k2.json"]


@pytest.mark.asyncio
@NEEDS_PDF
async def test_grep_lists_hits_by_line_number_and_a_document_is_never_edited_as_text(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call("grep", {"pattern": "x"}, "a"),
            call("read", {"path": "terms.docx"}, "b"),
            call("edit", {"path": "terms.docx", "old": "Returns", "new": "Refunds"}, "c"),
            answer(),
        ],
    )
    (workspace / "a.py").write_text("".join(f"x{number}\n" for number in range(1, 12)))
    papers(workspace)
    await run(agent, session)
    grep, read = finished(session)[:2]
    assert [line.split(":")[1] for line in grep["output"].splitlines()] == [
        str(number) for number in range(1, 12)
    ]
    assert read["status"] == "success"
    # Refused while the edit is prepared: nothing is asked and nothing runs.
    refusal = "terms.docx is a Word document: read shows its text, but it cannot be changed as text"
    assert refusal in json.dumps([event["kind"] for event in session.events])
    assert (workspace / "terms.docx").read_bytes().startswith(b"PK")


@pytest.mark.parametrize("name", ["notes.docx", "notes 10:30.docx"])
def test_grep_lists_the_hits_inside_a_document_by_line_number(tmp_path, name):
    workspace = tmp_path / "project"
    workspace.mkdir()
    (tmp_path / "home").mkdir()
    notes = make.docx([(None, f"kettle note {number}") for number in range(1, 6)])
    (workspace / name).write_bytes(notes)
    tools = ToolRegistry(workspace, {"home": str(tmp_path / "home")})
    try:
        result = asyncio.run(
            tools.execute({"id": "g", "name": "grep", "arguments": {"pattern": "kettle"}})
        )
    finally:
        asyncio.run(tools.close())
    # Line 10 comes last, not between 1 and 2 as it would sorted as text, also when
    # the name holds a colon.
    assert result["output"].splitlines() == [
        f"{name}:{line}:[paragraphs 1-5] kettle note {number}"
        for number, line in enumerate((2, 4, 6, 8, 10), 1)
    ]


@pytest.mark.asyncio
async def test_a_document_name_with_a_line_break_is_quoted_in_grep_hits(tmp_path):
    """As for other files (B7-17): a name cannot read as further lines of the result."""
    agent, _, session, workspace, _ = setup(
        tmp_path, [call("grep", {"pattern": "kettle"}), answer()]
    )
    forged = "a.docx\n99: kettle in a forged line.docx"
    (workspace / forged).write_bytes(make.docx([(None, "The kettle boils.")]))
    await run(agent, session)
    [result] = finished(session)
    lines = result["output"].splitlines()
    assert any(line.startswith(json.dumps(forged) + ":") for line in lines), lines
    assert not any(line.startswith("99: kettle") for line in lines)
