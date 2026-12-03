"""Private bounded files shared by memory, command logs and supervisors."""

import asyncio
import fcntl
import json
import os
import stat
import tempfile
import time
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path

from ..protocol import GearFifthError


def create_private_directories(path: Path) -> None:
    """Create each missing folder on the way to path as 0700; existing folders keep their mode."""
    missing = []
    current = path
    while not current.exists() and not current.is_symlink():
        missing.append(current)
        current = current.parent
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)


def make_private(path: Path) -> None:
    """Remove group and other access from Gear Fifth's own existing file or folder at path.

    Earlier versions created ~/.gearfifth and its input history with the default
    mode. Only a regular file or folder that the user owns is changed; a link
    or a missing path is left alone.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return
    try:
        info = os.fstat(fd)
        if (
            info.st_uid == os.getuid()
            and info.st_mode & 0o077
            and (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode))
        ):
            os.fchmod(fd, stat.S_IMODE(info.st_mode) & ~0o077)
    finally:
        os.close(fd)


def private_directory(path: Path, create: bool = True) -> bool:
    if not path.exists() and not path.is_symlink():
        if not create:
            return False
        create_private_directories(path)
    # Never accept a symlink anywhere in the authority chain.
    for part in [path, *path.parents]:
        if part.is_symlink():
            raise GearFifthError("io", "Private storage must not traverse symlinks")
    for parent in path.parents:
        if parent.name == ".gearfifth":
            break
        if ".gearfifth" in parent.parts:
            metadata = parent.stat()
            if metadata.st_mode & 0o077 or metadata.st_uid != os.getuid():
                raise GearFifthError(
                    "io", "Storage folders must be private, owned directories (chmod 700)"
                )
    info = path.stat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise GearFifthError("io", "Storage folders must be private, owned directories (chmod 700)")
    return True


def open_private(path: Path, flags: int = os.O_RDONLY) -> int:
    fd = os.open(path, flags | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, 0o600)
    info = os.fstat(fd)
    if (
        not stat.S_ISREG(info.st_mode)
        or (info.st_nlink > 1 or flags & os.O_CREAT and info.st_nlink != 1)
        or info.st_mode & 0o077
        or info.st_uid != os.getuid()
    ):
        os.close(fd)
        raise GearFifthError("io", "Storage files must be private regular files without hard links")
    return fd


def load_json(path: Path, limit: int = 4 * 1024 * 1024) -> dict:
    with os.fdopen(open_private(path), "rb") as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise GearFifthError("io", "Storage file exceeds its limit")
    try:
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise GearFifthError("io", "Storage metadata must be an object")
        return value
    except (UnicodeError, ValueError) as error:
        raise GearFifthError("io", "Storage file is damaged") from error


def save_json(path: Path, data: dict) -> None:
    raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    save_bytes(path, raw)


def save_bytes(path: Path, raw: bytes) -> None:
    private_directory(path.parent)
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=".pending-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@contextmanager
def lock_file(path: Path, *, shared: bool = False, blocking: bool = False, timeout: float = 0):
    """Acquire a private lock; a bounded wait blocks the caller, so an async caller
    that must not hold up its event loop uses lock_file_waiting instead.

    The lock belongs to the open file, which is not inherited across exec, so it
    ends with its holder: the system releases it when the holder exits or is killed.
    """
    private_directory(path.parent)
    fd = open_private(path, os.O_RDWR | os.O_CREAT)
    try:
        operation = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, operation | (0 if blocking else fcntl.LOCK_NB))
                break
            except BlockingIOError as error:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GearFifthError(
                        "policy_denied", "This project has a conflicting active operation"
                    ) from error
                time.sleep(min(0.005, remaining))
        yield fd
    finally:
        os.close(fd)


@asynccontextmanager
async def lock_file_waiting(path: Path, timeout: float):
    """An exclusive lock_file for async callers: waits for the lock up to timeout
    seconds without blocking the event loop, then refuses as lock_file does.

    The block must not await, so that the lock stays held until its change is
    complete even if the caller is cancelled.
    """
    deadline = time.monotonic() + timeout
    while True:
        lock = lock_file(path)
        try:
            fd = lock.__enter__()
            break
        except GearFifthError as error:
            if error.code != "policy_denied" or time.monotonic() >= deadline:
                raise
        await asyncio.sleep(0.005)
    try:
        yield fd
    finally:
        lock.__exit__(None, None, None)
