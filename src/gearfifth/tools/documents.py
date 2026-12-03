"""Documents in the ordinary file tools: read gives a document's text, grep searches
inside it, list and glob name its kind. No index, no question, no mode.

The text comes from the document store's reader process (docstore.reader), the
bounded process the index uses: Gear Fifth's own process never imports a
document library, and a damaged or oversized file only ends that process. The
text is laid out in lines, with a line such as ``[page 12 · Warranty]`` where
each place a person can find again starts, so that read's start_line and its
"continue at" line work on a document as they do on a text file, and a grep hit
names its line and its place.

Extracted text is kept in a private cache under ``~/.gearfifth/cache/document-text``
(never in the user's folder): one file for each version of a document, keyed by its
path, size and modification time and the reader's version, at most CACHE_BYTES in
all, the least recently used dropped first.

A grep spends at most SEARCH_SECONDS reading documents that are not in the cache.
A document whose reading is not finished when that time is up is not stopped: its
read goes on in the background, in the same reader process and within its limits
(time, memory, pages), and its text goes into the cache when it is done. The next
grep that meets the document waits for that read, within its own time, instead of
starting again, so grepping again goes on with it until it is searched. One such
read at a time goes on for one set of tools; it ends when they are closed.

HTML and other text formats are not converted: read gives them as they are, so
that they can be edited.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path

from ..protocol import GearFifthError

# Kinds of the document store whose text read takes from the reader process: formats
# text search cannot open (and email, whose bodies are often encoded).
OPENED = frozenset({"pdf", "docx", "xlsx", "pptx", "odt", "ods", "odp", "epub", "email", "mbox"})
# Formats the store names but cannot read, which are not text either.
UNREAD_BINARY = frozenset({".doc", ".xls", ".ppt", ".pdf"})

# The cache of extracted text, in all.
CACHE_BYTES = 256 * 1024 * 1024
# What one grep may spend reading documents that are not in the cache yet; a read
# not finished then goes on in the background for the next grep.
SEARCH_SECONDS = 10.0
SEARCH_BYTES = 200 * 1024 * 1024
# Version of the cached form; a change makes every entry be read again.
CACHE_FORM = 1


def kind(name: str) -> str | None:
    """The store's kind of a file name when read converts it, else None."""
    from ..docstore import kinds

    found = kinds.kind_of(name)
    return found if found in OPENED else None


def label(name: str) -> str:
    """What list and glob add after a document's path: "  [PDF]"; "" for other files."""
    found = kind(name)
    if found is None:
        return ""
    from ..docstore import kinds

    return f"  [{kinds.DISPLAY[found]}]"


def unreadable(path: Path) -> str | None:
    """The store's reason a document read cannot open is left out (an older Office
    format, a PDF without the PDF extra), or None."""
    if path.suffix.lower() not in UNREAD_BINARY:
        return None
    from ..docstore import kinds

    return kinds.not_read(path.name)


def is_document(path: Path) -> bool:
    """Whether grep takes this file's text from the cache instead of its bytes."""
    return kind(path.name) is not None or unreadable(path) is not None


def refuse_edit(path: Path, shown: str) -> None:
    """Refuse edit and write of an existing document read converts (PDF, Word…)."""
    found = kind(path.name)
    if found is not None:
        from ..docstore import kinds

        raise GearFifthError(
            "invalid_arguments",
            f"{shown} is a {kinds.DISPLAY[found]} document: read shows its text, but it "
            "cannot be changed as text",
        )


def render(passages: list) -> tuple[list[str], list[list]]:
    """A document's passages ([location, head, text]) as lines, and its places:
    [line index, location] for each ``[location]`` line, in order.

    A line ``[location]`` comes before the first passage of each new place; passages
    are separated by an empty line."""
    lines: list[str] = []
    places: list[list] = []
    previous = None
    for location, _head, text in passages:
        if lines:
            lines.append("")
        if location and location != previous:
            places.append([len(lines), location])
            lines.append(f"[{location}]")
        previous = location
        lines.extend(text.splitlines() or [""])
    return lines, places


