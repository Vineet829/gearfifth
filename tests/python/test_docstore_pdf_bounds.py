"""Oversized PDF files end at a limit, are listed as left out, and cost no other file.

Each file in docstore_fixtures/pdfs.HOSTILE is shaped like the files that make
PDF libraries loop or use a great deal of memory (pypdf has published such
advisories). They are read in the reader process, whose time and memory limits
(and pypdf's own limits, which docs mode sets) must end each of them.

These tests also bound themselves: a watchdog looks at every reader process they
start and ends one by its recorded process ID when it passes its memory limit by
far or lives too long, and the test then fails. A mistake in the reader's
limits cannot fill the machine's memory.
"""

import subprocess
import sys
import threading
import time

import pytest
from docstore_fixtures import make, pdfs

import gearfifth.docstore as docstore
from gearfifth.docstore import kinds, pdf, reader, store

pytestmark = pytest.mark.skipif(
    not pdf.installed(), reason="PDF reading needs the pdf extra: uv sync --extra pdf"
)

# The reader limits itself to READER_MEMORY (Linux: an address space of twice that).
WATCH_BYTES = (2 if sys.platform.startswith("linux") else 1) * kinds.READER_MEMORY + (512 << 20)
WATCH_SECONDS = kinds.READ_SECONDS + 60

BOUNDED = {reader.TIMED_OUT, reader.TOO_MUCH_MEMORY, reader.STOPPED, pdf.TOO_COMPLEX, pdf.DAMAGED}


