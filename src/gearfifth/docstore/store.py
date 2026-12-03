"""The private index of one folder: a SQLite file with full-text search (FTS5).

Layout: ``~/.gearfifth/docs/<sha256 of the canonical folder>/`` (0700) holds
``index.sqlite`` (0600, created before SQLite opens it), ``meta.json`` (the
folder and the schema, written once) and ``lock`` (held while the index is
updated). The journal mode is DELETE, so SQLite leaves no -wal or -shm files.

Tables:

- ``files``: one row for each document that was read: its path relative to the
  folder, size, modification time, SHA-256, the reader version, and whether it
  was indexed or left out (with the reason).
- ``passages``: file, order and location of each passage; ``display`` holds the
  passage text only when it differs from the indexed text.
- ``passages_fts``: an FTS5 table over (head, body) with the
  ``porter unicode61 remove_diacritics 2`` tokenizer and BM25 ranking that
  weighs the head (file name, title and heading path) twice the body. Its
  rowid is the passage id.
- Search by meaning (only when the user accepted an embedding model):
  ``passages.context`` (the title and heading path) and ``passages.digest`` (16
  bytes of the SHA-256 of what is embedded: context and text) name each
  passage's vector; ``embedders`` holds each model's key and vector size, and
  ``vectors`` one row per (model, digest) with its sign bits and int8 values
  (see vectors.py). Vectors are kept by digest, so a passage that did not change
  keeps its vector when its file is edited or renamed. The ``meta`` table holds
  the user's answer (``meaning``), what embedding has cost (``embedding_usage``)
  and a counter that changes with every vector written (``vectors_generation``).

A refresh walks the folder, re-reads only files whose size or modification
time changed (and whose content hash then differs), removes the rows of files
that are gone, and writes in transactions that each hold whole files: an
interrupted refresh leaves the index as it was after the last finished batch.
Vectors are written in transactions of one batch each, so an interrupted
embedding keeps every batch it finished.

An index of schema 1 (before search by meaning) is brought to schema 2 when it
is opened: the new columns and tables are added and every file is marked to be
read again by the next refresh, which fills them.
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from ..execution.storage import lock_file, open_private, private_directory, save_json
from ..protocol import GearFifthError
from ..tools.filesystem import FileTooLarge
from ..tools.filesystem import read as read_file
from . import discover, kinds, query, vectors
from .reader import Cancelled, ReaderPool, pool_size

SCHEMA = 2
# Raise this when a reader changes what it extracts: every file is read again.
READER_VERSION = 1
APPLICATION_ID = 0x47354443  # "G5DC"
MAX_RESULTS = 200
# From this many passages, a question's words found in half of them or more are
# left out of the search, for speed (see Index._informative).
COMMON_WORDS_FROM = 10_000
BATCH_FILES = 200
BATCH_BYTES = 8 * 1024 * 1024
BATCH_SECONDS = 2.0
PARTIAL = f"only the first {kinds.megabytes(kinds.MAX_TEXT_BYTES)} of its text were read"
NO_TEXT = "no text found"
FULL = f"the index reached its {kinds.MAX_INDEX_BYTES // (1 << 30)} GB limit; the rest was not read"


@dataclass(frozen=True)
class Passage:
    file: str  # path relative to the folder
    location: str  # "page 3", "Heading text", "lines 10-24", "slide 2", "sheet Costs"
    text: str
    score: float  # higher is better; 0.0 when not from a search


@dataclass(frozen=True)
class Pending:
    """A passage text that has no vector yet for a model: what to embed."""

    digest: bytes
    context: str
    text: str


@dataclass(frozen=True)
class Report:
    documents: int
    passages: int
    added: int
    changed: int
    removed: int
    left_out: list[tuple[str, str]]
    seconds: float


class IndexDamaged(GearFifthError):
    """The index file cannot be used; build() makes it again."""

    def __init__(self, path: Path, detail: str = ""):
        super().__init__(
            "index_damaged",
            f"The docs index {path} is damaged{f' ({detail})' if detail else ''}; "
            "it will be made again from the documents",
        )


_FTS5: bool | None = None


def check_fts5() -> None:
    """Raise a plain error when this Python's SQLite lacks FTS5 or its tokenizer options."""
    global _FTS5
    if _FTS5 is None:
        connection = sqlite3.connect(":memory:")
        try:
            connection.execute(
                "CREATE VIRTUAL TABLE probe USING fts5("
                "body, tokenize='porter unicode61 remove_diacritics 2')"
            )
            _FTS5 = True
        except sqlite3.Error:
            _FTS5 = False
        finally:
            connection.close()
    if not _FTS5:
        raise GearFifthError(
            "unavailable",
            "Docs mode needs SQLite with full-text search (FTS5, version 3.27 or newer). "
            f"The SQLite {sqlite3.sqlite_version} in this Python "
            f"({sys.version.split()[0]}) does not have it. Install Gear Fifth with a Python "
            "whose SQLite has it; the Pythons that uv installs do (uv python install 3.13).",
        )


def _words(path: str) -> str:
    """A file's path as words for search: folders and name, without the extension."""
    stem, dot, extension = path.rpartition(".")
    if not dot or "/" in extension:
        stem = path
    for mark in "/\\-_.":
        stem = stem.replace(mark, " ")
    return stem


