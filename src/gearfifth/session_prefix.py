"""Immutable references for an exact journal fork. Each session owns its links.

Only this module reads the internal prefix marker; normal session readers see
the original sequence of v1 events. The journal directory lock serializes link
publication and collection across processes, including deletion of a parent.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import stat
import zlib
from pathlib import Path

from .protocol import GearFifthError

MARKER = b'{"gearfifth_prefix":1,'
STORE = ".checkpoint-objects"
PENDING = ".checkpoint-pending"
CHUNK_BYTES = 256 * 1024
NAME = re.compile(r"[jb]-[a-f0-9]{64}")


def encode(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()


def private_directory(path, *, create=False):
    if create:
        path.mkdir(mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise GearFifthError("session_io", f"Unsafe checkpoint history directory: {path}")


def _read(path, limit, *, max_size=None):
    private_directory(path.parent)
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
            or info.st_size > (limit if max_size is None else max_size)
        ):
            raise GearFifthError("session_corrupt", "Invalid or oversized checkpoint object")
        return stream.read(limit + 1)


def read_backup(path, digest, limit, maximum):
    return _read(path.with_suffix(".history") / ("b-" + digest), limit, max_size=maximum)


def _path_fields(kind, convert):
    """Translate read/undo evidence only. Dialogue and original tool requests are historical."""
    event = kind["type"]
    if event == "checkpoint_saved":
        kind = {
            **kind,
            "files": [
                {**f, "path": path}
                for f in kind["files"]
                if (path := convert(f["path"])) is not None
            ],
        }
        # Command saves are local to the originating session and their numbers can be reused.
        if "workspace" in kind:
            kind["workspace"] = None
    elif event == "tool_finished" and "observed" in kind["result"]:
        result = kind["result"]
        kind = {
            **kind,
            "result": {
                **result,
                "observed": [
                    {**f, "path": path}
                    for f in result["observed"]
                    if (path := convert(f["path"])) is not None
                ],
            },
        }
    elif event == "files_restored":
        kind = {**kind, "files": [path for p in kind["files"] if (path := convert(p)) is not None]}
        if "saved" in kind:
            kind["saved"] = None
    return kind


def workspace_relative(value, workspace):
    if isinstance(value, str):
        path = Path(value)
        if path.is_absolute() and path.is_relative_to(workspace):
            name = path.relative_to(workspace)
            if ".." not in name.parts:
                return name.as_posix()
    return None


def pack_chunks(events, workspace):
    def relative(value):
        name = workspace_relative(value, workspace)
        return {"relative": name} if name is not None else None

    data, count = bytearray(), 0
    for event in events:
        if event["seq"] == 1:
            continue
        line = encode([event["seq"], event["ts_ms"], _path_fields(event["kind"], relative)]) + b"\n"
        if data and len(data) + len(line) > CHUNK_BYTES:
            yield bytes(data), count
            data, count = bytearray(), 0
        data.extend(line)
        count += 1
    if data:
        yield bytes(data), count


def _store_link(history, name, make_data, verify_existing):
    """Called under the journal directory lock. Publish fully written immutable objects."""
    store = history.parent / STORE
    private_directory(store, create=True)
    obj = store / name
    created = False
    try:
        info = obj.lstat()
    except FileNotFoundError:
        temp = store / (".new-" + secrets.token_hex(12))
        try:
            with os.fdopen(os.open(temp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "wb") as out:
                out.write(make_data())
                out.flush()
                os.fsync(out.fileno())
            temp.replace(obj)
            created = True
        finally:
            temp.unlink(missing_ok=True)
        info = obj.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise GearFifthError("session_io", "Unsafe shared checkpoint object")
    if not created:
        verify_existing(obj)
    try:
        os.link(obj, history / name, follow_symlinks=False)
    except BaseException:
        if created:
            obj.unlink(missing_ok=True)
        raise


def _read_chunk(path, digest, size):
    packed = _read(path, size + size // 100 + 1024)
    decoder = zlib.decompressobj()
    try:
        data = decoder.decompress(packed, size + 1)
    except zlib.error as error:
        raise GearFifthError("session_corrupt", "Damaged checkpoint event chunk") from error
    if (
        len(data) != size
        or not decoder.eof
        or decoder.unused_data
        or decoder.unconsumed_tail
        or hashlib.sha256(data).hexdigest() != digest
    ):
        raise GearFifthError("session_corrupt", "Damaged checkpoint event chunk")
    return data


def _verify_backup(path, data):
    if _read(path, len(data)) != data:
        raise GearFifthError("session_corrupt", "Damaged shared checkpoint backup")


def write_prefix(history, events, workspace, child, backups):
    chunks = []
    for data, count in pack_chunks(events, workspace):
        digest = hashlib.sha256(data).hexdigest()
        _store_link(
            history,
            "j-" + digest,
            lambda: zlib.compress(data),
            lambda path: _read_chunk(path, digest, len(data)),
        )
        chunks.append([digest, len(data), count])
    for digest, data in backups:
        _store_link(history, "b-" + digest, lambda: data, lambda path: _verify_backup(path, data))
    tasks = sum(e["kind"]["type"] == "user_message" for e in events)
    return (
        encode(
            {
                "gearfifth_prefix": 1,
                "session": child,
                "through": events[-1]["seq"],
                "tasks": tasks,
                "chunks": chunks,
            }
        )
        + b"\n"
    )


def descriptor(line, first, path, limit):
    try:
        value = json.loads(line)
        session = first["session"]
        if (
            value["gearfifth_prefix"] != 1
            or value["session"] != session
            or not isinstance(session, str)
            or Path(path).name != session + ".jsonl"
            or type(value["through"]) is not int
            or not isinstance(value["chunks"], list)
        ):
            raise ValueError("invalid prefix identity")
        total = records = 0
        for digest, size, count in value["chunks"]:
            if (
                not isinstance(digest, str)
                or not re.fullmatch("[0-9a-f]{64}", digest)
                or type(size) is not int
                or type(count) is not int
                or not 0 < count <= size
            ):
                raise ValueError("invalid chunk descriptor")
            total += size
            records += count
        if (
            total > limit
            or value["through"] != records + 1
            or type(value.get("tasks")) is not int
            or not 0 <= value["tasks"] <= records
        ):
            raise ValueError("invalid prefix length")
        return value
    except (KeyError, TypeError, ValueError, RecursionError) as error:
        raise GearFifthError("session_corrupt", f"Damaged checkpoint prefix in {path}") from error


def inherited(value, path, workspace):
    def restore(value):
        if not isinstance(value, dict) or set(value) != {"relative"}:
            raise ValueError("invalid relative checkpoint path")
        name = Path(value["relative"])
        if name.is_absolute() or ".." in name.parts:
            raise ValueError("invalid relative checkpoint path")
        return str(Path(workspace) / name)

    try:
        for digest, size, count in value["chunks"]:
            data = _read_chunk(Path(path).with_suffix(".history") / ("j-" + digest), digest, size)
            lines = data.splitlines()
            if len(lines) != count:
                raise ValueError("invalid record count")
            for line in lines:
                seq, timestamp, kind = json.loads(line)
                yield {
                    "v": 1,
                    "session": value["session"],
                    "seq": seq,
                    "ts_ms": timestamp,
                    "kind": _path_fields(kind, restore),
                }
    except (OSError, KeyError, TypeError, ValueError, zlib.error, RecursionError) as error:
        raise GearFifthError(
            "session_corrupt", f"Cannot read inherited checkpoint events for {path}"
        ) from error


def inspect_links(root_fd, child):
    """Recognize only private, regular links to the store's *same inode*."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        folder = os.open(child + ".history", flags, dir_fd=root_fd)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(folder)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise GearFifthError("session_io", "Unsafe checkpoint history directory")
        names = os.listdir(folder)
        if not names:
            return []
        store = os.open(STORE, flags, dir_fd=root_fd)
        try:
            info = os.fstat(store)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise GearFifthError("session_io", "Unsafe shared checkpoint directory")
            for name in names:
                if not NAME.fullmatch(name):
                    raise GearFifthError("session_io", "Unsafe checkpoint history entry")
                link = os.stat(name, dir_fd=folder, follow_symlinks=False)
                canonical = os.stat(name, dir_fd=store, follow_symlinks=False)
                if (
                    not stat.S_ISREG(link.st_mode)
                    or link.st_uid != os.getuid()
                    or link.st_mode & 0o077
                    or (link.st_dev, link.st_ino) != (canonical.st_dev, canonical.st_ino)
                ):
                    raise GearFifthError("session_io", "Unsafe checkpoint object link")
        finally:
            os.close(store)
        return names
    finally:
        os.close(folder)


