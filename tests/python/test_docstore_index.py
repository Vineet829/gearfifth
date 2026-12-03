"""Docs mode's folder survey, private index, refresh and search, end to end."""

import os
import sqlite3
import stat
import sys
import threading
import time

import pytest
from docstore_fixtures import make

import gearfifth.docstore as docstore
from gearfifth.docstore import discover, kinds, pdf, reader, store
from gearfifth.protocol import GearFifthError


@pytest.fixture
def home(tmp_path):
    path = tmp_path / "home"
    path.mkdir()
    return path


@pytest.fixture
def folder(tmp_path):
    path = tmp_path / "docs"
    (path / "garden").mkdir(parents=True)
    (path / "guide.md").write_text(
        "# Kettle guide\n\nIntro.\n\n## Descaling\n\nDescale every three months with citric "
        "acid.\n\n## Warranty\n\nThe warranty covers parts for 24 months.\n"
    )
    (path / "notes.txt").write_text("Shopping list\n\nflour, eggs, café au lait\n")
    (path / "garden" / "plants.xlsx").write_bytes(
        make.xlsx({"Beds": [["Bed", "Plant"], ["North", "Tomatoes"], ["South", "Basil"]]})
    )
    (path / "garden" / "minutes.docx").write_bytes(
        make.docx([("Heading1", "Fence"), (None, "The fence repair was approved in March.")])
    )
    return path


def index_files(index) -> dict[str, str]:
    connection = sqlite3.connect(index.path)
    try:
        return dict(connection.execute("SELECT path, state FROM files ORDER BY path"))
    finally:
        connection.close()


def integrity(index) -> None:
    connection = sqlite3.connect(index.path)
    try:
        assert connection.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        connection.execute("INSERT INTO passages_fts (passages_fts) VALUES ('integrity-check')")
        orphans = connection.execute(
            "SELECT count(*) FROM passages_fts WHERE rowid NOT IN (SELECT id FROM passages)"
        ).fetchone()[0]
        assert orphans == 0
    finally:
        connection.close()


# --- survey ---------------------------------------------------------------------------------


def test_survey_counts_what_will_be_read_and_says_what_is_left_out(folder, tmp_path, monkeypatch):
    (folder / "manual.pdf").write_bytes(b"%PDF-1.7\n")
    (folder / "old.doc").write_bytes(b"\xd0\xcf\x11\xe0")
    (folder / ".env").write_text("TOKEN=1")
    (folder / "credentials.json").write_text("{}")
    (folder / "photo.jpg").write_bytes(b"\xff\xd8")
    (folder / ".hidden").mkdir()
    (folder / ".hidden" / "secret.md").write_text("# no")
    (folder / "node_modules").mkdir()
    (folder / "node_modules" / "readme.md").write_text("# no")
    (folder / "venv").mkdir()
    (folder / "venv" / "pyvenv.cfg").write_text("home = /usr")
    (folder / "venv" / "notes.md").write_text("# no")
    (folder / "build").mkdir()
    (folder / "build" / "out.md").write_text("# ignored")
    (folder / ".gitignore").write_text("build/\n")
    (folder / "big.txt").write_bytes(b"x" * 200_000)
    outside = tmp_path / "outside.md"
    outside.write_text("# private")
    (folder / "link.md").symlink_to(outside)
    (folder / "elsewhere").symlink_to(tmp_path)
    monkeypatch.setattr(kinds, "MAX_FILE_BYTES", 100_000)
    monkeypatch.setattr(pdf, "installed", lambda: False)  # PDF reading is an optional extra

    survey = docstore.survey(folder)
    assert survey.folder == folder.resolve()
    assert survey.documents == 4
    assert survey.kinds == {"Excel": 1, "Markdown": 1, "Text": 1, "Word": 1}
    assert survey.bytes == sum(
        (folder / name).stat().st_size
        for name in ("guide.md", "notes.txt", "garden/plants.xlsx", "garden/minutes.docx")
    )
    assert survey.left_out == [
        (".env", discover.PROTECTED),
        ("big.txt", "larger than 0 MB"),
        ("credentials.json", discover.PROTECTED),
        ("elsewhere", discover.LINK),
        ("link.md", discover.LINK),
        ("manual.pdf", pdf.not_installed()),
        ("old.doc", "older Word format (.doc); save it as .docx to include it"),
    ]