TOKENIZER = "porter unicode61 remove_diacritics 2"
CREATE = f"""
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE files (
    id INTEGER PRIMARY KEY,
    path TEXT NOT NULL UNIQUE,
    kind TEXT NOT NULL,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    reader INTEGER NOT NULL,
    state TEXT NOT NULL CHECK (state IN ('indexed', 'left_out')),
    reason TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL DEFAULT ''
);
CREATE TABLE passages (
    id INTEGER PRIMARY KEY,
    file INTEGER NOT NULL REFERENCES files (id),
    seq INTEGER NOT NULL,
    location TEXT NOT NULL,
    display TEXT,
    context TEXT NOT NULL DEFAULT '',
    digest BLOB
);
CREATE INDEX passages_by_file ON passages (file, seq);
CREATE VIRTUAL TABLE passages_fts USING fts5 (
    head, body, tokenize = '{TOKENIZER}'
);
INSERT INTO passages_fts (passages_fts, rank) VALUES ('rank', 'bm25(2.0, 1.0)');
"""
# Search by meaning: schema 2. Also run on a schema 1 index when it is opened.
MEANING_TABLES = """
CREATE INDEX passages_by_digest ON passages (digest);
CREATE TABLE embedders (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    dimensions INTEGER
);
CREATE TABLE vectors (
    embedder INTEGER NOT NULL REFERENCES embedders (id),
    digest BLOB NOT NULL,
    bits BLOB NOT NULL,
    int8 BLOB NOT NULL,
    PRIMARY KEY (embedder, digest)
) WITHOUT ROWID;
"""
MIGRATE_1 = """
ALTER TABLE passages ADD COLUMN context TEXT NOT NULL DEFAULT '';
ALTER TABLE passages ADD COLUMN digest BLOB;
UPDATE files SET reader = 0;
"""
# The bits of each model's vectors, as Python integers, for the last few indexes
# searched in this process: (index file, embedder id) -> (generation, digests, numbers).
_BITS: dict[tuple[str, int], tuple[str, list[bytes], list[int]]] = {}
_BITS_KEPT = 2
_BITS_LOCK = threading.Lock()


def digest_of(context: str, text: str) -> bytes:
    """What names a passage's vector: 16 bytes of the SHA-256 of what is embedded."""
    return hashlib.sha256(f"{context}\n{text}".encode("utf-8", "surrogatepass")).digest()[:16]


def context_of(title: str, head: str) -> str:
    """A passage's place in words, given to the embedding model with its text: the
    document's title and the heading path. The file's name is left out, so a renamed
    file keeps its vectors."""
    name, head = title.strip(), head.strip()
    if not head or head == name:
        return name
    if not name or head.startswith(name + " › "):  # a path that starts with the title
        return head
    return f"{name} › {head}"


@dataclass
class _Stored:
    id: int
    size: int
    mtime_ns: int
    sha256: str
    reader: int
    state: str


@dataclass
class _Outcome:
    candidate: discover.Candidate
    action: str  # "same", "gone", "indexed", "left_out"
    sha256: str = ""
    title: str = ""
    passages: list | None = None
    reason: str = ""
    truncated: bool = False
    size: int = 0  # text bytes, for batching


