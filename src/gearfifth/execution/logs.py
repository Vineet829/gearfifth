"""Original command bytes stay outside model context and can be recalled without execution."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from ..protocol import GearFifthError
from .storage import load_json, lock_file, open_private, private_directory, save_json

STREAM_LIMIT = 8 * 1024 * 1024
RETAINED_LOGS = 32
# How long opening a log waits for the lock that all of a workspace's logs share:
# every command opens and closes its log under it, in this Gear Fifth, in another
# one and in the supervisors of background jobs. A holder keeps it for a few
# milliseconds: with four Gear Fifth processes and their jobs in one workspace on a
# busy machine, holds took 12 ms and waits for a queue of holders 42 ms at most,
# about a tenth of this wait. Opening a log runs on the event loop, so this bounds
# how long a command waits: after it, the command runs without a log, or the job fails
# to start, and nothing hangs. The lock belongs to the holder's open file, which
# the system closes when the holder ends in any way, so a killed holder blocks no one.
LOCK_WAIT = 0.5


def unavailable() -> GearFifthError:
    return GearFifthError(
        "invalid_arguments", "Command log is unavailable or expired; no command was rerun"
    )


def page_end(
    raw: bytes, begin: int, end: int, *, growing: bool = False, whole: bool = False
) -> int:
    """``end``, moved before a character or a value kept out of the records that it would
    split, so that the next page begins with it. What may still become such a value, at
    the end of a stream that grows, is in no page yet. One that begins the page and is
    longer than it stays in it whole when ``whole`` says that the page will hide it."""
    from ..providers.common import hidden_values

    for place in range(end, max(begin, end - 4), -1):
        if place >= len(raw) or raw[place] & 0xC0 != 0x80:
            end = place
            break
    values = [value.encode(errors="surrogatepass") for value in hidden_values()]
    if growing:
        for value in values:
            at = raw.find(value[:1], max(begin, len(raw) - len(value) + 1))
            while at >= 0 and not value.startswith(raw[at:]):
                at = raw.find(value[:1], at + 1)
            if 0 <= at < end:
                end = at
    moved = True
    while moved:
        moved = False
        for value in values:
            # Only a value that begins before the end and ends after it fits in here.
            at = raw.find(value, max(begin, end - len(value) + 1), end + len(value) - 1)
            if at == begin:
                return begin + len(value) if whole else end
            if at > begin:
                end, moved = at, True
    return end


def match_page(
    raw: bytes, needle: bytes, start: int, limit: int, budget: int, metadata: dict
) -> dict:
    found = raw.find(needle, start)
    page = {
        **metadata,
        "mode": "matches",
        "query_found": found >= 0,
        "matches": [],
        "next_match_offset": None,
    }

    def fits() -> bool:
        return len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()) <= budget

    if not fits():
        raise GearFifthError("invalid_arguments", "Output budget is too small for metadata")
    while found >= 0 and len(page["matches"]) < limit:
        # Starting one byte after the hit also finds overlapping occurrences.
        following = raw.find(needle, found + 1)
        page["next_match_offset"] = following if following >= 0 else None
        tail = found + len(needle)
        for before, after in ((64, 96), (32, 48), (16, 24), (0, 0)):
            begin = max(0, found - before)
            begin = max(begin, raw.rfind(b"\n", begin, found) + 1)
            end = min(len(raw), tail + after)
            newline = raw.find(b"\n", tail, end)
            if newline >= 0:
                end = newline
            data = raw[begin:end]
            text = data.decode("utf-8", errors="replace")
            page["matches"].append(
                {
                    "match_offset": found,
                    "offset": begin,
                    "end_offset": end,
                    "text": text,
                    "utf8_lossy": text.encode() != data,
                }
            )
            if fits():
                break
            page["matches"].pop()
        else:
            if not page["matches"]:
                raise GearFifthError(
                    "invalid_arguments", "Output budget is too small for one match"
                )
            # The preceding accepted entry already fit with this exact continuation.
            page["next_match_offset"] = found
            break
        found = following
    return page


class LogStore:
    def __init__(self, home: Path, workspace: Path):
        self.workspace = Path(workspace).resolve(strict=True)
        self.scope = hashlib.sha256(str(self.workspace).encode()).hexdigest()
        self.root = Path(home).resolve(strict=True) / ".gearfifth" / "output" / self.scope

    def available(self) -> bool:
        return self.root.is_dir()

    def begin(self, call_id: str):
        private_directory(self.root)
        with lock_file(self.root / "lock", timeout=LOCK_WAIT):
            self._prune(RETAINED_LOGS - 1)
            if sum(1 for _ in self.root.glob("cmd-*")) >= RETAINED_LOGS:
                raise GearFifthError("io", "All command log slots are active")
            identifier = "cmd-" + uuid.uuid4().hex[:12]
            return Recording(self, identifier, call_id)

    def path(self, identifier: str) -> Path:
        if not re.fullmatch(r"cmd-[a-zA-Z0-9_-]{12}", identifier):
            raise GearFifthError("invalid_arguments", "Invalid command log id")
        path = self.root / identifier
        try:
            private_directory(path, create=False)
        except FileNotFoundError as error:  # removed while it was checked
            raise unavailable() from error
        return path

    def list(self) -> list[dict]:
        """The logs a user can read: finished captures with saved metadata.

        A capture that is still being recorded is left out until its lease is
        released, and so is one that never saved its output (its Gear Fifth was
        stopped abruptly), one being removed, and a damaged or half-made folder:
        none of them may break the listing of the others.
        """
        if not self.root.exists():
            return []
        entries = []
        for path in sorted(self.root.glob("cmd-*"), reverse=True):
            try:
                with self._lease(path) as held:
                    if not held:
                        continue  # being recorded, or being removed
                    info = self.get(path.name)
            except (GearFifthError, OSError):
                continue
            if info.get("published", True):
                entries.append(info)
        return entries

    @contextmanager
    def _lease(self, path: Path):
        """Hold the log's lease shared, so that pruning and forgetting leave it alone.

        Yields False without holding it when its recorder (or a removal) holds it.
        A log without a lease file is unavailable.
        """
        try:
            fd = open_private(path / "lease")
        except FileNotFoundError as error:
            raise unavailable() from error
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                yield False
            else:
                yield True
        finally:
            os.close(fd)

    def get(self, identifier: str) -> dict:
        try:
            info = load_json(self.path(identifier) / "meta.json", 8192)
        except FileNotFoundError as error:
            raise unavailable() from error
        try:
            valid = (
                info.get("schema") == 1
                and info.get("id") == identifier
                and info.get("workspace") == self.scope
                and info.get("termination") in {"unknown", "exited", "timed_out", "cancelled"}
                and type(info.get("published", True)) is bool
                and all(
                    type(info[stream]["bytes"]) is int
                    and 0 <= info[stream]["bytes"] <= STREAM_LIMIT
                    and type(info[stream]["observed_bytes"]) is int
                    and info[stream]["observed_bytes"] >= info[stream]["bytes"]
                    and type(info[stream]["eof"]) is bool
                    and re.fullmatch(r"[0-9a-f]{64}", info[stream]["sha256"])
                    and (info[stream]["issue"] is None or isinstance(info[stream]["issue"], str))
                    for stream in ("stdout", "stderr")
                )
            )
        except (KeyError, TypeError):
            valid = False
        if not valid:
            raise GearFifthError("io", "Command log scope or integrity mismatch")
        return info

    def forget(self, identifier: str) -> None:
        path = self.path(identifier)
        self.get(identifier)
        with lock_file(path / "lease"):
            shutil.rmtree(path)

    def read(
        self,
        identifier: str,
        stream: str = "stdout",
        offset: int = 0,
        query: str | None = None,
        max_bytes: int = 4096,
        *,
        max_matches: int | None = None,
        redact: bool = False,
    ) -> dict:
        """One page of a saved stream. With ``redact`` its text holds no value that is
        kept out of the records, and neither do the pages of a stream joined."""
        if stream not in {"stdout", "stderr"} or type(offset) is not int or offset < 0:
            raise GearFifthError("invalid_arguments", "Invalid output stream or byte offset")
        if query is not None and (
            not isinstance(query, str) or not query or len(query.encode()) > 256
        ):
            raise GearFifthError("invalid_arguments", "Output query must contain 1–256 bytes")
        if max_matches is not None and (
            type(max_matches) is not int or not 1 <= max_matches <= 4 or query is None
        ):
            raise GearFifthError(
                "invalid_arguments",
                "max_matches requires a literal query and an integer from 1 to 4",
            )
        from ..providers.common import redact_records

        path = self.path(identifier)
        # The shared lease keeps pruning from removing the log during the read. A
        # capture still being recorded holds its lease itself and cannot be pruned.
        try:
            with self._lease(path):
                info = self.get(identifier)
                details = info[stream]
                with os.fdopen(open_private(path / stream), "rb") as source:
                    raw = source.read(STREAM_LIMIT + 1)
        except FileNotFoundError as error:
            raise unavailable() from error
        if info["termination"] == "unknown" and len(raw) >= details["bytes"]:
            raw = raw[: details["bytes"]]
        if len(raw) != details["bytes"] or hashlib.sha256(raw).hexdigest() != details["sha256"]:
            raise GearFifthError("io", "Command log integrity check failed")
        metadata = {
            "id": identifier,
            "stream": stream,
            "sha256": details["sha256"],
            "stored_bytes": len(raw),
            "observed_bytes": details["observed_bytes"],
            "capture_complete": details["eof"]
            and len(raw) == details["observed_bytes"]
            and details["issue"] is None,
            "termination": info["termination"],
        }
        needle = query.encode() if query is not None else None
        if max_matches is not None and needle is not None:
            return match_page(raw, needle, offset, max_matches, max_bytes, metadata)
        found = raw.find(needle, offset) if needle is not None else None
        begin = (
            max(offset, found - 256) if found is not None and found >= 0 else min(offset, len(raw))
        )
        page = {
            **metadata,
            "offset": begin,
            "next_offset": None,
            "match_offset": found if found is not None and found >= 0 else None,
            "query_found": found >= 0 if found is not None else None,
            "utf8_lossy": False,
            "text": "",
        }
        growing = redact and info["termination"] == "unknown" and not details["eof"]
        count = min(len(raw) - begin, max_bytes)
        while count >= 0:
            end = page_end(raw, begin, begin + count, growing=growing, whole=redact)
            data = raw[begin:end]
            text = data.decode("utf-8", errors="replace")
            page["text"] = redact_records(text) if redact else text
            page["utf8_lossy"] = text.encode() != data
            # What a growing stream holds back comes with this page read again.
            more = begin + count < len(raw) and end > begin
            page["next_offset"] = end if more and end < len(raw) else None
            if (
                len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode())
                <= max_bytes
            ):
                return page
            count = min(count, end - begin)
            count -= max(1, count // 8)
        raise GearFifthError("invalid_arguments", "Output budget is too small for metadata")

    def prune(self) -> None:
        """Remove the oldest finished logs beyond the limit, as housekeeping.

        A closing log prunes without waiting: while another command holds the lock
        it skips, since the next log to open or close prunes too.
        """
        try:
            with lock_file(self.root / "lock"):
                self._prune(RETAINED_LOGS)
        except GearFifthError as error:
            if error.code != "policy_denied":  # anything but a busy lock
                raise

    def _prune(self, keep: int) -> None:
        # Reserve bounded storage before execution; active captures cannot be evicted.
        entries = sorted(self.root.glob("cmd-*"), key=lambda path: path.stat().st_mtime)
        remaining = len(entries)
        for path in entries:
            if remaining <= keep:
                break
            try:
                private_directory(path, create=False)
                with lock_file(path / "lease"):
                    shutil.rmtree(path)
                    remaining -= 1
            except (OSError, GearFifthError):
                continue


class Recording:
    def __init__(self, store: LogStore, identifier: str, call_id: str):
        self.store, self.id = store, identifier
        self.root = store.root / identifier
        self.streams, self.lease = {}, None
        private_directory(self.root)
        try:
            self.lease = lock_file(self.root / "lease")
            self.lease.__enter__()
            for name in ("stdout", "stderr"):
                self.streams[name] = os.fdopen(
                    open_private(self.root / name, os.O_CREAT | os.O_EXCL | os.O_WRONLY), "wb"
                )
            self.info = {
                "schema": 1,
                "id": identifier,
                "workspace": store.scope,
                "call_id": call_id[:128],
                "created_ms": time.time_ns() // 1_000_000,
                "termination": "unknown",
                "exit_code": None,
                # Whether the output was saved at least once; /details logs lists only such logs.
                "published": False,
                **{
                    name: {
                        "bytes": 0,
                        "observed_bytes": 0,
                        "sha256": hashlib.sha256().hexdigest(),
                        "eof": False,
                        "issue": None,
                    }
                    for name in self.streams
                },
            }
            self.hashes = {name: hashlib.sha256() for name in self.streams}
            self.closed = False
            save_json(self.root / "meta.json", self.info)
        except BaseException:
            # A half-made folder is removed, so that it never stands in the listing.
            for stream in self.streams.values():
                stream.close()
            shutil.rmtree(self.root, ignore_errors=True)
            if self.lease is not None:
                self.lease.__exit__(None, None, None)
            raise

    def append(self, stream: str, data: bytes) -> None:
        info = self.info[stream]
        info["observed_bytes"] += len(data)
        retained = data[: max(0, STREAM_LIMIT - info["bytes"])]
        if len(retained) < len(data):
            info["issue"] = "stream_limit"
        try:
            self.streams[stream].write(retained)
            self.hashes[stream].update(retained)
            info["bytes"] += len(retained)
        except OSError:
            info["issue"] = "storage_error"

    def publish(self) -> None:
        for name, stream in self.streams.items():
            stream.flush()
            self.info[name]["sha256"] = self.hashes[name].hexdigest()
        save_json(self.root / "meta.json", {**self.info, "published": True})
        self.info["published"] = True

    def finish(self, outcome: dict | None = None) -> dict:
        if self.closed:
            return self.info
        if outcome:
            self.info["termination"] = (
                "cancelled"
                if outcome["cancelled"]
                else "timed_out"
                if outcome["timed_out"]
                else "exited"
            )
            self.info["exit_code"] = outcome["exit_code"]
            for name in self.streams:
                self.info[name]["eof"] = outcome.get("capture_complete", True)
        self.publish()
        for stream in self.streams.values():
            os.fsync(stream.fileno())
            stream.close()
        self.lease.__exit__(None, None, None)
        self.closed = True
        self.store.prune()
        return self.info