def test_survey_stops_at_the_document_limit(folder, monkeypatch):
    monkeypatch.setattr(kinds, "MAX_DOCUMENTS", 2)
    survey = docstore.survey(folder)
    assert survey.documents == 2
    assert survey.left_out == [
        (".", "more than 2 documents; only the first 2 are read; choose a smaller folder")
    ]


def test_survey_refuses_missing_and_protected_folders(tmp_path):
    with pytest.raises(GearFifthError) as missing:
        docstore.survey(tmp_path / "nowhere")
    assert missing.value.code == "path_not_found"
    keys = tmp_path / ".ssh"
    keys.mkdir()
    with pytest.raises(GearFifthError) as protected:
        docstore.survey(keys)
    assert protected.value.code == "policy_denied"


# --- the index ------------------------------------------------------------------------------


def test_build_makes_a_private_index_outside_the_folder(folder, home):
    index = docstore.build(folder, home=home)
    try:
        expected = docstore.index_path(folder, home)
        assert index.path == expected and expected.is_file()
        assert expected.parent.parent == home / ".gearfifth" / "docs"
        assert not expected.is_relative_to(folder)
        assert stat.S_IMODE(expected.stat().st_mode) == 0o600
        for directory in (expected.parent, expected.parent.parent, home / ".gearfifth"):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        assert sorted(os.listdir(expected.parent)) == ["index.sqlite", "lock", "meta.json"]
        assert index._query("PRAGMA journal_mode").fetchone()[0] == "delete"
        assert index.documents == 4 and index.passages == 6
        assert index.last_report.added == 4 and index.last_report.left_out == []
        integrity(index)
    finally:
        index.close()
    assert sorted(os.listdir(expected.parent)) == ["index.sqlite", "lock", "meta.json"]
    reopened = docstore.open_index(folder, home=home)
    assert reopened.documents == 4
    reopened.close()


def test_search_finds_passages_with_their_file_and_location(folder, home):
    index = docstore.build(folder, home=home)
    try:
        best = index.search("How often should I descale the kettle?")[0]
        assert (best.file, best.location) == ("guide.md", "Descaling")
        assert "citric acid" in best.text and best.score > 0
        found = index.search("which bed has tomatoes", limit=3)
        assert (found[0].file, found[0].location) == ("garden/plants.xlsx", "sheet Beds, rows 2-3")
        assert index.search("fence repair")[0].file == "garden/minutes.docx"
        assert index.search("CAFE AU LAIT")[0].file == "notes.txt"
        assert index.search("what is it?") == [] and index.search("") == []
        scores = [passage.score for passage in index.search("months", limit=8)]
        assert scores == sorted(scores, reverse=True)
        assert len(index.search("the", limit=1)) <= 1
    finally:
        index.close()


def test_arabic_word_fallback_requires_one_unambiguous_source(tmp_path, home):
    docs = tmp_path / "arabic"
    docs.mkdir()
    marked = docs / "marked.txt"
    marked.write_text("هذا مَصْنَع.")
    (docs / "حَدِيقَة.txt").write_text("باب جديد.")
    index = docstore.build(docs, home=home)
    try:
        hits = index.search("مصنع")
        assert [(hit.file, hit.text, hit.location) for hit in hits] == [
            ("marked.txt", "هذا مَصْنَع.", "line 1")
        ]
        assert index.search("حديقة")[0].file == "حَدِيقَة.txt"
        assert not index._search("حديقة", 8, plain=True)

        other = docs / "another.txt"
        other.write_text("مَصْنَع آخر.")
        index.refresh()
        assert not index.search("مصنع", limit=1)
        other.unlink()
        marked.write_text("عِلْم أو عَلَم.")
        index.refresh()
        assert not index.search("مصنع")
        assert not index.search("علم")
    finally:
        index.close()


