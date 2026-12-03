"""Private saved states of the workspace, so undo can put back what commands change.

A save records every folder, file and link in the workspace except what undo
leaves out by design: version-control folders (``.git``), protected files such as
keys and credentials (see ``policy``), what the workspace's ``.gitignore`` files
list, and other file systems mounted inside it. Saves are incremental: a file
whose mode, size, times and inode are unchanged since the previous save is not
read again. New contents go into one append-only pack per save, and one line per
save in ``log.jsonl`` records which paths changed since the previous save.

Everything lives in a private folder next to the session log (0700 folders,
0600 files) and is removed with the session. Nothing here writes inside the
workspace; ``WorkspaceWriter`` does that, only for a restore. The project's own
git data is never read or written: ignore rules are read by ``git ls-files``
against a private, empty git folder, with the user's git configuration ignored.

Bounds: a save stops after ``seconds``; saved data for a session stops at
``max_bytes``; a workspace with more than ``max_entries`` saved entries is not
saved. A stopped save leaves no partial state behind.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path

from ..policy import CREDENTIAL_STORES, fold, protected_component, protected_path
from ..tools.filesystem import TEMPORARY

SAVE_SECONDS = 15.0
SESSION_BYTES = 2 << 30
MAX_ENTRIES = 100_000
MAX_NESTED_REPOSITORIES = 64
# A file changed within this window of being read may change again within the same
# timestamp tick, so the next save reads it again instead of trusting its times.
RACY_NS = 2_000_000_000
CHUNK = 1 << 20
IGNORED_LISTING_BYTES = 64 << 20
CREDENTIAL_NAMES = frozenset(fold(name) for store in CREDENTIAL_STORES for name in store)

# A saved entry, as stored in the log and in memory:
#   ("d", mode)                                            folder
#   ("f", mode, sha256, size, mtime_ns, ctime_ns, inode)   regular file
#   ("l", target)                                          symbolic link
# Only the first three fields of a file, and all fields of the others, are its state;
# the rest decide whether the next save can skip reading it.


def state_of(entry) -> tuple | None:
    """The part of an entry that a restore puts back: kind, mode and content."""
    if entry is None:
        return None
    return tuple(entry[:3]) if entry[0] == "f" else tuple(entry)


# What to do when saving stopped for good, in the words of the warning (undo._warn).
PROJECT_FOLDER = "Start Gear Fifth in your project's folder instead."
SMALLER = (
    "List large generated folders in .gitignore, or start Gear Fifth in your project's folder."
)


class SaveStopped(Exception):
    """A save did not finish. ``message`` says why, in words that follow "because";
    ``lasting`` means saving stays off for this session; ``advice`` says what to do."""

    def __init__(self, message: str, *, lasting: bool = False, advice: str = ""):
        super().__init__(message)
        self.message, self.lasting, self.advice = message, lasting, advice


def _private_folder(path: Path) -> None:
    for folder in reversed([path, *path.parents]):
        if not folder.exists():
            folder.mkdir(mode=0o700)
    info = os.lstat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise SaveStopped(
            f"the folder that keeps the copies for undo, {path}, is not private to you",
            lasting=True,
        )


def _open_private(path: Path, flags: int) -> int:
    return os.open(path, flags | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)


class _Pack:
    """One save's new contents, written in order; nothing is visible until committed."""

    def __init__(self, path: Path):
        self.path, self.fd, self.size = path, None, 0

    def write(self, data: bytes) -> None:
        if self.fd is None:
            self.fd = _open_private(self.path, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        view = memoryview(data)
        while view:
            view = view[os.write(self.fd, view) :]
        self.size += len(data)

    def rewind(self, size: int) -> None:
        """Drop bytes written after ``size``, for content that turned out to be saved already."""
        if self.fd is not None and size < self.size:
            os.ftruncate(self.fd, size)
            os.lseek(self.fd, size, os.SEEK_SET)
            self.size = size

    def finish(self) -> None:
        if self.fd is not None:
            os.fsync(self.fd)
            os.close(self.fd)
            self.fd = None

    def discard(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        self.path.unlink(missing_ok=True)


class WorkspaceSaves:
    """Saved states of one workspace for one session. Methods are thread-safe."""

    def __init__(
        self,
        folder: Path | str,
        workspace: Path | str,
        *,
        seconds: float = SAVE_SECONDS,
        max_bytes: int = SESSION_BYTES,
        max_entries: int = MAX_ENTRIES,
    ):
        self.folder = Path(folder)
        self.workspace = Path(workspace)
        self.seconds, self.max_bytes, self.max_entries = seconds, max_bytes, max_entries
        self.lock = threading.RLock()
        self.cache: dict[str, tuple] = {}
        # Paths the latest save left out (.git, protected, ignored, other disks).
        self.left_out: set[str] = set()
        self._skipped: set[str] = set()
        self.history: dict[str, list[tuple[int, tuple | None]]] = {}
        self.blobs: dict[str, tuple[str, int, int]] = {}
        self.saves: dict[int, dict] = {}
        self.racy: set[str] = set()
        self.used = 0
        self.last = 0
        self.off: str | None = None
        self.off_advice = ""
        self.damaged = False
        self.loaded = False

    # Reading saved state -------------------------------------------------------------

    def load(self) -> None:
        """Read the log once; a damaged log turns saving off and keeps what is readable."""
        with self.lock:
            if self.loaded:
                return
            self.loaded = True
            log = self.folder / "log.jsonl"
            try:
                fd = _open_private(log, os.O_RDWR)
            except FileNotFoundError:
                self._remove_unlisted_packs()
                return
            except OSError as error:
                self.off = f"the copies kept for undo cannot be read ({error.strerror or error})"
                return
            with os.fdopen(fd, "r+b") as stream:
                data = stream.read()
                end = data.rfind(b"\n") + 1
                if end < len(data):
                    # A crash while appending leaves an unfinished last line; it never counted.
                    stream.truncate(end)
            for line in data[:end].splitlines():
                try:
                    self._apply(json.loads(line), len(line) + 1)
                except (ValueError, KeyError, TypeError, IndexError):
                    self.off = "the copies kept for undo in this session are damaged"
                    self.damaged = True
                    break
            self._remove_unlisted_packs()

    def _apply(self, record: dict, size: int) -> None:
        number = record["n"]
        if type(number) is not int or number != self.last + 1:
            raise ValueError("saves out of order")
        pack = record.get("pack")
        for digest, offset, size in record.get("blobs", []):
            if not isinstance(digest, str) or len(digest) != 64:
                raise ValueError("invalid content hash")
            self.blobs.setdefault(digest, (pack, int(offset), int(size)))
        self.used += size + (int(record.get("pack_bytes", 0)) if pack else 0)
        changed = []
        for path, entry in record.get("changes", {}).items():
            entry = tuple(entry) if entry is not None else None
            if entry is not None and entry[0] not in {"d", "f", "l"}:
                raise ValueError("unknown entry")
            self.history.setdefault(path, []).append((number, entry))
            if entry is None:
                self.cache.pop(path, None)
            else:
                self.cache[path] = entry
            changed.append(path)
        records = {
            path: (tuple(pair[0]) if pair[0] else None, tuple(pair[1]) if pair[1] else None)
            for path, pair in record.get("records", {}).items()
        }
        self.saves[number] = {
            "kind": record["kind"],
            "call": record.get("call"),
            "changed": changed,
            "records": records,
            "ts_ms": record.get("ts_ms"),
        }
        self.last = number

    def _remove_unlisted_packs(self) -> None:
        listed = {pack for pack, _, _ in self.blobs.values()}
        try:
            names = os.listdir(self.folder)
        except OSError:
            return
        for name in names:
            if name.endswith(".pack") and name not in listed:
                (self.folder / name).unlink(missing_ok=True)

    def state_at(self, number: int, path: str) -> tuple | None:
        """The entry a path had in save ``number``; None when it did not exist."""
        found = None
        for saved, entry in self.history.get(path, ()):
            if saved > number:
                break
            found = entry
        return found

    def changed_between(self, first: int, last: int) -> set[str]:
        """Paths whose entry changed in a save after ``first``, up to and including ``last``."""
        paths = set()
        for number in range(first + 1, last + 1):
            paths.update(self.saves.get(number, {}).get("changed", ()))
        return paths

    def find(self, kind: str, call: str, after: int = 0) -> int | None:
        for number in range(after + 1, self.last + 1):
            save = self.saves.get(number)
            if save and save["kind"] == kind and save["call"] == call:
                return number
        return None

    def has(self, digest: str) -> bool:
        return digest in self.blobs

    def open_blob(self, digest: str):
        """Yield the saved content in chunks, checking its hash at the end."""
        location = self.blobs.get(digest)
        if location is None:
            raise FileNotFoundError("no saved copy of this content")
        pack, offset, size = location
        fd = _open_private(self.folder / pack, os.O_RDONLY)
        try:
            hasher, remaining = hashlib.sha256(), size
            while remaining:
                chunk = os.pread(fd, min(CHUNK, remaining), offset + size - remaining)
                if not chunk:
                    raise OSError("the saved copy is shorter than recorded")
                hasher.update(chunk)
                remaining -= len(chunk)
                yield chunk
            if hasher.hexdigest() != digest:
                raise OSError("the saved copy is damaged")
        finally:
            os.close(fd)

    def read_blob(self, digest: str) -> bytes:
        return b"".join(self.open_blob(digest))

    # Saving ----------------------------------------------------------------------------

    def save(self, kind: str, call: str | None = None, stop: threading.Event | None = None) -> int:
        """Save the workspace and return the save's number, or raise SaveStopped."""
        with self.lock:
            self.load()
            if self.off:
                raise SaveStopped(self.off, lasting=True, advice=self.off_advice)
            started = time.monotonic()
            deadline = started + self.seconds
            try:
                _private_folder(self.folder)
                self._git_folder()
                entries, pending = self._scan(deadline, stop)
                number = self.last + 1
                pack = _Pack(self.folder / f"{number}.pack")
                try:
                    new_blobs = self._read_files(entries, pending, pack, deadline, stop)
                    pack.finish()
                except BaseException:
                    pack.discard()
                    raise
                changes = {
                    path: entry
                    for path, entry in entries.items()
                    if state_of(self.cache.get(path)) != state_of(entry)
                }
                changes.update({path: None for path in self.cache if path not in entries})
                self._commit(number, kind, call, changes, new_blobs, pack)
                self.cache = entries
                self.left_out = self._skipped
                return number
            except SaveStopped as stopped:
                if stopped.lasting:
                    self.off, self.off_advice = stopped.message, stopped.advice
                raise
            except OSError as error:
                raise SaveStopped(
                    f"a copy of this folder could not be made ({error.strerror or error})"
                ) from error

    def keep(self, contents: dict[str, bytes], records: dict, kind: str = "restore") -> int:
        """Record a restore: the contents it overwrote and each path's before and after."""
        with self.lock:
            self.load()
            if self.damaged:
                raise SaveStopped(self.off, lasting=True, advice=self.off_advice)
            _private_folder(self.folder)
            number = self.last + 1
            pack = _Pack(self.folder / f"{number}.pack")
            new_blobs = []
            try:
                for digest, data in contents.items():
                    if digest in self.blobs or any(item[0] == digest for item in new_blobs):
                        continue
                    if self.used + pack.size + len(data) > self.max_bytes:
                        raise self._full()
                    new_blobs.append((digest, pack.size, len(data)))
                    pack.write(data)
                pack.finish()
                self._commit(number, kind, None, {}, new_blobs, pack, records=records)
            except BaseException:
                pack.discard()
                raise
            return number

    def _full(self) -> SaveStopped:
        """The copies would pass the session's limit: on the first copy, the folder itself
        is too big; later, the copies added up over the session."""
        size = _size(self.max_bytes)
        if not self.saves:
            return SaveStopped(
                f"this folder is too big to keep a copy of (more than {size})",
                lasting=True,
                advice=PROJECT_FOLDER,
            )
        return SaveStopped(
            f"the copies kept for undo in this session reached {size}",
            lasting=True,
            advice="A new session starts with none.",
        )

    def _commit(self, number, kind, call, changes, new_blobs, pack, records=None) -> None:
        record = {
            "n": number,
            "kind": kind,
            "call": call,
            "ts_ms": time.time_ns() // 1_000_000,
            "pack": pack.path.name if pack.size else None,
            "pack_bytes": pack.size,
            "blobs": [list(item) for item in new_blobs],
            "changes": {path: list(entry) if entry else None for path, entry in changes.items()},
        }
        if records:
            record["records"] = {
                path: [list(before) if before else None, list(after) if after else None]
                for path, (before, after) in records.items()
            }
        if not pack.size:
            pack.discard()
        line = (json.dumps(record, ensure_ascii=True, separators=(",", ":")) + "\n").encode()
        fd = _open_private(self.folder / "log.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT)
        try:
            view = memoryview(line)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        except BaseException:
            os.close(fd)
            if pack.size:
                pack.discard()
            raise
        os.close(fd)
        self._apply(record, len(line))

    def _git_folder(self) -> Path:
        """A private, empty git folder: ``git ls-files`` needs one to read ignore rules."""
        folder = self.folder / "git"
        if not (folder / "HEAD").exists():
            for name in ("", "objects", "refs"):
                (folder / name).mkdir(mode=0o700, exist_ok=True)
            for name, text in (
                ("config", "[core]\n\trepositoryformatversion = 0\n\tbare = true\n"),
                ("HEAD", "ref: refs/heads/main\n"),
            ):
                fd = _open_private(folder / name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
                with os.fdopen(fd, "w") as stream:
                    stream.write(text)
        return folder

    def _ignored(self, tree: Path, deadline: float) -> set[str]:
        """Paths that .gitignore files in ``tree`` list, relative to it; folders end in /."""
        git = shutil.which("git")
        if git is None:
            raise SaveStopped(
                "git is not installed, so this folder's .gitignore rules cannot be read",
                lasting=True,
                advice="Install git, and commands can be undone in a new session.",
            )
        listing = self.folder / "ignored.tmp"
        command = [
            git,
            f"--git-dir={self._git_folder()}",
            f"--work-tree={tree}",
            "-c",
            "core.excludesFile=",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "ls-files",
            "-z",
            "--others",
            "--ignored",
            "--exclude-standard",
            "--directory",
        ]
        # Only PATH is kept: the user's git settings and GIT_* variables must not
        # redirect git to the project's own repository or change what it lists.
        env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.folder),
            "XDG_CONFIG_HOME": str(self.folder),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "LC_ALL": "C",
        }
        fd = _open_private(listing, os.O_WRONLY | os.O_CREAT | os.O_TRUNC)
        try:
            with subprocess.Popen(
                command,
                stdin=subprocess.DEVNULL,
                stdout=fd,
                stderr=subprocess.DEVNULL,
                cwd=self.folder,
                env=env,
            ) as process:
                try:
                    code = process.wait(timeout=max(0.1, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    raise self._slow() from None
            os.close(fd)
            fd = None
            if code != 0:
                raise SaveStopped(f"git could not read the .gitignore rules in {tree}")
            if listing.stat().st_size > IGNORED_LISTING_BYTES:
                raise SaveStopped(
                    "the .gitignore rules here list too many files",
                    lasting=True,
                    advice=PROJECT_FOLDER,
                )
            data = listing.read_bytes()
        finally:
            if fd is not None:
                os.close(fd)
            listing.unlink(missing_ok=True)
        return {os.fsdecode(item) for item in data.split(b"\0") if item}

    def _slow(self) -> SaveStopped:
        return SaveStopped(
            f"copying this folder took longer than {self.seconds:g} seconds",
            lasting=True,
            advice=SMALLER,
        )

    def _check(self, deadline: float, stop) -> None:
        if stop is not None and stop.is_set():
            raise SaveStopped("making the copy for undo was stopped")
        if time.monotonic() > deadline:
            raise self._slow()

    def _scan(self, deadline: float, stop) -> tuple[dict, list]:
        workspace = self.workspace
        if protected_path(workspace, workspace / "file"):
            raise SaveStopped(
                "this folder is inside a protected folder", lasting=True, advice=PROJECT_FOLDER
            )
        root = os.stat(workspace)
        ignored = self._ignored(workspace, deadline)
        entries, pending, nested = {}, [], 0
        skipped = self._skipped = set()
        folders = [("", str(workspace))]
        while folders:
            prefix, folder = folders.pop()
            try:
                listed = list(os.scandir(folder))
            except OSError as error:
                raise SaveStopped(
                    f"the folder {prefix or '.'} could not be read ({error.strerror or error})"
                ) from error
            for item in listed:
                name = item.name
                if name == ".git" or protected_component(name):
                    skipped.add(prefix + os.fsdecode(name))
                    continue
                if TEMPORARY.fullmatch(os.fsdecode(name)):
                    # The write tool's new content on its way into place: a save made
                    # meanwhile, such as a command's save after it ran, is no state
                    # of it that /undo should put back or remove.
                    continue
                path = prefix + os.fsdecode(name)
                if path in ignored or path + "/" in ignored:
                    skipped.add(path)
                    continue
                if fold(name) in CREDENTIAL_NAMES and protected_path(workspace, Path(item.path)):
                    skipped.add(path)
                    continue
                info = item.stat(follow_symlinks=False)
                if len(entries) >= self.max_entries:
                    raise SaveStopped(
                        f"this folder has more than {self.max_entries:,} files and folders "
                        "that .gitignore does not list",
                        lasting=True,
                        advice=SMALLER,
                    )
                if len(entries) % 512 == 0:
                    self._check(deadline, stop)
                mode = info.st_mode
                if stat.S_ISDIR(mode):
                    if info.st_dev != root.st_dev:
                        skipped.add(path)
                        continue
                    entries[path] = ("d", stat.S_IMODE(mode))
                    if os.path.lexists(os.path.join(item.path, ".git")):
                        # A repository inside the workspace has its own ignore rules.
                        nested += 1
                        if nested > MAX_NESTED_REPOSITORIES:
                            raise SaveStopped(
                                "this folder holds more than "
                                f"{MAX_NESTED_REPOSITORIES} git repositories",
                                lasting=True,
                                advice=PROJECT_FOLDER,
                            )
                        ignored.update(
                            path + "/" + inner for inner in self._ignored(Path(item.path), deadline)
                        )
                    folders.append((path + "/", item.path))
                elif stat.S_ISLNK(mode):
                    entries[path] = ("l", os.fsdecode(os.readlink(item.path)))
                elif stat.S_ISREG(mode):
                    old = self.cache.get(path)
                    if (
                        old is not None
                        and old[0] == "f"
                        and path not in self.racy
                        and tuple(old[3:]) == key(info)
                        and old[1] == stat.S_IMODE(mode)
                    ):
                        entries[path] = old
                    else:
                        pending.append((path, item.path))
        return entries, pending

    def _read_files(self, entries, pending, pack, deadline, stop) -> list:
        new_blobs, known = [], {}
        for path, location in sorted(pending):
            self._check(deadline, stop)
            try:
                fd = os.open(location, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            except OSError as error:
                raise SaveStopped(
                    f"the file {path} could not be read ({error.strerror or error})"
                ) from error
            try:
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode):
                    continue
                start, hasher, size = pack.size, hashlib.sha256(), 0
                while True:
                    chunk = os.read(fd, CHUNK)
                    if not chunk:
                        break
                    hasher.update(chunk)
                    size += len(chunk)
                    if self.used + pack.size + len(chunk) > self.max_bytes:
                        raise self._full()
                    pack.write(chunk)
                    if size % (16 * CHUNK) == 0:
                        self._check(deadline, stop)
                digest = hasher.hexdigest()
                if digest in self.blobs or digest in known:
                    pack.rewind(start)
                else:
                    known[digest] = True
                    new_blobs.append((digest, start, size))
                after = os.fstat(fd)
            finally:
                os.close(fd)
            # A file that changed while it was read is read again by the next save.
            entries[path] = ("f", stat.S_IMODE(info.st_mode), digest, *key(info))
            if key(after) != key(info) or time.time_ns() - info.st_mtime_ns < RACY_NS:
                self.racy.add(path)
            else:
                self.racy.discard(path)
        return new_blobs


def _size(count: int) -> str:
    for unit, shift in (("GiB", 30), ("MiB", 20), ("KiB", 10)):
        if count >= 1 << shift:
            return f"{count / (1 << shift):g} {unit}"
    return f"{count} bytes"


def key(info: os.stat_result) -> tuple:
    """Size, times and inode: when all match a saved file, its content is not read again."""
    return (info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_ino)
