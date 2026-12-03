"""Explicit user-owned project memory with revisions and bounded lexical recall."""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from pathlib import Path

from .execution.storage import load_json, lock_file, private_directory, save_json
from .protocol import GearFifthError

MAX_NOTE = 8192
MAX_FILE = 4 * 1024 * 1024
MAX_ENTRIES = 2000


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _terms(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]+", text.lower()))


_REMEDY = (
    "Move the file aside to start with no notes, or restore it from a backup; Gear Fifth "
    "does not change it"
)


def _unreadable(path: Path, error: Exception) -> GearFifthError:
    if isinstance(error, RecursionError):
        reason = "its values nest too deeply"
    elif isinstance(error, OSError):
        reason = (error.strerror or str(error)).lower()
    else:
        reason = {
            "Storage file exceeds its limit": "it is larger than 4 MiB",
            "Storage file is damaged": "it is not valid JSON",
            "Storage metadata must be an object": "it is not valid JSON",
        }.get(error.message, error.message[:1].lower() + error.message[1:])
    return GearFifthError("io", f"Project notes in {path} cannot be read: {reason}. {_REMEDY}")


class MemoryStore:
    def __init__(self, home: Path | str, workspace: Path | str, *, namespace: str | None = None):
        workspace_key = str(Path(workspace).resolve(strict=True))
        self.scope = _digest(workspace_key)
        self.root = Path(home).resolve(strict=True) / ".gearfifth" / "memory" / self.scope
        if namespace is not None:
            if (
                not isinstance(namespace, str)
                or not namespace
                or "\0" in namespace
                or len(namespace.encode()) > 128
            ):
                raise GearFifthError(
                    "invalid_arguments", "Memory namespace must be 1–128 UTF-8 bytes without NUL"
                )
            self.root = self.root / "agents" / _digest(namespace)
            # Integrity metadata binds notes to both the project and namespace.
            self.scope = _digest(workspace_key + "\0" + namespace)
        # What this store has shown, so that a change typed after looking a note up never
        # replaces a newer correction saved elsewhere: per note, the revisions returned
        # by get and page in order, and the revisions this store wrote itself.
        self._opened_ms = time.time_ns() // 1_000_000
        self._shown: dict[int, list[int]] = {}
        self._written: set[tuple[int, int]] = set()

    def exists(self) -> bool:
        return (self.root / "memory.json").exists()

    def _load(self) -> dict:
        if not private_directory(self.root, create=False):
            return {
                "schema": 1,
                "workspace": self.scope,
                "generation": 0,
                "next_id": 1,
                "entries": [],
            }
        if not self.exists() and not (self.root / "memory.json").is_symlink():
            return {
                "schema": 1,
                "workspace": self.scope,
                "generation": 0,
                "next_id": 1,
                "entries": [],
            }
        path = self.root / "memory.json"
        try:
            data = load_json(path, MAX_FILE)
        except (GearFifthError, OSError, RecursionError) as error:
            raise _unreadable(path, error) from None
        valid = False
        try:
            entries = data["entries"]
            valid = (
                set(data) == {"schema", "workspace", "generation", "next_id", "entries"}
                and type(data["schema"]) is int
                and data["schema"] == 1
                and data["workspace"] == self.scope
                and type(data["generation"]) is int
                and 0 <= data["generation"] < 2**64
                and type(data["next_id"]) is int
                and 1 <= data["next_id"] < 2**64
                and isinstance(entries, list)
                and len(entries) <= MAX_ENTRIES
                and len({entry["id"] for entry in entries}) == len(entries)
                and all(
                    set(entry) == {"id", "revision", "text", "source", "updated_ms", "sha256"}
                    and type(entry["id"]) is int
                    and 1 <= entry["id"] < data["next_id"]
                    and type(entry["revision"]) is int
                    and 1 <= entry["revision"] < 2**64
                    and type(entry["updated_ms"]) is int
                    and 0 <= entry["updated_ms"] < 2**64
                    and isinstance(entry["text"], str)
                    and len(entry["text"].encode()) <= MAX_NOTE
                    and isinstance(entry["source"], str)
                    and len(entry["source"].encode()) <= 512
                    and entry["sha256"] == _digest(entry["text"])
                    for entry in entries
                )
            )
        except (KeyError, TypeError, UnicodeError):
            pass
        if not valid:
            raise GearFifthError(
                "invalid_arguments",
                f"Project notes in {path}: integrity check failed (a note was edited by "
                "hand, or the file belongs to another folder). " + _REMEDY,
            )
        return data

    def _show(self, entry: dict) -> dict:
        history = self._shown.setdefault(entry["id"], [])
        history.append(entry["revision"])
        del history[:-2]
        return entry

    def _check_shown(self, entry: dict) -> None:
        """Refuse a change based on a lookup that found a revision the user was not shown.

        The terminal looks a note up just before changing it, so the lookup's own
        revision proves nothing: what counts is the one shown before it, or, when the
        note was not shown before, whether another session changed it while this
        store was open. A caller that passes a revision it showed itself, without a
        lookup through this store, is checked by that revision alone.
        """
        history = self._shown.get(entry["id"], [])
        if not history or (entry["id"], entry["revision"]) in self._written:
            return
        identifier, revision = entry["id"], entry["revision"]
        if len(history) >= 2 and history[-2] != revision:
            reason = (
                f"changed since it was last shown here (revision {history[-2]}, now {revision})"
            )
        elif len(history) == 1 and entry["updated_ms"] > self._opened_ms:
            reason = (
                f"was changed by another session while this one was open (now revision {revision})"
            )
        else:
            return
        # The refusal shows the newer text, and the lookup that found it counts as shown:
        # repeating the command after reading this is a choice made knowing that text.
        raise GearFifthError(
            "invalid_arguments",
            f"Note {identifier} {reason}; nothing was changed. It now reads: "
            f"{json.dumps(entry['text'], ensure_ascii=False)}. Repeat the command to change it "
            "anyway",
        )

    def entries(self) -> list[dict]:
        return self._load()["entries"]

    def get(self, identifier: int) -> dict:
        for entry in self.entries():
            if entry["id"] == identifier:
                return self._show(entry)
        raise GearFifthError(
            "invalid_arguments", "Memory entry does not exist; refresh the catalogue"
        )

    def _change(self, update):
        private_directory(self.root)
        with lock_file(self.root / "lock", timeout=0.5):
            data = self._load()
            result = update(data)
            if data["generation"] == 2**64 - 1 or data["next_id"] >= 2**64:
                raise GearFifthError("invalid_arguments", "Memory revision limit reached")
            data["generation"] += 1
            if len(json.dumps(data, ensure_ascii=False).encode()) > MAX_FILE:
                raise GearFifthError(
                    "invalid_arguments", "Memory store is full; remove unused entries"
                )
            save_json(self.root / "memory.json", data)
            return result

    @staticmethod
    def _entry(identifier, revision, text, source):
        if not 1 <= identifier < 2**64 or not 1 <= revision < 2**64:
            raise GearFifthError("invalid_arguments", "Memory revision limit reached")
        if (
            not text.strip()
            or "\0" in text
            or len(text.encode()) > MAX_NOTE
            or len(source.encode()) > 512
        ):
            raise GearFifthError(
                "invalid_arguments",
                "Memory needs nonempty text of at most 8192 bytes and a source of at most 512 bytes",
            )
        return {
            "id": identifier,
            "revision": revision,
            "text": text,
            "source": source,
            "updated_ms": time.time_ns() // 1_000_000,
            "sha256": _digest(text),
        }

    def remember(self, text: str, source: str = "user") -> dict:
        self._entry(1, 1, text, source)

        def update(data):
            for entry in data["entries"]:
                if entry["text"] == text:
                    return entry
            if len(data["entries"]) >= MAX_ENTRIES:
                raise GearFifthError(
                    "invalid_arguments", "Memory has 2000 entries; remove unused entries"
                )
            entry = self._entry(data["next_id"], 1, text, source)
            data["next_id"] += 1
            data["entries"].append(entry)
            return entry

        entry = self._change(update)
        self._written.add((entry["id"], entry["revision"]))
        return entry

    def replace(
        self, identifier: int, expected_revision: int, text: str, source: str = "user"
    ) -> dict:
        def update(data):
            for index, entry in enumerate(data["entries"]):
                if entry["id"] == identifier and entry["revision"] == expected_revision:
                    self._check_shown(entry)
                    entry = self._entry(identifier, expected_revision + 1, text, source)
                    data["entries"][index] = entry
                    return entry
            raise GearFifthError(
                "invalid_arguments", "Memory changed or entry does not exist; inspect it again"
            )

        entry = self._change(update)
        self._written.add((entry["id"], entry["revision"]))
        self._show(entry)
        return entry

    def forget(self, identifier: int, expected_revision: int) -> None:
        def update(data):
            for index, entry in enumerate(data["entries"]):
                if entry["id"] == identifier and entry["revision"] == expected_revision:
                    self._check_shown(entry)
                    del data["entries"][index]
                    self._shown.pop(identifier, None)
                    return
            raise GearFifthError(
                "invalid_arguments", "Memory changed or entry does not exist; inspect it again"
            )

        self._change(update)

    def search(self, query: str) -> list[dict]:
        entries = self.entries()
        terms = _terms(query)
        if not terms:
            return entries
        docs = [_terms(entry["text"]) for entry in entries]
        frequencies = {term: sum(term in doc for doc in docs) for term in terms}
        scored = [
            (
                sum(
                    math.log(1 + (len(docs) + 1) / (frequencies[term] + 1)) for term in terms & doc
                ),
                entry,
            )
            for entry, doc in zip(entries, docs)
        ]
        return [
            entry
            for score, entry in sorted(scored, key=lambda item: (-item[0], item[1]["id"]))
            if score > 0
        ]

    def page(self, query: str = "", max_bytes: int = 4096) -> str:
        output = ""
        for entry in self.search(query):
            line = f"[{entry['id']} rev {entry['revision']}] {entry['text']}\n"
            if len((output + line).encode()) > max_bytes:
                break
            output += line
            self._show(entry)
        return output


Store = MemoryStore
