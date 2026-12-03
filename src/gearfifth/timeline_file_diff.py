"""Compare immutable timeline file trees using the project's private Git objects."""

from __future__ import annotations

import fcntl
import os
import subprocess
from contextlib import contextmanager
from itertools import chain
from typing import NamedTuple

from .timeline_files import _decode_mode, _Objects, _ObjectTooLarge, _tree

_INPUT = 256 * 1024
_OUTPUT = 32 * 1024
_LINES = 240
_LINE_CHARS = 2048
_DIFF_SECONDS = 1.5
_KINDS = {b"40000": "directory", b"120000": "symbolic link", b"100644": "file", b"100755": "file"}


class _Entry(NamedTuple):
    kind: str
    oid: str
    mode: int | str | None = None  # File permission bits, or the OID of their sidecar.


class _Directory(NamedTuple):
    marker: str | None
    children: dict
    modes: dict

    def entry(self, name):
        item = self.children.get(name)
        if item is None:
            return None
        mode, oid = item
        kind = _KINDS.get(mode)
        if kind is None:
            raise OSError("Invalid timeline file type")
        if kind == "file":
            return _Entry(kind, oid, self.modes.get(name, int(mode, 8) & 0o777))
        if name in self.modes:
            raise OSError("Invalid permission sidecar in timeline")
        return _Entry(kind, oid)


_EMPTY = _Directory(None, {}, {})