def test_read_returns_a_document_in_order_and_by_location(folder, home):
    index = docstore.build(folder, home=home)
    try:
        assert [passage.location for passage in index.read("guide.md")] == [
            "Kettle guide",
            "Descaling",
            "Warranty",
        ]
        assert [passage.text for passage in index.read("guide.md", "Warranty")] == [
            "Warranty\n\nThe warranty covers parts for 24 months."
        ]
        assert [passage.location for passage in index.read("garden/plants.xlsx", "sheet Beds")] == [
            "sheet Beds, rows 2-3"
        ]
        assert index.read("missing.md") == [] and index.read("guide.md", "Nowhere") == []
    finally:
        index.close()


def test_refresh_reads_only_what_changed(folder, home):
    index = docstore.build(folder, home=home)
    try:
        calls = []
        unchanged = index.refresh(progress=lambda *args: calls.append(args))
        assert (unchanged.added, unchanged.changed, unchanged.removed) == (0, 0, 0)
        assert calls == []  # nothing to read: progress is not even started

        # A touch without a change in content is not read into the index again.
        os.utime(folder / "notes.txt", (1, 1))
        touched = index.refresh(progress=lambda *args: calls.append(args))
        assert (touched.added, touched.changed, touched.removed) == (0, 0, 0)
        assert calls[-1] == (1, 1, "notes.txt")
        assert index.refresh(progress=lambda *args: calls.append(args)).changed == 0
        assert len(calls) == 2

        (folder / "guide.md").write_text("# Kettle guide\n\n## Warranty\n\nNow 36 months.\n")
        (folder / "notes.txt").unlink()
        (folder / "garden" / "minutes.docx").rename(folder / "garden" / "fence.docx")
        (folder / "new.md").write_text("# Compost\n\nTurn the heap weekly.\n")
        report = index.refresh()
        assert (report.added, report.changed, report.removed) == (2, 1, 2)
        assert index.documents == 4 == report.documents
        assert index.search("36 months")[0].file == "guide.md"
        assert index.search("citric acid") == []
        assert index.search("shopping flour") == []
        assert index.search("fence repair")[0].file == "garden/fence.docx"
        assert set(index_files(index)) == {
            "garden/fence.docx",
            "garden/plants.xlsx",
            "guide.md",
            "new.md",
        }
        integrity(index)
    finally:
        index.close()


def test_a_document_that_cannot_be_read_is_left_out_until_it_changes(folder, home):
    (folder / "broken.docx").write_bytes(b"not a zip at all")
    (folder / "empty.md").write_text("\n\n")
    index = docstore.build(folder, home=home)
    try:
        assert index.last_report.left_out == [
            ("broken.docx", "damaged or not a valid Word file"),
            ("empty.md", "no text found"),
        ]
        calls = []
        assert index.refresh(progress=lambda *args: calls.append(args)).left_out == (
            index.last_report.left_out
        )
        assert calls == []
        (folder / "broken.docx").write_bytes(make.docx([(None, "Now readable.")]))
        report = index.refresh()
        assert report.added == 1 and report.left_out == [("empty.md", "no text found")]
        assert index.search("readable")[0].file == "broken.docx"
    finally:
        index.close()


def test_a_link_swapped_in_after_the_walk_is_not_followed(folder, home, tmp_path, monkeypatch):
    secret = tmp_path / "secret.txt"
    secret.write_text("the vault code is 4711")
    found = discover.find(folder.resolve())
    target = found.documents[-1]
    (folder / target.path).unlink()
    (folder / target.path).symlink_to(secret)
    monkeypatch.setattr(discover, "find", lambda *args: found)
    index = docstore.build(folder, home=home)
    try:
        assert (target.path, discover.LINK) in index.last_report.left_out
        assert index.search("vault code 4711") == []
    finally:
        index.close()