def resident_bytes(pid: int) -> int:
    shown = subprocess.run(
        ["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=10
    ).stdout.strip()
    return int(shown) * 1024 if shown.isdigit() else 0


@pytest.fixture
def watchdog(monkeypatch):
    """Every reader process the test starts, watched; yields the peak memory by process ID."""
    started: list[tuple[subprocess.Popen, float]] = []
    peaks: dict[int, int] = {}
    ended: list[str] = []
    stop = threading.Event()
    start = reader._Reader._start

    def recorded(self):
        start(self)
        started.append((self.process, time.monotonic()))

    def watch():
        while not stop.wait(0.1):
            for process, since in list(started):
                if process.poll() is not None:
                    continue
                size = resident_bytes(process.pid)
                peaks[process.pid] = max(peaks.get(process.pid, 0), size)
                age = time.monotonic() - since
                if (size > WATCH_BYTES or age > WATCH_SECONDS) and process.poll() is None:
                    process.kill()  # this reader's own recorded process, not yet waited for
                    ended.append(f"reader {process.pid}: {size >> 20} MB after {age:.0f} s")

    monkeypatch.setattr(reader._Reader, "_start", recorded)
    thread = threading.Thread(target=watch, name="reader-watchdog", daemon=True)
    thread.start()
    try:
        yield peaks
    finally:
        stop.set()
        thread.join(10)
        for process, _ in started:
            if process.poll() is None:
                process.kill()
                process.wait()
    assert not ended, f"the watchdog had to end reader processes: {ended}"


def build(tmp_path, files: dict[str, bytes]):
    folder, home = tmp_path / "docs", tmp_path / "home"
    folder.mkdir()
    home.mkdir()
    for name, data in files.items():
        (folder / name).write_bytes(data)
    return docstore.build(folder, home=home)


ORDINARY = {
    "kettle.pdf": pdfs.text_document([["Descale the kettle every three months."]]),
    "notes.md": b"# Notes\n\nThe kettle filter lifts out of the spout.\n",
    "plan.docx": make.docx([(None, "Buy a new kettle filter in May.")]),
}

# Shapes that may be read instead of left out, depending on the pypdf and Python
# versions: their page is valid, only the rest of the file is odd. Their visible text
# must then be all that comes out.
READABLE = {
    "nested-arrays": "A page.",
    "nested-dictionaries": "A page.",  # read on Python 3.12, refused on 3.13 and 3.14
    "circular-xref": "A page.",
    "circular-pages": "A page.",
    "whitespace-content": "After the spaces.",
    "whitespace-tail": "A page.",
    "whitespace-object": "A page.",
}


def test_each_hostile_file_ends_at_a_limit_and_every_other_file_is_read(
    tmp_path, monkeypatch, watchdog
):
    monkeypatch.setattr(store, "pool_size", lambda: 2)  # at most two readers at a time
    names = [name for name in pdfs.HOSTILE if name not in ("slow-pages", "inflating-pages")]
    files = {f"{name}.pdf": pdfs.HOSTILE[name][0]() for name in names}
    started = time.monotonic()
    index = build(tmp_path, {**files, **ORDINARY})
    try:
        elapsed = time.monotonic() - started
        left_out = dict(index.last_report.left_out)
        for name in names:
            file = f"{name}.pdf"
            if file in left_out:
                assert left_out[file] in BOUNDED, (file, left_out[file])
            else:
                assert name in READABLE, f"{file} ({pdfs.HOSTILE[name][1]}) was read"
                assert [p.text for p in index.read(file)] == [READABLE[name]]
        for name in ("inflating-stream", "million-kids", "million-pages", "enormous-content"):
            assert left_out[f"{name}.pdf"] == pdf.TOO_COMPLEX  # pypdf's limits, set by docs mode
        assert {p.file for p in index.search("kettle")} == set(ORDINARY)
        assert elapsed < kinds.READ_SECONDS
    finally:
        index.close()


def test_a_pdf_that_reads_for_too_long_ends_at_the_time_limit(monkeypatch, watchdog):
    monkeypatch.setattr(kinds, "READ_SECONDS", 3.0)
    pool = reader.ReaderPool(1)
    try:
        started = time.monotonic()
        slow = pool.read("pdf", "slow-pages.pdf", pdfs.slow_pages())
        elapsed = time.monotonic() - started
        after = pool.read("pdf", "kettle.pdf", ORDINARY["kettle.pdf"])
    finally:
        pool.close()
    assert slow == {"ok": False, "reason": reader.TIMED_OUT}
    assert 3.0 <= elapsed < 10
    assert [text for _, _, text in after["passages"]] == ["Descale the kettle every three months."]


def test_a_pdf_that_needs_too_much_memory_ends_at_the_memory_limit(watchdog):
    pool = reader.ReaderPool(1)
    try:
        pool.probe()
        pid = pool._all[0].process.pid
        greedy = pool.read("pdf", "inflating-pages.pdf", pdfs.inflating_pages())
        after = pool.read("pdf", "kettle.pdf", ORDINARY["kettle.pdf"])
    finally:
        pool.close()
    assert greedy == {"ok": False, "reason": reader.TOO_MUCH_MEMORY}
    assert [text for _, _, text in after["passages"]] == ["Descale the kettle every three months."]
    assert watchdog.get(pid, 0) < WATCH_BYTES


@pytest.mark.skipif(sys.platform != "darwin", reason="Linux limits the address space instead")
def test_the_memory_limit_holds_when_the_system_compresses_the_readers_memory(
    monkeypatch, watchdog
):
    # A Mac short of memory compresses a reader's pages, so its peak resident size
    # can stay under the limit while it holds far more. This reader sees its peak
    # resident size as such a Mac shows it (64 MB) and has a limit of 256 MB; the
    # PDF's streams inflate to 360 MB, and the read must still end at the limit.
    real = reader.command()
    compressed = (
        "import resource, runpy, types; from gearfifth.docstore import kinds; "
        "kinds.READER_MEMORY = 256 << 20; "
        "resource.getrusage = lambda who: types.SimpleNamespace(ru_maxrss=64 << 20); "
        "runpy.run_module('gearfifth.docstore.reader', run_name='__main__')"
    )
    monkeypatch.setattr(reader, "command", lambda: [*real[:3], "-c", compressed])
    pool = reader.ReaderPool(1)
    try:
        greedy = pool.read("pdf", "inflating-pages.pdf", pdfs.inflating_pages(6, 60))
        after = pool.read("pdf", "kettle.pdf", ORDINARY["kettle.pdf"])
    finally:
        pool.close()
    assert greedy == {"ok": False, "reason": reader.TOO_MUCH_MEMORY}
    assert [text for _, _, text in after["passages"]] == ["Descale the kettle every three months."]


def test_a_stream_that_inflates_to_gigabytes_stops_at_pypdfs_limit_in_this_process_too():
    # The limits are set for each read and only for it (pypdf keeps them per context).
    import pypdf

    started = time.monotonic()
    reply = reader.read_document("pdf", "inflating.pdf", pdfs.inflating_stream())
    assert reply == {"ok": False, "reason": pdf.TOO_COMPLEX}
    assert time.monotonic() - started < 10
    assert pypdf.get_configuration() == pypdf.Configuration()


def test_the_zero_stream_writer_is_a_real_zlib_stream():
    import zlib

    assert zlib.decompress(pdfs.zeros(3)) == bytes(3 << 20)