class TextCache:
    """Extracted text of documents, kept privately between sessions."""

    def __init__(self, home: Path):
        self.root = Path(home) / ".gearfifth" / "cache" / "document-text"
        # The read a grep left going when its time was up (one at a time), and
        # the lock that guards it.
        self.going: _Reading | None = None
        self.lock = threading.Lock()

    def left_going(self, key: str) -> _Reading | None:
        """The read of this version of a document that a grep left going, if any."""
        with self.lock:
            going = self.going
        return going if going is not None and going.key == key else None

    def leave(self, reading: _Reading) -> bool:
        """Let a read go on after its grep: False when it is done already or another
        read goes on; then it stays the caller's."""
        with self.lock:
            if reading.done or self.going is not None:
                return False
            self.going, reading.left = reading, True
            return True

    def close(self) -> None:
        """End the read left going, if any: its reader process is stopped."""
        with self.lock:
            going = self.going
        if going is not None:
            going.end()

    def key(self, path: Path, info: os.stat_result, found: str) -> str:
        from ..docstore.store import READER_VERSION

        value = f"{CACHE_FORM}\0{READER_VERSION}\0{found}\0{os.path.realpath(path)}\0"
        value += f"{info.st_size}\0{info.st_mtime_ns}"
        return hashlib.sha256(value.encode()).hexdigest()

    def get(self, key: str) -> dict | None:
        from ..execution.storage import load_json

        path = self.root / f"{key}.json"
        try:
            value = load_json(path, 64 * 1024 * 1024)
            os.utime(path)  # Used now: the oldest are dropped first.
        except (OSError, GearFifthError):
            return None
        return value if value.get("form") == CACHE_FORM else None

    def put(self, key: str, value: dict) -> None:
        from ..execution.storage import save_json

        try:
            save_json(self.root / f"{key}.json", {"form": CACHE_FORM, **value})
            self.trim()
        except (OSError, GearFifthError, ValueError):
            pass  # A cache that cannot be written only means reading again next time.

    def trim(self, limit: int = CACHE_BYTES) -> None:
        entries = []
        with os.scandir(self.root) as found:
            for entry in found:
                if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False):
                    info = entry.stat(follow_symlinks=False)
                    entries.append((info.st_mtime_ns, info.st_size, entry.path))
        total = sum(size for _, size, _ in entries)
        for _, size, path in sorted(entries):
            if total <= limit:
                break
            try:
                os.unlink(path)
                total -= size
            except OSError:
                pass


def _text(reply: dict) -> dict:
    """What the cache keeps of the reader's reply: {"lines", "places"}, or {"reason"}."""
    from ..docstore import kinds

    if not reply.get("ok"):
        return {"reason": reply.get("reason") or "it could not be read"}
    lines, places = render(reply.get("passages") or [])
    if reply.get("truncated"):
        lines.append(f"[only the first {kinds.megabytes(kinds.MAX_TEXT_BYTES)} of its text]")
    return {"lines": lines, "places": places}


class _Reading:
    """One document's read in a reader process, waited for on a thread of its own, so
    that a grep whose time is up can leave it going (TextCache.leave). The reader's
    limits bound it as any read; its text goes into the cache when it is done."""

    def __init__(self, cache: TextCache, key: str, pool, found: str, name: str, data: bytes):
        self.cache, self.key, self.pool = cache, key, pool
        self.value: dict | None = None  # the text, once read
        self.error: Exception | None = None  # why the reader could not be used
        self.done = False
        self.left = False  # left going: it then closes its reader process when done
        self.finished = threading.Event()
        self._stop = threading.Event()
        self._thread = threading.Thread(
            target=self._run, args=(found, name, data), name="document-read", daemon=True
        )
        self._thread.start()

    def _run(self, found: str, name: str, data: bytes) -> None:
        from ..docstore import reader

        try:
            reply = self.pool.read(found, name, data, self._stop)
            self.value = _text(reply)
            self.cache.put(self.key, self.value)
        except reader.Cancelled:
            pass  # ended: neither text nor a reason to keep
        except Exception as error:
            self.error = error
        finally:
            with self.cache.lock:
                self.done = True
                if self.cache.going is self:
                    self.cache.going = None
                left = self.left
            self.finished.set()
            if left:
                self.pool.close()

    def end(self) -> None:
        """Stop the read, ending its reader process, and wait until it has ended."""
        self._stop.set()
        self._thread.join()