def test_progress_comes_from_the_building_thread_and_cancel_keeps_finished_files(folder, home):
    for number in range(30):
        (folder / f"note{number:02}.md").write_text(f"# Note {number}\n\nTopic number{number}.\n")
    cancel = threading.Event()
    threads, seen = set(), []

    def progress(done, total, current):
        threads.add(threading.get_ident())
        seen.append((done, total, current))
        if done == 5:
            cancel.set()

    started = time.monotonic()
    index = docstore.build(folder, home=home, progress=progress, cancel=cancel)
    try:
        assert time.monotonic() - started < 10
        assert threads == {threading.get_ident()}
        assert seen[0] == (0, 34, "")
        assert 5 <= index.documents < 34
        integrity(index)
        indexed = index.documents
        assert indexed == len(index_files(index))
        report = index.refresh()
        assert report.added == 34 - indexed and index.documents == 34
        assert index.search("number29")[0].file == "note29.md"
    finally:
        index.close()


def test_search_works_while_another_thread_refreshes(folder, home):
    index = docstore.build(folder, home=home)
    for number in range(60):
        (folder / f"extra{number:02}.txt").write_text(f"extra file {number} about kettles\n")
    errors, results = [], []

    def refresh():
        try:
            index.refresh()
        except BaseException as error:  # pragma: no cover - reported below
            errors.append(error)

    worker = threading.Thread(target=refresh)
    worker.start()
    while worker.is_alive():
        results.append(len(index.search("descale")))
    worker.join()
    try:
        assert errors == [] and set(results) <= {1}
        assert index.documents == 64
    finally:
        index.close()


def test_only_one_refresh_at_a_time(folder, home):
    index = docstore.build(folder, home=home)
    other = docstore.open_index(folder, home=home)
    try:
        with store.lock_file(index.path.parent / "lock"):
            with pytest.raises(GearFifthError) as busy:
                other.refresh()
        assert busy.value.code == "busy"
    finally:
        index.close()
        other.close()


def test_a_damaged_index_is_reported_and_made_again(folder, home):
    docstore.build(folder, home=home).close()
    path = docstore.index_path(folder, home)
    path.write_bytes(b"this is not a database" * 100)
    with pytest.raises(docstore.IndexDamaged) as damaged:
        docstore.open_index(folder, home=home)
    assert damaged.value.code == "index_damaged" and "made again" in str(damaged.value)
    index = docstore.build(folder, home=home)
    try:
        assert index.documents == 4 and index.search("warranty")
    finally:
        index.close()


def test_forget_deletes_the_index_and_never_the_documents(folder, home):
    index = docstore.build(folder, home=home)
    directory = index.path.parent
    index.forget()
    assert not directory.exists() and docstore.open_index(folder, home=home) is None
    assert sorted(path.name for path in folder.rglob("*")) == [
        "garden",
        "guide.md",
        "minutes.docx",
        "notes.txt",
        "plants.xlsx",
    ]
    docstore.build(folder, home=home).close()
    path = docstore.index_path(folder, home)
    path.write_bytes(b"damaged")
    docstore.forget(folder, home=home)
    assert not path.parent.exists()
    with pytest.raises(GearFifthError):
        store.remove(folder)  # not an index folder: nothing is deleted
    assert (folder / "guide.md").exists()


def test_without_a_home_the_index_goes_to_the_default_home(folder, home, monkeypatch):
    from gearfifth import credentials

    monkeypatch.setattr(credentials, "default_home", lambda: home)
    index = docstore.build(folder)
    try:
        assert index.path == docstore.index_path(folder, home) == docstore.index_path(folder)
        reopened = docstore.open_index(folder)
        assert reopened.documents == index.documents
        reopened.close()
    finally:
        index.close()


def test_open_index_without_one_is_none(folder, home):
    assert docstore.open_index(folder, home=home) is None
    assert not (home / ".gearfifth").exists()


def test_missing_fts5_gives_a_plain_message(folder, home, monkeypatch):
    monkeypatch.setattr(store, "_FTS5", False)
    with pytest.raises(GearFifthError) as missing:
        docstore.build(folder, home=home)
    assert missing.value.code == "unavailable"
    assert "full-text search (FTS5" in str(missing.value) and sqlite3.sqlite_version in str(
        missing.value
    )


def test_this_python_has_fts5_with_the_tokenizer_options():
    store._FTS5 = None
    store.check_fts5()
    assert store._FTS5 is True