def remove_links(root_fd, child, names):
    """Release only this session's ownership. The last release collects the object."""
    folder = os.open(
        child + ".history", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd
    )
    store = None
    count = size = 0
    try:
        if names:
            store = os.open(STORE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
        for name in names:
            os.unlink(name, dir_fd=folder)
            info = os.stat(name, dir_fd=store, follow_symlinks=False)
            if info.st_nlink == 1:
                os.unlink(name, dir_fd=store)
                count += 1
                size += info.st_size
        if store is not None:
            os.fsync(store)
    finally:
        if store is not None:
            os.close(store)
        os.close(folder)
    os.rmdir(child + ".history", dir_fd=root_fd)
    return count, size


def collect_unowned(root_fd):
    """Reclaim objects left by a process that stopped between two directory operations."""
    try:
        store = os.open(STORE, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=root_fd)
    except FileNotFoundError:
        return
    try:
        info = os.fstat(store)
        if info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise GearFifthError("session_io", "Unsafe shared checkpoint directory")
        for name in os.listdir(store):
            obj = os.stat(name, dir_fd=store, follow_symlinks=False)
            if (
                (NAME.fullmatch(name) or re.fullmatch(r"\.new-[0-9a-f]{24}", name))
                and stat.S_ISREG(obj.st_mode)
                and obj.st_uid == os.getuid()
                and not obj.st_mode & 0o077
                and obj.st_nlink == 1
            ):
                os.unlink(name, dir_fd=store)
    finally:
        os.close(store)


def recover_publication(root_fd, child):
    """Roll back an unpublished fork or finish unlinking the staged, already published log."""
    temporary = "." + child + PENDING
    try:
        staged = os.stat(temporary, dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(staged.st_mode) or staged.st_uid != os.getuid() or staged.st_mode & 0o077:
        raise GearFifthError("session_io", "Unsafe staged checkpoint journal")
    try:
        published = os.stat(child + ".jsonl", dir_fd=root_fd, follow_symlinks=False)
    except FileNotFoundError:
        if staged.st_nlink != 1:
            raise GearFifthError("session_io", "Unexpected staged journal links")
        names = inspect_links(root_fd, child)
        if names is not None:
            remove_links(root_fd, child, names)
        collect_unowned(root_fd)
    else:
        if (published.st_dev, published.st_ino) != (
            staged.st_dev,
            staged.st_ino,
        ) or staged.st_nlink != 2:
            raise GearFifthError(
                "session_io", "A different session owns the staged checkpoint name"
            )
    os.unlink(temporary, dir_fd=root_fd)
    os.fsync(root_fd)
    return True