class Opener:
    """The documents one tool call opens: from the cache, else through one reader
    process, within the call's time and size budget for documents not cached yet.
    A read the call's time cuts short goes on for a later call (TextCache.leave)."""

    def __init__(self, cache: TextCache, cancel=None, *, seconds=None, budget=None):
        self.cache, self.cancel = cache, cancel
        self.deadline = time.monotonic() + (SEARCH_SECONDS if seconds is None else seconds)
        self.bytes_left = SEARCH_BYTES if budget is None else budget
        self.not_searched: list[tuple[str, str]] = []
        self._pool = None

    def text(self, path: Path, shown: str, *, budgeted: bool = True) -> dict:
        """{"lines", "places"} of the document at path, or {"reason"} when it cannot
        be read; a budget reason is not cached, so a later call reads it."""
        from ..docstore import kinds, reader
        from . import filesystem as fs

        reason = unreadable(path)
        if reason is not None:
            return {"reason": reason}
        found = kind(path.name)
        info = path.stat()
        key = self.cache.key(path, info, found)
        # A read an earlier grep left going puts the text in the cache before it ends.
        reading = self.cache.left_going(key)
        mine = reading is None
        if mine:
            cached = self.cache.get(key)
            if cached is not None:
                return cached
            limit = kinds.max_bytes(found)
            if info.st_size > limit:
                return {"reason": f"larger than {kinds.megabytes(limit)}"}
            if budgeted and time.monotonic() > self.deadline:
                return {"reason": "not reached in this search's time", "budget": True}
            if budgeted and info.st_size > self.bytes_left:
                return {"reason": "over this search's size limit", "budget": True}
            try:
                data = fs.read(path, limit)
            except fs.FileTooLarge:
                return {"reason": f"larger than {kinds.megabytes(limit)}"}
            self.bytes_left -= len(data)
            if self._pool is None:
                self._pool = reader.ReaderPool(1)
            reading = _Reading(self.cache, key, self._pool, found, path.name, data)
        if not self._wait(reading, self.deadline if budgeted else float("inf")):
            # The search's time is up: the read goes on for a later call, unless
            # another read goes on already; then this call's own read ends here.
            if not mine or self.cache.leave(reading):
                if mine:
                    self._pool = None  # the read closes it when it is done
                return {"reason": "not finished in this search's time", "budget": True}
            reading.end()
        if reading.error is not None:
            raise reading.error
        if reading.value is None:  # ended before it was done
            return {"reason": "not finished in this search's time", "budget": True}
        return reading.value

    def _wait(self, reading: _Reading, until: float) -> bool:
        """Wait for a read until the time ``until``; False when it is still going then."""
        from ..docstore import reader

        while not reading.finished.is_set():
            if self.cancel is not None and self.cancel.is_set():
                reading.end()
                self.close()
                raise GearFifthError("cancelled", "Cancelled while reading a document")
            remaining = until - time.monotonic()
            if remaining <= 0:
                return False
            reading.finished.wait(min(reader.POLL_SECONDS, remaining))
        return True

    def grep(self, path: Path, shown: str, matches, found: list, maximum: int) -> None:
        """Add the document's matching lines to ``found`` as grep's hits:
        (file, line number, "[place] text")."""
        value = self.text(path, shown)
        if "reason" in value:
            self.not_searched.append((shown, value["reason"]))
            return
        places, place, following = value["places"], "", 0
        markers = {index for index, _location in places}
        for index, line in enumerate(value["lines"]):
            if index % 128 == 0 and self.cancel is not None and self.cancel.is_set():
                self.close()
                raise GearFifthError("cancelled", "Search cancelled")
            while following < len(places) and places[following][0] <= index:
                place = places[following][1]
                following += 1
            if index in markers or not matches(line):
                continue
            where = f"[{place}] " if place else ""
            found.append((shown, index + 1, f"{where}{line[:1500]}"))
            if len(found) > maximum:
                return

    def summary(self) -> str:
        """One line: the documents this search did not search, and why, each reason
        once with up to three of its documents."""
        if not self.not_searched:
            return ""
        groups: dict[str, list[str]] = {}
        for file, reason in self.not_searched:
            groups.setdefault(reason, []).append(file)
        shown = []
        for reason, files in groups.items():
            more = len(files) - 3
            named = ", ".join(files[:3]) + (f" and {more} more" if more > 0 else "")
            shown.append(f"{named} ({reason})")
        listed = "; ".join(shown)
        count = len(self.not_searched)
        line = f"\n[{count} document{'s' if count != 1 else ''} not searched: {listed}."
        if any("search's" in reason for _file, reason in self.not_searched):
            line += " grep again goes on with them; read opens one directly."
        return line + "]"

    def notice(self) -> str | None:
        """The line for the person when PDFs were not searched because PDF reading
        is not installed, with the command that adds it; else None."""
        from ..docstore import pdf

        missing = pdf.missing()
        if missing is None or not any(reason == missing for _, reason in self.not_searched):
            return None
        return f"PDF files were not searched: {missing}"

    def close(self) -> None:
        if self._pool is not None:
            pool, self._pool = self._pool, None
            pool.close()

    def __del__(self):
        self.close()