def test_the_index_size_limit_stops_reading_and_keeps_a_consistent_index(folder, home, monkeypatch):
    for number in range(40):
        words = " ".join(f"w{number}x{n}" for n in range(2000))
        (folder / f"bulk{number:02}.txt").write_text(words + "\n")
    monkeypatch.setattr(kinds, "MAX_INDEX_BYTES", 400 * 1024)
    index = docstore.build(folder, home=home)
    try:
        assert (".", store.FULL) in index.last_report.left_out
        assert 0 < index.documents < 44
        integrity(index)
        assert index.path.stat().st_size <= 400 * 1024
    finally:
        index.close()


def test_a_word_in_half_the_passages_or_more_is_not_ranked_in_a_large_index(
    tmp_path, home, monkeypatch
):
    # The rule is for speed in large indexes; ten passages stand in for 10,000 here.
    monkeypatch.setattr(store, "COMMON_WORDS_FROM", 10)
    folder = tmp_path / "common"
    folder.mkdir()
    for number in range(8):
        (folder / f"filler{number}.txt").write_text(f"widget filler text {number}\n")
    (folder / "rare1.txt").write_text("widget sprocket alignment\n")
    (folder / "rare2.txt").write_text("sprocket sprocket\n")
    index = docstore.build(folder, home=home)
    try:
        both = [(p.file, p.score) for p in index.search("widget sprocket", limit=20)]
        assert both == [(p.file, p.score) for p in index.search("sprocket", limit=20)]
        assert {file for file, _ in both} == {"rare1.txt", "rare2.txt"}
        assert len(index.search("widget", limit=20)) == 9  # alone, a common word is kept
        # When the other words match nothing, the common word is searched after all.
        assert len(index.search("widget gizmo", limit=20)) == 9
    finally:
        index.close()


def test_a_small_folder_keeps_every_word_of_a_question(tmp_path, home):
    folder = tmp_path / "small"
    folder.mkdir()
    (folder / "manual.md").write_text(
        "# Dishwasher\n\nThe SMS6 has three programs.\n\n"
        "## Warranty\n\nParts are covered for 24 months.\n"
    )
    index = docstore.build(folder, home=home)
    try:
        assert index.passages == 2
        # "warranty" is in one passage of two: half the index, and the word that matters.
        [found] = index.search("How long is the warranty?")
        assert found.location == "Warranty"
    finally:
        index.close()


# --- the reader process ---------------------------------------------------------------------


def test_the_reader_process_cannot_open_files_or_sockets():
    pool = reader.ReaderPool(1)
    try:
        assert pool.probe() == {"ok": True, "network_refused": True, "files_refused": True}
        reply = pool.read("docx", "a.docx", make.docx([(None, "inside the reader")]))
        assert reply["passages"] == [["paragraph 1", "", "inside the reader"]]
    finally:
        pool.close()


# A stand-in reader that says it is ready, then misbehaves.
READY = "import os, sys, time; os.write(1, b'\\0' * 7 + b'\\x0e{\"ready\":true}'); "


@pytest.mark.parametrize(
    ("program", "reason"),
    [
        (READY + "time.sleep(30)", reader.TIMED_OUT),
        (READY + "sys.stdin.buffer.read(12); os._exit(3)", reader.STOPPED),
        (READY + "sys.stdin.buffer.read(12); os._exit(86)", reader.TOO_MUCH_MEMORY),
    ],
)
def test_a_reader_that_hangs_or_dies_costs_only_its_file(
    folder, home, monkeypatch, program, reason
):
    (folder / "trouble.md").write_text("# Trouble\n")
    monkeypatch.setattr(kinds, "READ_SECONDS", 0.5)
    real = reader.command()

    def command():
        # Only the reader of trouble.md misbehaves: the first one started.
        command.count += 1
        return [sys.executable, "-c", program] if command.count == 1 else real

    command.count = 0
    monkeypatch.setattr(reader, "pool_size", lambda: 1)
    monkeypatch.setattr(store, "pool_size", lambda: 1)
    found = discover.find(folder.resolve())
    found.documents.sort(key=lambda candidate: candidate.path != "trouble.md")
    monkeypatch.setattr(discover, "find", lambda *args: found)
    monkeypatch.setattr(reader, "command", command)
    started = time.monotonic()
    index = docstore.build(folder, home=home)
    try:
        assert time.monotonic() - started < 15
        assert index.last_report.left_out == [("trouble.md", reason)]
        assert index.documents == 4
    finally:
        index.close()