class Index:
    """An open index of one folder. Safe to search from one thread while another refreshes."""

    def __init__(self, folder: Path, path: Path, connection: sqlite3.Connection):
        self.folder, self.path = folder, path
        self._connection = connection
        self._lock = threading.RLock()
        self._refreshing = False
        self.documents = 0
        self.passages = 0
        self.last_report: Report | None = None
        # Tables of this connection only, kept in memory (so no question reaches a
        # temporary file): the tokens of a question as the index tokenizes them, and
        # how many passages hold each indexed token.
        for statement in (
            "PRAGMA temp_store = MEMORY",
            f"CREATE VIRTUAL TABLE temp.question USING fts5(token, tokenize = '{TOKENIZER}')",
            "CREATE VIRTUAL TABLE temp.question_terms USING fts5vocab(temp, question, 'instance')",
            "CREATE VIRTUAL TABLE temp.passage_terms USING fts5vocab(main, passages_fts, 'row')",
        ):
            self._query(statement)
        self._count()

    # --- opening ----------------------------------------------------------------------------

    @classmethod
    def open(cls, folder: Path, path: Path, *, create: bool) -> Index | None:
        directory = path.parent
        if create:
            private_directory(directory)
        elif not private_directory(directory, create=False):
            return None
        exists = path.exists() or path.is_symlink()
        if not exists and not create:
            return None
        try:
            os.close(open_private(path, os.O_RDWR | (0 if exists else os.O_CREAT)))
        except OSError as error:
            raise GearFifthError("io", f"Cannot open the docs index {path}: {error}") from error
        try:
            connection = sqlite3.connect(
                str(path), timeout=5.0, isolation_level=None, check_same_thread=False
            )
        except sqlite3.Error as error:
            raise IndexDamaged(path, str(error)) from error
        try:
            connection.execute("PRAGMA journal_mode = DELETE").fetchone()
            connection.execute("PRAGMA foreign_keys = ON")
            page = connection.execute("PRAGMA page_size").fetchone()[0]
            connection.execute(f"PRAGMA max_page_count = {kinds.MAX_INDEX_BYTES // page}")
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            application = connection.execute("PRAGMA application_id").fetchone()[0]
            if not exists or (version == 0 and application == 0 and _empty(connection)):
                _create(connection, folder)
                save_json(directory / "meta.json", {"schema": SCHEMA, "folder": str(folder)})
            elif application == APPLICATION_ID and version == 1:
                _migrate(connection)
                save_json(directory / "meta.json", {"schema": SCHEMA, "folder": str(folder)})
            elif application != APPLICATION_ID or version != SCHEMA:
                if version > SCHEMA and application == APPLICATION_ID:
                    raise GearFifthError(
                        "unavailable",
                        f"The docs index {path} was made by a newer Gear Fifth; update Gear "
                        "Fifth, or delete the index with /docs forget",
                    )
                raise IndexDamaged(path, "unknown format")
            stored = connection.execute("SELECT value FROM meta WHERE key = 'folder'").fetchone()
            if stored is None or stored[0] != str(folder):
                raise IndexDamaged(path, "it belongs to another folder")
        except sqlite3.OperationalError as error:
            connection.close()
            if "locked" in str(error) or "busy" in str(error):
                raise GearFifthError("io", f"The docs index {path} is busy: {error}") from error
            raise IndexDamaged(path, str(error)) from error
        except sqlite3.DatabaseError as error:
            connection.close()
            raise IndexDamaged(path, str(error)) from error
        except BaseException:
            connection.close()
            raise
        try:
            return cls(folder, path, connection)
        except BaseException:
            connection.close()
            raise

    def _count(self) -> None:
        with self._lock:
            self.documents = self._query(
                "SELECT count(*) FROM files WHERE state = 'indexed'"
            ).fetchone()[0]
            self.passages = self._query("SELECT count(*) FROM passages").fetchone()[0]

    def _query(self, sql: str, parameters=()):
        if self._connection is None:
            raise GearFifthError("io", "The docs index is closed")
        try:
            return self._connection.execute(sql, parameters)
        except (sqlite3.OperationalError, sqlite3.IntegrityError):
            raise
        except sqlite3.DatabaseError as error:
            raise IndexDamaged(self.path, str(error)) from error

    # --- reading ----------------------------------------------------------------------------

    def search(self, text: str, limit: int = 8) -> list[Passage]:
        """The passages that best match text, best first; [] when nothing matches."""
        return self._search(text, limit)

    def _search(self, text: str, limit: int, *, plain: bool = False) -> list[Passage]:
        """Search; plain=True ranks by the passage text alone, without the file name,
        title and headings (a configuration the evaluation compares)."""
        limit = max(1, min(int(limit), MAX_RESULTS))
        return self._passages(self._keyword(text, limit, plain))

    def _keyword(self, text: str, limit: int, plain: bool = False) -> list[tuple[int, float]]:
        """(passage id, score) of keyword search, best first; the score is higher-is-better."""
        terms = query.terms(text)
        with self._lock:
            kept = self._informative(terms)
        found = self._match(query.join(kept), limit, plain)
        if not found and len(kept) < len(terms):
            # The common words were all that matched: search with them after all.
            found = self._match(query.join(terms), limit, plain)
        if not found and (word := query.arabic_word(text)):
            return self._arabic_fallback(*word, plain)
        return found

    def _arabic_fallback(self, word: str, bare: str, plain: bool) -> list[tuple[int, float]]:
        """Return a single unambiguous source when short vowels split its indexed tokens."""
        cap = 96
        spelling = query.arabic_spelling(bare)
        needle = spelling.fullmatch(word)
        assert needle is not None
        with self._lock:
            candidates = self._match(query.arabic_fragments(bare), cap + 1, plain)
            if not candidates or len(candidates) > cap:
                return []
            scores = dict(candidates)
            marks = ",".join("?" * len(scores))
            match = None
            for rowid, head, body in self._query(
                f"SELECT rowid, head, body FROM passages_fts WHERE rowid IN ({marks})",
                tuple(scores),
            ):
                for field in (body,) if plain else (head, body):
                    for hit in spelling.finditer(field):
                        if query.compatible_vowels(needle, hit):
                            current = (rowid, hit.group())
                            if match is not None and current != match:
                                return []
                            match = current
        return [(match[0], scores[match[0]])] if match is not None else []

    def _match(self, expression: str | None, limit: int, plain: bool) -> list[tuple[int, float]]:
        if expression is None:
            return []
        if plain:
            sql = (
                "SELECT rowid, bm25(passages_fts, 0.0, 1.0) FROM passages_fts "
                "WHERE passages_fts MATCH ? ORDER BY 2 LIMIT ?"
            )
            expression = f"body : ({expression})"
        else:
            sql = "SELECT rowid, rank FROM passages_fts WHERE passages_fts MATCH ? ORDER BY rank LIMIT ?"
        with self._lock:
            try:
                rows = self._query(sql, (expression, limit)).fetchall()
            except sqlite3.OperationalError as error:
                raise GearFifthError("io", f"Docs search failed: {error}") from error
        return [(rowid, -rank) for rowid, rank in rows]

    def _passages(self, scored: list[tuple[int, float]]) -> list[Passage]:
        """The passages of (id, score) pairs, in the same order; ids gone meanwhile are skipped."""
        if not scored:
            return []
        marks = ",".join("?" * len(scored))
        with self._lock:
            details = {
                row[0]: row[1:]
                for row in self._query(
                    "SELECT passages.id, files.path, passages.location, passages.display, "
                    "passages_fts.body FROM passages JOIN files ON files.id = passages.file "
                    "JOIN passages_fts ON passages_fts.rowid = passages.id "
                    f"WHERE passages.id IN ({marks})",
                    [passage_id for passage_id, _ in scored],
                )
            }
        result = []
        for passage_id, score in scored:
            if passage_id not in details:
                continue
            path, location, display, body = details[passage_id]
            result.append(Passage(path, location, body if display is None else display, score))
        return result

    # --- search by meaning ------------------------------------------------------------------

    def hybrid(self, text: str, key: str, vector: list[float], limit: int = 8) -> list[Passage]:
        """Keyword search merged with search by meaning by reciprocal rank fusion.

        ``vector`` is the question's unit vector from the model ``key``. Passages
        that have no vector of that model yet can still come from keyword search.
        Passage.score is the fusion score.
        """
        limit = max(1, min(int(limit), MAX_RESULTS))
        depth = max(limit, vectors.FUSED_DEPTH)
        keyword = [passage_id for passage_id, _ in self._keyword(text, depth)]
        meaning = [passage_id for passage_id, _ in self.meaning_search(key, vector, depth)]
        return self._passages(vectors.fuse(keyword, meaning)[:limit])

    def meaning_search(
        self, key: str, vector: list[float], limit: int = vectors.FUSED_DEPTH
    ) -> list[tuple[int, float]]:
        """(passage id, cosine) of the passages closest in meaning, best first."""
        found = self._bits(key)
        if found is None:
            return []
        embedder, digests, numbers = found
        question, _ = vectors.query_form(vector)
        candidates = [digests[i] for i in vectors.nearest_bits(question, numbers)]
        if not candidates:
            return []
        marks = ",".join("?" * len(candidates))
        with self._lock:
            stored = self._query(
                f"SELECT digest, int8 FROM vectors WHERE embedder = ? AND digest IN ({marks})",
                [embedder, *candidates],
            ).fetchall()
            places: dict[bytes, list[int]] = {}
            for passage_id, digest in self._query(
                f"SELECT id, digest FROM passages WHERE digest IN ({marks}) ORDER BY id", candidates
            ):
                places.setdefault(digest, []).append(passage_id)
        if stored and len(stored[0][1]) != len(vector):
            raise GearFifthError(
                "embedding_size",
                f"sent a vector of {len(vector)} numbers where the index holds {len(stored[0][1])}",
            )
        scored = sorted(
            ((vectors.rescore(vector, int8), digest) for digest, int8 in stored),
            key=lambda item: -item[0],
        )
        result = []
        for score, digest in scored:
            for passage_id in places.get(digest, []):
                result.append((passage_id, score))
        return result[:limit]

    def _bits(self, key: str) -> tuple[int, list[bytes], list[int]] | None:
        """The model's id and every vector's digest and sign bits, from the cache while
        no vector changed."""
        with self._lock:
            row = self._query("SELECT id FROM embedders WHERE key = ?", (key,)).fetchone()
            if row is None:
                return None
            embedder = row[0]
            generation = self._meta("vectors_generation") or ""
            cache_key = (str(self.path), embedder)
            with _BITS_LOCK:
                cached = _BITS.get(cache_key)
            if cached is not None and cached[0] == generation:
                return embedder, cached[1], cached[2]
            rows = self._query(
                "SELECT digest, bits FROM vectors WHERE embedder = ?", (embedder,)
            ).fetchall()
        digests = [digest for digest, _ in rows]
        numbers = [vectors.bits_number(bits) for _, bits in rows]
        with _BITS_LOCK:
            _BITS.pop(cache_key, None)
            while len(_BITS) >= _BITS_KEPT:
                _BITS.pop(next(iter(_BITS)))
            _BITS[cache_key] = (generation, digests, numbers)
        return embedder, digests, numbers

    def _meta(self, key: str):
        row = self._query("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        if row is None:
            return None
        try:
            return json.loads(row[0])
        except ValueError as error:
            raise IndexDamaged(self.path, f"its {key} record cannot be read") from error

    def _put_meta(self, key: str, value) -> None:
        """Inside a transaction: set or (with None) delete one meta record."""
        if value is None:
            self._query("DELETE FROM meta WHERE key = ?", (key,))
        else:
            self._query(
                "INSERT INTO meta (key, value) VALUES (?, ?) "
                "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
                (key, json.dumps(value, sort_keys=True)),
            )

    def _changed_vectors(self) -> None:
        """Inside a transaction: vectors changed, so cached bits are stale."""
        self._put_meta("vectors_generation", os.urandom(8).hex())

    def meaning(self) -> dict | None:
        """The user's answer about search by meaning for this folder, or None when never
        asked: {"choice": "accepted", "embedder": {...}} or {"choice": "declined"}."""
        with self._lock:
            value = self._meta("meaning")
        return value if isinstance(value, dict) else None

    def set_meaning(self, value: dict | None) -> None:
        with self._lock, _transaction(self):
            self._put_meta("meaning", value)

    def embedding_usage(self) -> dict:
        """What embedding this index's passages has cost so far: requests, inputs,
        tokens (as reported) and unmetered (requests that reported no token count)."""
        with self._lock:
            value = self._meta("embedding_usage")
        usage = {"requests": 0, "inputs": 0, "tokens": 0, "unmetered": 0}
        if isinstance(value, dict):
            usage.update({k: v for k, v in value.items() if k in usage and type(v) is int})
        return usage

    def meaning_counts(self, key: str) -> tuple[int, int]:
        """(passages with a vector of model key, passages)."""
        with self._lock:
            total = self._query("SELECT count(*) FROM passages").fetchone()[0]
            embedded = self._query(
                "SELECT count(*) FROM passages JOIN embedders ON embedders.key = ? "
                "JOIN vectors ON vectors.embedder = embedders.id AND vectors.digest = passages.digest",
                (key,),
            ).fetchone()[0]
        return embedded, total

    def signature(self) -> int:
        """A number that changes whenever another connection (another refresh) wrote to
        the index since this connection last asked: SQLite's data_version."""
        with self._lock:
            return self._query("PRAGMA data_version").fetchone()[0]

    def dimensions(self, key: str) -> int | None:
        with self._lock:
            row = self._query("SELECT dimensions FROM embedders WHERE key = ?", (key,)).fetchone()
        return None if row is None else row[0]

    def pending(
        self, key: str, limit: int, after: int = 0, skip: frozenset = frozenset()
    ) -> tuple[list[Pending], int]:
        """Up to ``limit`` passage texts after passage id ``after`` that have no vector of
        model key, one per digest, and the last passage id looked at (0 when none was).

        Walking by id keeps a whole build linear in the number of passages; ``skip``
        holds digests this build could not embed.
        """
        found: dict[bytes, Pending] = {}
        last = 0
        with self._lock:
            row = self._query("SELECT id FROM embedders WHERE key = ?", (key,)).fetchone()
            embedder = -1 if row is None else row[0]
            cursor = self._query(
                "SELECT passages.id, passages.digest, passages.context, passages.display, "
                "passages_fts.body FROM passages "
                "JOIN passages_fts ON passages_fts.rowid = passages.id "
                "WHERE passages.id > ? AND passages.digest IS NOT NULL AND NOT EXISTS ("
                "SELECT 1 FROM vectors WHERE vectors.embedder = ? "
                "AND vectors.digest = passages.digest) ORDER BY passages.id",
                (after, embedder),
            )
            for passage_id, digest, context, display, body in cursor:
                last = passage_id
                if digest in skip or digest in found:
                    continue
                found[digest] = Pending(digest, context, body if display is None else display)
                if len(found) >= limit:
                    break
        return list(found.values()), last

    def put_vectors(self, key: str, items: list[tuple[bytes, list[float]]], usage: dict) -> None:
        """Store unit vectors of model key, by digest, and add usage to the index's
        embedding usage, in one transaction. A vector size other than the model's
        earlier one raises GearFifthError("embedding_size") and stores nothing."""
        size = len(items[0][1]) if items else None
        with self._lock, _transaction(self):
            row = self._query(
                "SELECT id, dimensions FROM embedders WHERE key = ?", (key,)
            ).fetchone()
            if row is None:
                embedder = self._query(
                    "INSERT INTO embedders (key, dimensions) VALUES (?, ?)", (key, size)
                ).lastrowid
                known = size
            else:
                embedder, known = row
            if any(len(vector) != known for _, vector in items):
                sizes = sorted({len(vector) for _, vector in items})
                raise GearFifthError(
                    "embedding_size",
                    f"sent vectors of {sizes[-1]} numbers where the index holds {known}",
                )
            for digest, vector in items:
                bits, int8 = vectors.pack(vector)
                self._query(
                    "INSERT OR REPLACE INTO vectors (embedder, digest, bits, int8) "
                    "VALUES (?, ?, ?, ?)",
                    (embedder, digest, bits, int8),
                )
            total = self.embedding_usage()
            tokens = usage.get("tokens")
            requests = int(usage.get("requests", 0))
            total["requests"] += requests
            total["inputs"] += int(usage.get("inputs", 0))
            if "unmetered" in usage:  # counted request by request
                total["unmetered"] += int(usage["unmetered"])
                total["tokens"] += int(tokens or 0)
            elif tokens is None:  # one count for all of them: unknown for all
                total["unmetered"] += requests
            else:
                total["tokens"] += int(tokens)
            self._put_meta("embedding_usage", total)
            if items:
                self._changed_vectors()

    def drop_vectors(self, keep: str | None = None) -> int:
        """Delete the vectors of every model but ``keep``, and the vectors no passage
        uses any more; how many were deleted."""
        with self._lock, _transaction(self):
            deleted = self._query(
                "DELETE FROM vectors WHERE embedder IN "
                "(SELECT id FROM embedders WHERE key IS NOT ?)",
                (keep,),
            ).rowcount
            self._query("DELETE FROM embedders WHERE key IS NOT ?", (keep,))
            deleted += self._query(
                "DELETE FROM vectors WHERE digest NOT IN "
                "(SELECT digest FROM passages WHERE digest IS NOT NULL)"
            ).rowcount
            if deleted:
                self._changed_vectors()
        return deleted

    def _informative(self, terms: list[list[str]]) -> list[list[str]]:
        """terms without the single words found in half the passages or more, in a
        large index.

        FTS5's BM25 gives such a word an IDF of 1e-6, so it barely changes the
        order of results, but ranking every passage it matches is what makes a
        search slow (200 ms for a word in 200,000 passages, against under 1 ms).
        Below COMMON_WORDS_FROM passages that cost is small and the rule would
        drop the very words that matter (in a folder of two passages, a word in
        one of them is in half), so every word is kept. A question made only of
        such words keeps them, and _search tries again with them when the other
        words match nothing.
        """
        singles = [index for index, tokens in enumerate(terms) if len(tokens) == 1]
        if len(terms) < 2 or not singles or self.passages < COMMON_WORDS_FROM:
            return terms
        self._query("DELETE FROM temp.question")
        for index in singles:
            self._query(
                "INSERT INTO temp.question (rowid, token) VALUES (?, ?)", (index, terms[index][0])
            )
        tokens = dict(self._query("SELECT doc, term FROM temp.question_terms").fetchall())
        common = set()
        for index in singles:
            token = tokens.get(index)
            if token is None:
                continue
            row = self._query("SELECT doc FROM temp.passage_terms WHERE term = ?", (token,))
            found = row.fetchone()
            if found is not None and 2 * found[0] >= self.passages:
                common.add(index)
        kept = [tokens for index, tokens in enumerate(terms) if index not in common]
        return kept or terms

    def read(self, file: str, location: str | None = None) -> list[Passage]:
        """The passages of one document in order; with location, only those at it.

        A location matches itself and the locations inside it: "sheet Costs"
        matches "sheet Costs, rows 2-31", "Setup" matches "Setup › Linux".
        """
        with self._lock:
            rows = self._query(
                "SELECT passages.location, passages.display, passages_fts.body "
                "FROM passages JOIN files ON files.id = passages.file "
                "JOIN passages_fts ON passages_fts.rowid = passages.id "
                "WHERE files.path = ? ORDER BY passages.seq",
                (file,),
            ).fetchall()
        result = []
        for place, display, body in rows:
            if location is not None and not _within(place, location):
                continue
            result.append(Passage(file, place, body if display is None else display, 0.0))
        return result

    def left_out(self) -> list[tuple[str, str]]:
        """The documents that were read but not indexed, with their reasons."""
        with self._lock:
            rows = self._query(
                "SELECT path, reason FROM files WHERE state = 'left_out' OR reason != '' "
                "ORDER BY path"
            ).fetchall()
        return [(path, reason) for path, reason in rows]

    # --- refreshing -------------------------------------------------------------------------

    def refresh(self, progress=None, cancel=None) -> Report:
        """Read what changed since the last refresh; see the module notes."""
        started = time.monotonic()
        with self._lock:
            if self._refreshing:
                raise GearFifthError("busy", "This index is already being updated")
            self._refreshing = True
        try:
            with _update_lock(self.path.parent):
                report = self._refresh(progress, cancel, started)
        finally:
            with self._lock:
                self._refreshing = False
        self.last_report = report
        return report

    def _refresh(self, progress, cancel, started: float) -> Report:
        counts = {"added": 0, "changed": 0, "removed": 0}
        try:
            found = discover.find(self.folder, cancel)
        except GearFifthError as error:
            if error.code != "cancelled":
                raise
            return self._report(counts, [], started)
        with self._lock:
            stored = {
                row[0]: _Stored(*row[1:])
                for row in self._query(
                    "SELECT path, id, size, mtime_ns, sha256, reader, state FROM files"
                )
            }
        present = {candidate.path for candidate in found.documents}
        gone = [path for path in stored if path not in present]
        if gone:
            with self._lock, _transaction(self):
                for path in gone:
                    if stored[path].state == "indexed":
                        counts["removed"] += 1
                    self._delete_file(stored[path].id)
        work = [
            (candidate, stored.get(candidate.path))
            for candidate in found.documents
            if (row := stored.get(candidate.path)) is None
            or row.size != candidate.size
            or row.mtime_ns != candidate.mtime_ns
            or row.reader != READER_VERSION
        ]
        notes = list(found.left_out)
        if work:
            full = self._read_all(work, stored, counts, progress, cancel)
            if full:
                notes.append((".", FULL))
        return self._report(counts, notes, started)

    def _report(self, counts: dict, notes: list, started: float) -> Report:
        self._count()
        left_out = sorted({*notes, *self.left_out()})
        return Report(
            documents=self.documents,
            passages=self.passages,
            added=counts["added"],
            changed=counts["changed"],
            removed=counts["removed"],
            left_out=left_out,
            seconds=round(time.monotonic() - started, 3),
        )

    def _read_all(self, work, stored, counts, progress, cancel) -> bool:
        """Read the files of work and write what they hold; True when the index is full."""
        workers = pool_size()
        pool = ReaderPool(workers)
        stop = threading.Event()  # set when this refresh ends early, for whatever reason
        halt = _Either(cancel, stop)
        total, done = len(work), 0
        batch: list[_Outcome] = []
        batch_size = 0
        last_write = time.monotonic()
        full = False
        if progress is not None:
            progress(0, total, "")

        def task(item) -> _Outcome:
            if halt.is_set():
                raise Cancelled()
            candidate, row = item
            return _read_one(self.folder, candidate, row, pool, halt)

        def write() -> bool:
            """Write the batch; when the index is full, as many whole files as fit."""
            nonlocal batch, batch_size, last_write
            written = self._write(batch, stored, counts) or all(
                self._write([outcome], stored, counts) for outcome in batch
            )
            batch, batch_size, last_write = [], 0, time.monotonic()
            return written

        executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="gearfifth-docs")
        pending: deque = deque()
        items = iter(work)
        try:
            while True:
                while len(pending) < 2 * workers and not halt.is_set():
                    item = next(items, None)
                    if item is None:
                        break
                    pending.append(executor.submit(task, item))
                if not pending:
                    break
                try:
                    outcome = pending.popleft().result()
                except Cancelled:
                    continue
                done += 1
                batch.append(outcome)
                batch_size += outcome.size
                if (
                    len(batch) >= BATCH_FILES
                    or batch_size >= BATCH_BYTES
                    or time.monotonic() - last_write >= BATCH_SECONDS
                ) and not write():
                    full = True
                    break
                if progress is not None:
                    progress(done, total, outcome.candidate.path)
            # Files finished before a cancel are kept.
            if batch and not full and not write():
                full = True
        finally:
            # A read in progress sees `stop` within POLL_SECONDS and ends.
            stop.set()
            for future in pending:
                future.cancel()
            executor.shutdown(wait=True)
            pool.close()
        return full

    def _write(self, batch: list[_Outcome], stored: dict, counts: dict) -> bool:
        """Write a batch in one transaction; False when the index reached its size limit."""
        # What the batch changes in `stored` is kept aside until it is committed.
        written: dict[str, _Stored | None] = {}
        try:
            with self._lock, _transaction(self):
                changes = [self._apply(outcome, stored, written) for outcome in batch]
        except sqlite3.OperationalError as error:
            if "full" not in str(error):
                raise GearFifthError("io", f"Cannot update the docs index: {error}") from error
            return False
        for path, row in written.items():
            if row is None:
                stored.pop(path, None)
            else:
                stored[path] = row
        for change in changes:
            if change:
                counts[change] += 1
        return True

    def _apply(self, outcome: _Outcome, stored: dict, written: dict) -> str:
        """Write one file's outcome; returns "added", "changed", "removed" or ""."""
        candidate = outcome.candidate
        row = written[candidate.path] if candidate.path in written else stored.get(candidate.path)
        was_indexed = row is not None and row.state == "indexed"
        if outcome.action == "gone":
            if row is not None:
                self._delete_file(row.id)
                written[candidate.path] = None
            return "removed" if was_indexed else ""
        if outcome.action == "same":
            self._query(
                "UPDATE files SET size = ?, mtime_ns = ? WHERE id = ?",
                (candidate.size, candidate.mtime_ns, row.id),
            )
            written[candidate.path] = _Stored(
                row.id, candidate.size, candidate.mtime_ns, row.sha256, row.reader, row.state
            )
            return ""
        passages = outcome.passages or []
        state = "indexed" if outcome.action == "indexed" and passages else "left_out"
        reason = outcome.reason if state == "left_out" else (PARTIAL if outcome.truncated else "")
        if state == "left_out" and not reason:
            reason = NO_TEXT
        values = (
            candidate.kind,
            candidate.size,
            candidate.mtime_ns,
            outcome.sha256,
            READER_VERSION,
            state,
            reason,
            outcome.title,
        )
        if row is None:
            file_id = self._query(
                "INSERT INTO files (kind, size, mtime_ns, sha256, reader, state, reason, title, path) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (*values, candidate.path),
            ).lastrowid
        else:
            file_id = row.id
            self._delete_passages(file_id)
            self._query(
                "UPDATE files SET kind = ?, size = ?, mtime_ns = ?, sha256 = ?, reader = ?, "
                "state = ?, reason = ?, title = ? WHERE id = ?",
                (*values, file_id),
            )
        if state == "indexed":
            words = _words(candidate.path)
            for seq, (location, head, text) in enumerate(passages):
                body = query.search_text(text)
                context = context_of(outcome.title, head)
                passage_id = self._query(
                    "INSERT INTO passages (file, seq, location, display, context, digest) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        file_id,
                        seq,
                        location,
                        None if body == text else text,
                        context,
                        digest_of(context, text),
                    ),
                ).lastrowid
                self._query(
                    "INSERT INTO passages_fts (rowid, head, body) VALUES (?, ?, ?)",
                    (passage_id, query.search_text(f"{words} {outcome.title} {head}"), body),
                )
        written[candidate.path] = _Stored(
            file_id, candidate.size, candidate.mtime_ns, outcome.sha256, READER_VERSION, state
        )
        if state == "indexed":
            if was_indexed and row.sha256 == outcome.sha256:
                return ""  # read again by a newer reader (or schema), not changed
            return "changed" if was_indexed else "added"
        return "removed" if was_indexed else ""

    def _delete_passages(self, file_id: int) -> None:
        self._query(
            "DELETE FROM passages_fts WHERE rowid IN (SELECT id FROM passages WHERE file = ?)",
            (file_id,),
        )
        self._query("DELETE FROM passages WHERE file = ?", (file_id,))

    def _delete_file(self, file_id: int) -> None:
        self._delete_passages(file_id)
        self._query("DELETE FROM files WHERE id = ?", (file_id,))

    # --- closing ----------------------------------------------------------------------------

    def close(self) -> None:
        with self._lock:
            connection, self._connection = self._connection, None
        if connection is not None:
            connection.close()

    def forget_cache(self) -> None:
        with _BITS_LOCK:
            for key in [key for key in _BITS if key[0] == str(self.path)]:
                del _BITS[key]

    def forget(self) -> None:
        """Close the index and delete its folder; the documents are untouched."""
        self.close()
        self.forget_cache()
        remove(self.path.parent)
        self.documents = self.passages = 0


