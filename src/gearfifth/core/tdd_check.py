"""Revert each unit of change in place, rerun the test, and always restore the file.

The check runs where the project lives, so its tools, virtual environments and
absolute paths behave exactly as in the real test run. Before Gear Fifth reverts a file
it saves the current bytes in a private folder; a check stopped by a crash is
repaired on the next start. Gear Fifth never overwrites a file that changed meanwhile.

A check holds its folder's lock from the first revert to the last restore, so a second
session in the same folder never puts a file back under a running test, and two checks
never interleave. A session in a read-only mode only reports what an interrupted check
left behind; it does not change files.
"""

from __future__ import annotations

import asyncio
import contextlib
import fcntl
import hashlib
import json
import os
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path

from gearfifth.core.tdd_changes import FileChange, Unit
from gearfifth.execution.storage import create_private_directories
from gearfifth.protocol import GearFifthError


def _digest(data: bytes | None) -> str | None:
    return None if data is None else hashlib.sha256(data).hexdigest()


def _read(path: Path) -> bytes | None:
    if path.is_symlink():
        raise GearFifthError(
            "mode_forbidden", f"The TDD change check does not follow symlinks: {path}"
        )
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def _put(path: Path, data: bytes | None, mode: int) -> None:
    if data is None:
        path.unlink(missing_ok=True)
        return
    temporary = path.with_name(f".{path.name}.gearfifth-{secrets.token_hex(4)}")
    try:
        # Created private, so a backup is never readable by others even briefly.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
        with os.fdopen(os.open(temporary, flags, 0o600), "wb") as stream:
            stream.write(data)
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


# Files this process has reverted and not yet put back, by backup record. A forced
# quit skips the finally block that restores them, so it restores them itself.
_unrestored: dict[Path, tuple[Backups, Path, dict]] = {}

LOCKS = "locks"
# How long a check waits for another session's check of the same files to finish.
CHECK_WAIT_SECONDS = 2.0
BUSY = (
    "another Gear Fifth session is running a TDD change check of these files; "
    "run this check again when that one has finished"
)
NO_FLOCK = (
    "File locks are not supported in {root}; Gear Fifth uses lock files that name "
    "their process there instead"
)


def restore_unfinished() -> list[str]:
    """Put back each file this process is still checking; for a forced quit.

    Returns a note for each file that was not put back.
    """
    notes = []
    while _unrestored:
        record, (backups, path, details) = _unrestored.popitem()
        try:
            note = backups.restore(record, details)
        except (OSError, ValueError, KeyError, RecursionError, GearFifthError) as error:
            note = (
                f"Could not put back {path} ({_reason(error)}); Gear Fifth tries again when it "
                "next starts in this workspace"
            )
        if note and not note.startswith("Restored"):
            notes.append(note)
    return notes


def _reason(error: BaseException) -> str:
    """A plain reason for a failed file operation, without Python's error syntax."""
    if isinstance(error, GearFifthError):
        return error.message
    if isinstance(error, OSError) and error.strerror:
        return error.strerror.lower()
    return "its record is damaged" if isinstance(error, (ValueError, KeyError)) else str(error)


def _file_key(path: Path) -> str:
    """The file itself, whatever the spelling of its path: its folder's device and inode
    and its name in that folder, folded, as a case-insensitive disk folds it."""
    folder = os.stat(path.parent)
    text = f"{folder.st_dev}:{folder.st_ino}:{path.name.casefold()}"
    return hashlib.sha256(text.encode()).hexdigest()[:32]


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class _Lock:
    """One file's check lock: flock where it works, else a lock file naming the process."""

    def __init__(self, folder: Path, key: str):
        self.path = folder / f"{key}.lock"
        self.fd: int | None = None
        self.pid_file: Path | None = None
        self.fallback = False

    def take(self) -> bool:
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return False
        except OSError:
            # Network and FUSE folders may refuse flock (ENOTSUP, ENOLCK).
            os.close(fd)
            self.fallback = True
            return self._take_pid_file()
        self.fd = fd
        return True

    def _take_pid_file(self) -> bool:
        target = self.path.with_suffix(".pid")
        for _ in range(2):
            try:
                fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            except FileExistsError:
                try:
                    holder = int(target.read_text().strip() or "0")
                except (OSError, ValueError):
                    holder = 0
                if holder and _alive(holder):
                    return False
                target.unlink(missing_ok=True)  # left by a process that is gone
                continue
            with os.fdopen(fd, "w") as stream:
                stream.write(str(os.getpid()))
            self.pid_file = target
            return True
        return False

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        if self.pid_file is not None:
            self.pid_file.unlink(missing_ok=True)
            self.pid_file = None