def read(workspace: Path, path: Path, args: dict, limits: dict, result: dict, cache, cancel=None):
    """read of a document: its text as numbered lines, as a text file's read gives
    them, or None when path is not a document read converts."""
    shown = path.relative_to(workspace).as_posix()
    reason = unreadable(path)
    if reason is not None:
        raise GearFifthError("unreadable", f"{shown}: {reason}")
    found = kind(path.name)
    if found is None:
        return None
    from ..docstore import kinds

    opener = Opener(cache, cancel)
    try:
        value = opener.text(path, shown, budgeted=False)
    finally:
        opener.close()
    if "reason" in value:
        raise GearFifthError("unreadable", f"{shown}: {value['reason']}")
    lines = value["lines"]
    start = args["start_line"]
    count = args.get("max_lines") or min(200, limits["file_read_max_lines"])
    result["output"] = (
        f"{shown} ({kinds.DISPLAY[found]} as text, {len(lines)} lines; "
        "a line in [brackets] starts each page, sheet, slide or section)\n"
    )
    budget = max(0, limits["tool_output_max_bytes"] - 100)
    next_line = start
    for index in range(start - 1, min(len(lines), start - 1 + count)):
        line = f"{index + 1}: {lines[index]}\n"
        if len((result["output"] + line).encode()) > budget:
            if next_line == start:
                remaining = max(0, budget - len(result["output"].encode()))
                result["output"] += (
                    line.encode()[:remaining].decode("utf-8", errors="ignore")
                    + "\n[line shortened]\n"
                )
                next_line = index + 2
            result["truncated"] = True
            break
        result["output"] += line
        next_line = index + 2
    if next_line <= len(lines):
        result["output"] += f"[continue at start_line={next_line}; {len(lines)} lines total]"
        result["truncated"] = True
    elif start > len(lines):
        result["output"] += "[start_line is beyond end of file]"
    # Nothing is recorded as observed: the text is not the file's bytes, so a
    # document is never edited on the strength of this read.
    return result