def _empty(connection: sqlite3.Connection) -> bool:
    return connection.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0


def _create(connection: sqlite3.Connection, folder: Path) -> None:
    connection.execute("BEGIN IMMEDIATE")
    try:
        for statement in (CREATE + MEANING_TABLES).split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute(
            "INSERT INTO meta (key, value) VALUES ('folder', ?), ('schema', ?)",
            (str(folder), str(SCHEMA)),
        )
        connection.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        connection.execute(f"PRAGMA user_version = {SCHEMA}")
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise


def _migrate(connection: sqlite3.Connection) -> None:
    """Schema 1 to 2: the columns and tables of search by meaning. Every file is
    marked to be read again, which fills the new columns."""
    connection.execute("BEGIN IMMEDIATE")
    try:
        for statement in (MIGRATE_1 + MEANING_TABLES).split(";"):
            if statement.strip():
                connection.execute(statement)
        connection.execute("UPDATE meta SET value = ? WHERE key = 'schema'", (str(SCHEMA),))
        connection.execute(f"PRAGMA user_version = {SCHEMA}")
        connection.execute("COMMIT")
    except BaseException:
        connection.execute("ROLLBACK")
        raise


class _Either:
    """Set when either event is set; the first may be None."""

    def __init__(self, first, second: threading.Event):
        self.first, self.second = first, second

    def is_set(self) -> bool:
        return self.second.is_set() or (self.first is not None and self.first.is_set())