class Backups:
    """Private copies of files the check is changing, kept until each file is restored.

    Records and locks are shared by every session of the user. A lock belongs to a file
    (its folder's identity and its name), so the same folder reached by another
    spelling, a link, or a parent or sub-folder session waits for it all the same.
    With ``workspace``, recovery acts only on files inside that folder, found by identity.
    """

    def __init__(self, root: Path, workspace: Path | None = None):
        self.root = Path(root)
        self.workspace = Path(workspace) if workspace is not None else None
        self.notes: list[str] = []

    def _lock(self, path: Path) -> _Lock:
        folder = self.root / LOCKS
        create_private_directories(folder)
        return _Lock(folder, _file_key(path))

    def _note_fallback(self, lock: _Lock) -> None:
        note = NO_FLOCK.format(root=self.root / LOCKS)
        if lock.fallback and note not in self.notes:
            self.notes.append(note)

    @contextlib.asynccontextmanager
    async def checking(
        self, paths: list[Path] | None = None, wait: float = CHECK_WAIT_SECONDS
    ) -> AsyncIterator[None]:
        """Hold the lock of every file the check changes, for the whole check.

        Another session's check of any of them is waited for briefly; after that the
        check stops with a plain reason instead of interleaving with it.
        """
        held: list[_Lock] = []
        try:
            try:
                locks = sorted(
                    (self._lock(Path(path)) for path in paths or ()), key=lambda lock: lock.path
                )
            except OSError as error:
                raise GearFifthError(
                    "tdd_check", f"its locks in {self.root} cannot be made ({_reason(error)})"
                ) from None
            deadline = asyncio.get_running_loop().time() + wait
            for lock in locks:
                while True:
                    try:
                        taken = lock.take()
                    except OSError as error:
                        raise GearFifthError(
                            "tdd_check", f"its lock {lock.path} cannot be taken ({_reason(error)})"
                        ) from None
                    self._note_fallback(lock)
                    if taken:
                        held.append(lock)
                        break
                    if asyncio.get_running_loop().time() >= deadline:
                        raise GearFifthError("tdd_check", BUSY)
                    await asyncio.sleep(0.05)
            yield
        finally:
            for lock in held:
                lock.release()

    def save(self, path: Path, current: bytes | None, reverted: bytes | None) -> Path:
        create_private_directories(self.root)
        record = self.root / f"{secrets.token_hex(8)}.json"
        mode = path.stat().st_mode & 0o7777 if current is not None else 0o644
        if current is not None:
            _put(record.with_suffix(".bak"), current, 0o600)
        details = {
            "path": str(path),
            "current": _digest(current),
            "reverted": _digest(reverted),
            "mode": mode,
        }
        _put(record, json.dumps(details).encode(), 0o600)
        return record

    def discard(self, record: Path) -> None:
        record.unlink(missing_ok=True)
        record.with_suffix(".bak").unlink(missing_ok=True)

    @staticmethod
    def _kept(record: Path, details: dict) -> str:
        """Where Gear Fifth's copy of the file is, in words."""
        backup = record.with_suffix(".bak")
        if details.get("current") is None:
            return "no copy was needed: the file did not exist before the check"
        if backup.exists():
            return f"Gear Fifth's copy is kept at {backup}"
        return "Gear Fifth's copy of it is missing"

    def restore(self, record: Path, details: dict | None = None) -> str | None:
        """Put back the saved file if it still holds the reverted version; return a note.

        ``details`` is the record as this process wrote it; without it the record is
        read from disk.
        """
        if details is None:
            details = json.loads(record.read_text())
        path, backup = Path(details["path"]), record.with_suffix(".bak")
        state = _digest(_read(path))
        if state == details["current"]:
            self.discard(record)
            return None
        if state == details["reverted"]:
            saved = backup.read_bytes() if details["current"] is not None else None
            _put(path, saved, details["mode"])
            self.discard(record)
            return f"Restored {path} after an interrupted TDD change check"
        return f"{path} changed while Gear Fifth was checking it; {self._kept(record, details)}"

    def _records(self) -> list[tuple[Path, dict | None]]:
        rows = []
        # Records sit in the folder itself, or one folder down (earlier layout).
        candidates = [*self.root.glob("*.json"), *self.root.glob("*/*.json")]
        for record in sorted(path for path in candidates if path.parent.name != LOCKS):
            try:
                rows.append((record, json.loads(record.read_text())))
            except (OSError, ValueError, RecursionError):
                rows.append((record, None))
        return rows

    def _in_workspace(self, path: Path) -> bool:
        """Whether ``path`` lies in this session's folder, judged by folder identity."""
        if self.workspace is None:
            return True
        try:
            target = os.stat(self.workspace)
        except OSError:
            return False
        folder = path.parent
        while True:
            try:
                info = os.stat(folder)
            except OSError:
                info = None
            if info is not None and (info.st_dev, info.st_ino) == (target.st_dev, target.st_ino):
                return True
            if folder.parent == folder:
                return False
            folder = folder.parent

    def recover(self, *, restore: bool = True, reason: str | None = None) -> list[str]:
        """Repair what an interrupted check left behind in this folder; return notes.

        A file whose check is still running in another session is left alone. With
        ``restore`` false, as in Plan or a read-only sandbox (``reason`` says
        which), files are left as they are and each note says how to put them back.
        """
        if not self.root.is_dir():
            return []
        notes = []
        for record, details in self._records():
            if not _valid_record(details):
                notes.append(
                    f"An interrupted TDD change check left a damaged record at {record}; "
                    "Gear Fifth left it and its copy in place for you to inspect"
                )
                continue
            path = Path(details["path"])
            if not self._in_workspace(path):
                continue
            try:
                lock = self._lock(path)
                taken = lock.take()
            except OSError as error:
                notes.append(
                    f"Could not check {path} after an interrupted TDD change check "
                    f"({_reason(error)}); {self._kept(record, details)}"
                )
                continue
            self._note_fallback(lock)
            try:
                if not taken:
                    notes.append(
                        "A TDD change check is running in another Gear Fifth session; it has a "
                        f"change undone in {path} and puts it back when the check ends. Gear "
                        "Fifth did not change the file."
                    )
                    continue
                notes.extend(self._repair(record, details, restore, reason))
            finally:
                lock.release()
        return [*self.notes, *notes]

    def _repair(self, record: Path, details: dict, restore: bool, reason: str | None):
        path = Path(details["path"])
        if not restore:
            state = _safe_digest(path)
            if state == details["current"]:
                self.discard(record)
                return []
            left = (
                "with a change undone"
                if state == details["reverted"]
                else "in a state Gear Fifth cannot read"
                if state is False
                else "changed since then"
            )
            return [
                f"An interrupted TDD change check left {path} {left}; "
                f"{self._kept(record, details)}. {reason or 'This session does not change files'}"
                ": start Gear Fifth in Build or TDD mode, without the read-only sandbox, in this "
                "folder to put it back"
            ]
        try:
            note = self.restore(record, details)
        except (OSError, GearFifthError) as error:
            note = (
                f"Could not check {path} after an interrupted TDD change check "
                f"({_reason(error)}); {self._kept(record, details)}"
            )
        return [note] if note else []

    @contextlib.contextmanager
    def reverted(self, path: Path, current: bytes | None, reverted: bytes | None) -> Iterator[None]:
        try:
            if _read(path) != current:
                raise GearFifthError("tdd_check", f"{path} changed before the TDD change check")
            record = self.save(path, current, reverted)
            details = json.loads(record.read_text())
        except OSError as error:
            raise GearFifthError(
                "tdd_check", f"{path} could not be saved before undoing it ({_reason(error)})"
            ) from None
        _unrestored[record] = (self, path, details)
        try:
            try:
                _put(path, reverted, details["mode"])
            except OSError as error:
                raise GearFifthError(
                    "tdd_check", f"{path} could not be changed for the check ({_reason(error)})"
                ) from None
            yield
        finally:
            # Absent when a forced quit has put the file back already.
            if _unrestored.pop(record, None) is not None:
                try:
                    note = self.restore(record, details)
                except (OSError, GearFifthError) as error:
                    note = (
                        f"{path} could not be put back ({_reason(error)}); "
                        f"{self._kept(record, details)}"
                    )
                if note and not note.startswith("Restored"):
                    raise GearFifthError("tdd_check", note)


def _valid_record(details) -> bool:
    """A record as save() writes it: anything else is reported, never acted on."""
    return (
        isinstance(details, dict)
        and isinstance(details.get("path"), str)
        and os.path.isabs(details["path"])
        and all(
            details.get(key) is None or isinstance(details.get(key), str)
            for key in ("current", "reverted")
        )
        and {"current", "reverted"} <= details.keys()
        and type(details.get("mode")) is int
    )


def _safe_digest(path: Path) -> str | None | bool:
    """The file's digest, or False when it cannot be read."""
    try:
        return _digest(_read(path))
    except (OSError, GearFifthError):
        return False


async def check_units(
    changes: list[FileChange], backups: Backups, run: Callable[[Unit], Awaitable[bool]]
) -> list[tuple[Unit, bool]]:
    """Return (unit, needed) pairs: a unit is needed when the test fails without it."""
    results = []
    async with backups.checking([change.path for change in changes]):
        for change in changes:
            for unit in change.units:
                with backups.reverted(change.path, change.after, change.reverted(unit)):
                    passed = await run(unit)
                results.append((unit, not passed))
    return results