@contextmanager
def comparison(files, before, after):
    if files._workspace_protected():
        raise PermissionError("Cannot compare a protected workspace")
    # Capture creates this lease before it publishes a root. Read-only comparisons
    # never create a missing store or ref and hold both pins against concurrent pruning.
    fd = os.open(files.store / "maintenance.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        files._pinned(before)
        if after != before:
            files._pinned(after)
        with _Objects(files) as objects:
            yield _Comparison(files, objects)
    finally:
        os.close(fd)


class _Comparison:
    def __init__(self, files, objects):
        self.files, self.objects = files, objects

    def directory(self, entry):
        if entry and entry.kind == "directory":
            return _Directory(*_tree(self.objects.read(entry.oid, b"tree")))
        return _EMPTY

    def bits(self, entry, directory):
        mode = directory.marker if entry.kind == "directory" else entry.mode
        if not isinstance(mode, str):
            return mode
        try:
            return _decode_mode(self.objects.read(mode, limit=4))
        except _ObjectTooLarge as error:
            raise OSError("Invalid permission metadata in timeline") from error

    def status(self, old, new, old_dir, new_dir):
        if old is None:
            return "added" if new is not None else None
        if new is None:
            return "deleted"
        if old.kind != new.kind:
            return "type changed"
        if old.kind != "directory" and old.oid != new.oid:
            return "modified"
        if (old.mode, old_dir.marker) != (new.mode, new_dir.marker) and self.bits(
            old, old_dir
        ) != self.bits(new, new_dir):
            return "mode changed"
        return None

    def changes(self, before, after):
        pending = [((), _Entry("directory", before), _Entry("directory", after))]
        rows = []
        while pending:
            parts, old, new = pending.pop()
            if old == new:
                continue  # Equal directory OIDs cover every descendant and permission marker.
            old_dir, new_dir = self.directory(old), self.directory(new)
            status = self.status(old, new, old_dir, new_dir)
            names = old_dir.children.keys() | new_dir.children.keys()
            # Nonempty directories already contribute all their affected children.
            if status and (not names or status not in {"added", "deleted"}):
                rows.append({"path": "/".join(parts) or ".", "status": status})
            for name in names:
                if (old_dir.children.get(name), old_dir.modes.get(name)) == (
                    new_dir.children.get(name),
                    new_dir.modes.get(name),
                ):
                    continue
                child = parts + (name,)
                if not self.files._excluded(child):
                    pending.append((child, old_dir.entry(name), new_dir.entry(name)))
        rows.sort(key=lambda entry: entry["path"])
        return rows

    def lookup(self, root, parts):
        entry = _Entry("directory", root)
        for i, name in enumerate(parts, 1):
            if self.files._excluded(parts[:i]):
                raise PermissionError("Protected paths cannot be compared")
            entry = self.directory(entry).entry(name)
            if entry is None:
                break  # A file or a symbolic link is never followed for a descendant lookup.
        return entry

    def preview(self, before, after, path):
        if not isinstance(path, str) or not path or "\0" in path:
            raise ValueError("Expected a relative path from the checkpoint comparison")
        parts = () if path == "." else tuple(path.split("/"))
        if any(part in {"", ".", ".."} for part in parts):
            raise ValueError("Expected a relative path from the checkpoint comparison")
        old, new = self.lookup(before, parts), self.lookup(after, parts)
        old_dir, new_dir = self.directory(old), self.directory(new)
        status = self.status(old, new, old_dir, new_dir)
        if not status:
            raise ValueError("This path has no entry change between the selected checkpoints")
        entry = new or old
        lines, notices = (), []
        if status == "type changed":
            notices.append(f"Type changed from {old.kind} to {new.kind}.")
        elif entry.kind == "symbolic link":
            notices.append(
                "Symbolic link target changed."
                if status == "modified"
                else f"Symbolic link {status}."
            )
        else:
            if old and new:
                left, right = self.bits(old, old_dir), self.bits(new, new_dir)
                if left != right:
                    notices.append(f"Permissions changed from {left:04o} to {right:04o}.")
            if entry.kind == "directory" and status in {"added", "deleted"}:
                notices.append(f"Directory {status}.")
            elif entry.kind == "file" and status != "mode changed":
                lines, message = self.text(old, new)
                if message:
                    notices.append(message)
        return {"path": path, "status": status, "lines": lines, "notice": " ".join(notices)}

    def text(self, old, new):
        # Batch-check reads object headers without starting a potentially huge blob
        # stream. Files stay pinned under the shared read lease between these requests.
        oids = [entry.oid for entry in (old, new) if entry]
        headers = self.files._git(
            "cat-file", "--batch-check", data=("\n".join(oids) + "\n").encode("ascii")
        ).splitlines()
        if len(headers) != len(oids):
            raise OSError("Incomplete timeline object headers")
        for oid, header in zip(oids, headers, strict=True):
            fields = header.split()
            if (
                len(fields) != 3
                or fields[:2] != [oid.encode("ascii"), b"blob"]
                or not fields[2].isdigit()
            ):
                raise OSError("Invalid timeline object header")
            if int(fields[2]) > _INPUT:
                return (), "A saved file exceeds the 256 KiB text preview limit."
        try:
            before = self.objects.read(old.oid, limit=_INPUT) if old else b""
            after = self.objects.read(new.oid, limit=_INPUT) if new else b""
        except _ObjectTooLarge:
            return (), "A saved file exceeds the 256 KiB text preview limit."
        try:
            if b"\0" in before or b"\0" in after:
                raise UnicodeError
            left, right = before.decode(), after.decode()
        except UnicodeError:
            return (), "Binary or non-UTF-8 file. Text preview is unavailable."
        if not before and not after:
            return (), "Empty file added." if new else "Empty file deleted."
        if not old or not new:
            text = right if new else left
            body = text.split("\n")
            if text.endswith("\n"):
                body.pop()
            span = "1" if len(body) == 1 else f"1,{len(body)}"
            header = f"@@ -0,0 +{span} @@" if new else f"@@ -{span} +0,0 @@"
            rows = chain((header,), (("+" if new else "-") + line for line in body))
        else:
            # Native diff operates only on the two object IDs. Ignore project attributes,
            # external programs and text conversions, and bound unusual worst-case edits.
            try:
                patch = self.files._git(
                    "-c",
                    "diff.suppressBlankEmpty=false",
                    "diff",
                    "--no-ext-diff",
                    "--no-textconv",
                    "--no-color",
                    "--no-renames",
                    "--text",
                    "--unified=3",
                    "--diff-algorithm=myers",
                    old.oid,
                    new.oid,
                    "--",
                    timeout=_DIFF_SECONDS,
                ).decode()
            except subprocess.TimeoutExpired:
                return (), "This text comparison exceeded the preview time limit."
            hunk = patch.find("\n@@ ")
            if hunk < 0:
                raise OSError("Could not read unified diff from the private Git store")
            rows = (
                line
                for line in patch[hunk + 1 :].split("\n")
                if line.startswith(("@@ ", "+", "-", " "))
            )
        lines, shortened = _display_rows(rows)
        notices = []
        if shortened:
            notices.append("Preview shortened to fit the display limits.")
        old_missing = bool(before and not before.endswith(b"\n"))
        new_missing = bool(after and not after.endswith(b"\n"))
        if old_missing or new_missing:
            if old_missing and new_missing:
                notices.append("Both versions lack a final newline.")
            else:
                notices.append(
                    "The previous version lacks a final newline."
                    if old_missing
                    else "The new version lacks a final newline."
                )
        return lines, " ".join(notices)


def _display_rows(rows):
    from .presentation import sanitize
    from .providers.common import redact_records

    output, remaining = [], _OUTPUT
    shortened = False
    for row in rows:
        if len(output) == _LINES or remaining < 5:
            shortened = True
            break
        safe = sanitize(redact_records(row), exact=True)
        if len(safe) > _LINE_CHARS:
            safe, shortened = safe[: _LINE_CHARS - 1] + "…", True
        encoded = safe.encode()
        if len(encoded) + 1 > remaining:
            output.append(encoded[: remaining - 4].decode(errors="ignore") + "…")
            shortened = True
            break
        output.append(safe)
        remaining -= len(encoded) + 1
    return tuple(output), shortened