class _transaction:
    """BEGIN IMMEDIATE ... COMMIT, rolled back when the body fails."""

    def __init__(self, index: Index):
        self.index = index

    def __enter__(self):
        self.index._query("BEGIN IMMEDIATE")

    def __exit__(self, kind, value, traceback):
        connection = self.index._connection
        if kind is None:
            try:
                connection.execute("COMMIT")
                return False
            except sqlite3.Error:
                # A COMMIT that fails as the file is full may already have rolled back;
                # the commit's own error is the one to report.
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
        try:
            connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        return False


class _update_lock:
    """Only one process updates a folder's index at a time."""

    def __init__(self, directory: Path):
        self.context = lock_file(directory / "lock")

    def __enter__(self):
        try:
            self.context.__enter__()
        except GearFifthError as error:
            if error.code == "policy_denied":
                raise GearFifthError(
                    "busy",
                    "Another Gear Fifth is updating the index of this folder; "
                    "try again when it finishes",
                ) from error
            raise

    def __exit__(self, *details):
        return self.context.__exit__(*details)


def _within(place: str, location: str) -> bool:
    return place == location or any(place.startswith(location + mark) for mark in (",", " ›", " ·"))


def _read_one(folder: Path, candidate, row: _Stored | None, pool: ReaderPool, cancel) -> _Outcome:
    """Read one file's bytes without following links, then have a reader parse them."""
    path = folder / candidate.path
    try:
        data = read_file(path, kinds.max_bytes(candidate.kind))
    except FileTooLarge:
        limit = kinds.megabytes(kinds.max_bytes(candidate.kind))
        return _Outcome(candidate, "left_out", reason=f"larger than {limit}")
    except FileNotFoundError:
        return _Outcome(candidate, "gone")
    except GearFifthError:
        return _Outcome(candidate, "left_out", reason="not a regular file")
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR):  # a link on the way
            return _Outcome(candidate, "left_out", reason=discover.LINK)
        return _Outcome(
            candidate, "left_out", reason=f"cannot be opened ({error.strerror or error})"
        )
    digest = hashlib.sha256(data).hexdigest()
    if row is not None and row.sha256 == digest and row.reader == READER_VERSION:
        return _Outcome(candidate, "same", sha256=digest)
    reply = pool.read(candidate.kind, candidate.path, data, cancel)
    if not reply.get("ok"):
        return _Outcome(candidate, "left_out", sha256=digest, reason=str(reply.get("reason")))
    passages = [
        (str(location), str(head), str(text))
        for location, head, text in reply.get("passages", [])
        if str(text).strip()
    ]
    return _Outcome(
        candidate,
        "indexed",
        sha256=digest,
        title=str(reply.get("title") or ""),
        passages=passages,
        truncated=bool(reply.get("truncated")),
        size=sum(len(text) for _, _, text in passages),
    )


def remove(directory: Path) -> None:
    """Delete a folder's index directory, after checking it is one."""
    if not directory.exists() and not directory.is_symlink():
        return
    info = directory.lstat()
    if (
        not stat.S_ISDIR(info.st_mode)
        or directory.parent.name != "docs"
        or directory.parent.parent.name != ".gearfifth"
        or len(directory.name) != 64
    ):
        raise GearFifthError("io", f"{directory} is not a docs index folder; nothing was deleted")
    shutil.rmtree(directory)