def test_a_reader_that_cannot_start_is_an_error_not_a_left_out_file(folder, home, monkeypatch):
    monkeypatch.setattr(reader, "command", lambda: [sys.executable, "-c", "raise SystemExit(5)"])
    with pytest.raises(GearFifthError) as failed:
        docstore.build(folder, home=home)
    assert "could not start: it exited with status 5" in str(failed.value)
    index = docstore.open_index(folder, home=home)
    assert index.documents == 0  # nothing was marked as damaged
    index.close()


# --- questions as people type them ----------------------------------------------------------


QUESTIONS = [
    "",
    "   ",
    '"',
    '""',
    '"unbalanced quote',
    "NOT",
    "AND OR NOT NEAR",
    "warranty AND NOT kettle",
    "NEAR(warranty kettle, 3)",
    "warrant*",
    "^start",
    "head: warranty",
    "{head body}: warranty",
    "(warranty",
    "warranty)",
    "- warranty +kettle",
    "e-mail TCP/IP 3.5 C++ x86_64",
    "émoji 🙂 ✓",
    "\x00\x01 control",
    "the manual's l'eau don't",
    "保修期多长时间",
    "長い 日本語の 質問ですか",
    "보증 기간은 얼마나 되나요",
    "ภาษาไทย",
    "x" * 5000,
    " ".join(f"word{n}" for n in range(500)),
]


def test_no_question_breaks_search(folder, home):
    index = docstore.build(folder, home=home)
    try:
        for question in QUESTIONS:
            assert isinstance(index.search(question), list), question
        assert index.search("warranty AND NOT kettle")[0].location == "Warranty"
        assert index.search(None) == [] and index.search(12) == []
    finally:
        index.close()


def test_questions_become_quoted_or_queries():
    from gearfifth.docstore.query import expression

    assert expression("How often should I descale the kettle?") == (
        '"often" OR "descale" OR "kettle"'
    )
    assert expression("warranty AND NOT kettle*") == '"warranty" OR "kettle"'
    assert expression('Is "parts and labour" covered?') == '"parts and labour" OR "covered"'
    assert expression("the manual's e-mail, it's here") == '"manual" OR "e mail"'
    assert expression("Who are they?") == '"Who are they"'
    assert expression("保修期") == '"保 修" OR "修 期"'
    assert expression("?!") is None and expression("") is None


def test_case_accents_punctuation_phrases_and_scripts_without_spaces(tmp_path, home):
    folder = tmp_path / "mixed"
    folder.mkdir()
    (folder / "fr.md").write_text("# Café\n\nLe CRÈME BRÛLÉE se sert froid.\n")
    (folder / "net.txt").write_text("Send the e-mail over TCP/IP before 3.5 pm.\n")
    (folder / "zh.txt").write_text("本产品的保修期为两年，请保留购物收据。\n")
    (folder / "ja.txt").write_text("この製品の保証期間は一年です。\n")
    (folder / "ko.txt").write_text("이 제품의 보증 기간은 2년입니다.\n")
    (folder / "order.txt").write_text("cold brulee first, then creme\n")
    index = docstore.build(folder, home=home)
    try:
        # Words are ORed: both files match; a quoted phrase needs them side by side.
        assert {p.file for p in index.search("CRÈME brûlée")} == {"fr.md", "order.txt"}
        assert [p.file for p in index.search('"creme brulee"')] == ["fr.md"]
        assert [p.file for p in index.search("“Crème Brûlée”")] == ["fr.md"]
        assert index.search("Café?")[0].file == "fr.md"
        assert index.search("e-mail")[0].file == "net.txt"
        assert index.search("tcp/ip")[0].file == "net.txt"
        assert index.search("保修期多长")[0].file == "zh.txt"
        assert index.search("保証期間")[0].file == "ja.txt"
        assert index.search("보증 기간")[0].file == "ko.txt"
        assert index.search('"保修期"')[0].file == "zh.txt"
    finally:
        index.close()
