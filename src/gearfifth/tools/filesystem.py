"""Workspace operations anchored to no-follow Unix directory handles, and the
matching rules of the edit tool."""

from __future__ import annotations

import bisect
import difflib
import errno
import fcntl
import hashlib
import os
import re
import stat
import time
import uuid
from array import array
from contextlib import contextmanager
from pathlib import Path

from ..policy import protected_on_disk, protected_path
from ..protocol import GearFifthError

# A file over the whole-file read limit can still be read as a line range and
# searched, by streaming at most this many bytes per tool call.
MAX_SCAN_BYTES = 256 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024  # A longer line keeps its start; the rest is skipped.
# The temporary file of a write, renamed over the target once complete. A write that
# is killed before the rename leaves it; a later write in the same folder removes it.
TEMPORARY = re.compile(r"\.gearfifth-write-[0-9a-f]{32}")
# A temporary file younger than this may belong to a write between its creation and
# its lock, so it is never taken for a leftover.
LEFTOVER_AGE_SECONDS = 60


class FileTooLarge(GearFifthError):
    def __init__(self) -> None:
        super().__init__("invalid_arguments", "File exceeds the read limit")


class ChangedSinceProposed(GearFifthError):
    """The file a write or edit is about to change is not as it was when the change was
    proposed: it was created or changed since. The callers name the file."""

    def __init__(self, message: str, *, created: bool = False) -> None:
        super().__init__("stale_read", message)
        self.created = created


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def resolve(workspace: Path, cwd: Path, value: str, create: bool = False) -> Path:
    if not isinstance(value, str) or not value or "\0" in value:
        raise GearFifthError("invalid_arguments", "Expected a nonempty UTF-8 path")
    value.encode("utf-8")
    given = Path(value)
    if ".." in given.parts:
        raise GearFifthError("path_outside_workspace", "Parent traversal is not allowed")
    candidate = given if given.is_absolute() else cwd / given
    if not candidate.is_relative_to(workspace):
        raise GearFifthError("path_outside_workspace", "Path must resolve inside the workspace")
    if protected_path(workspace, candidate):
        raise GearFifthError("policy_denied", "Protected metadata or credential path")
    # Reject aliases, including interior symlinks, before acquiring authority.
    for parent in [candidate, *candidate.parents]:
        if parent == workspace:
            break
        if parent.is_symlink():
            raise GearFifthError("path_outside_workspace", "Symlink paths are not permitted")
    # A case-insensitive volume also opens .ssh as an equivalent spelling.
    if protected_on_disk(workspace, candidate):
        raise GearFifthError("policy_denied", "Protected metadata or credential path")
    try:
        target = candidate.resolve(strict=True)
    except FileNotFoundError:
        if not create:
            raise GearFifthError("path_not_found", "Path does not exist") from None
        target = _new_file(workspace, candidate)
    except NotADirectoryError:
        # A file stands where the path needs a folder.
        for part in reversed(candidate.parents):
            if part.is_relative_to(workspace) and part != workspace and part.is_file():
                shown = part.relative_to(workspace).as_posix()
                raise GearFifthError(
                    "invalid_arguments", f"{shown} is a file, not a folder"
                ) from None
        raise GearFifthError("invalid_arguments", "A part of the path is not a folder") from None
    if not target.is_relative_to(workspace) or protected_path(workspace, target):
        raise GearFifthError("path_outside_workspace", "Path must resolve inside the workspace")
    return target


def _new_file(workspace: Path, candidate: Path) -> Path:
    """Where a new file goes: its folder must exist, since file tools make no folders."""
    folder = candidate.parent
    shown = folder.relative_to(workspace).as_posix()
    try:
        parent = folder.resolve(strict=True)
    except FileNotFoundError:
        raise GearFifthError(
            "path_not_found",
            f"The folder {shown} does not exist; the file tools create files, not folders: "
            "create it with a command first",
        ) from None
    if not parent.is_dir():
        raise GearFifthError("invalid_arguments", f"{shown} is a file, not a folder")
    return parent / candidate.name


@contextmanager
def parent_handle(path: Path):
    if os.name != "posix":
        raise GearFifthError(
            "isolation_unavailable", "Secure file operations require Unix directory handles"
        )
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
    fd = os.open(path.anchor, flags)
    try:
        for component in path.parent.parts[1:]:
            child = os.open(component, flags, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd
    finally:
        os.close(fd)


def _read_at(fd: int, name: str, limit: int) -> bytes:
    file_fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
    with os.fdopen(file_fd, "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode):
            raise GearFifthError("invalid_arguments", "Expected a regular file")
        if metadata.st_size > limit:
            raise FileTooLarge()
        data = stream.read(limit + 1)
        if len(data) > limit:
            raise FileTooLarge()
        return data


def read(path: Path, limit: int = 256 * 1024) -> bytes:
    with parent_handle(path) as fd:
        return _read_at(fd, path.name, limit)


def _decode(line: bytes, cut: bool) -> str:
    try:
        return line.decode("utf-8")
    except UnicodeDecodeError as error:
        # A shortened line may end inside a character; any other bad byte is an error.
        if cut and error.reason == "unexpected end of data":
            return line[: error.start].decode("utf-8")
        raise


class TextLines:
    """Numbered UTF-8 lines of a regular file of any size, read without following links.

    Lines end at a line feed, and a carriage return before it is dropped.
    Iteration stops after ``max_bytes``; ``complete`` then stays False. Lines
    before ``first`` are counted but not decoded.
    """

    def __init__(self, path: Path, max_bytes: int, *, first: int = 1, cancel=None):
        self.path, self.max_bytes, self.first, self.cancel = path, max_bytes, first, cancel
        self.read_bytes, self.lines, self.complete = 0, 0, False

    def __iter__(self):
        with parent_handle(self.path) as fd:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
            file_fd = os.open(self.path.name, flags, dir_fd=fd)
        with os.fdopen(file_fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise GearFifthError("invalid_arguments", "Expected a regular file")
            while self.read_bytes < self.max_bytes:
                if self.lines % 4096 == 0 and self.cancel is not None and self.cancel.is_set():
                    raise GearFifthError("cancelled", "Read cancelled")
                line = stream.readline(MAX_LINE_BYTES)
                if not line:
                    self.complete = True
                    return
                self.read_bytes += len(line)
                self.lines += 1
                cut = len(line) == MAX_LINE_BYTES and not line.endswith(b"\n")
                rest = line
                while cut and rest and not rest.endswith(b"\n"):
                    if self.read_bytes >= self.max_bytes:
                        return
                    rest = stream.readline(MAX_LINE_BYTES)
                    self.read_bytes += len(rest)
                if self.lines >= self.first:
                    yield self.lines, _decode(line.removesuffix(b"\n").removesuffix(b"\r"), cut)
            self.complete = not stream.read(1)


def _check_at(fd: int, name: str, condition: dict, limit: int) -> None:
    kind = condition["kind"]
    if kind not in {"must_not_exist", "unchanged"}:
        raise GearFifthError("invalid_arguments", "File mutations require a content precondition")
    if kind == "must_not_exist":
        try:
            os.stat(name, dir_fd=fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        raise ChangedSinceProposed(
            f"{name} was created after this change was proposed, so nothing was changed; "
            "read it before you change it.",
            created=True,
        )
    if kind == "unchanged" and sha256(_read_at(fd, name, limit)) != condition["sha256"]:
        raise ChangedSinceProposed("File changed after it was read; read it again")


def _remove_leftovers(fd: int) -> None:
    """Remove the temporary files of earlier writes that were killed, in folder ``fd``.

    Each write holds a lock on its temporary file while it exists, so a file named
    like one that nobody holds and that is older than LEFTOVER_AGE_SECONDS is a
    leftover. Links, folders and other names are left alone; so is everything
    whose lock cannot be taken, such as on a file system without locks.
    """
    try:
        names = [entry.name for entry in os.scandir(fd) if TEMPORARY.fullmatch(entry.name)]
    except OSError:
        return
    for name in names:
        try:
            handle = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)
        except OSError:
            continue
        try:
            found = os.fstat(handle)
            if (
                not stat.S_ISREG(found.st_mode)
                or time.time() - found.st_mtime < LEFTOVER_AGE_SECONDS
            ):
                continue
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            now = os.stat(name, dir_fd=fd, follow_symlinks=False)
            if (now.st_dev, now.st_ino) == (found.st_dev, found.st_ino):
                os.unlink(name, dir_fd=fd)
        except OSError:
            continue
        finally:
            os.close(handle)


def write_atomic(
    path: Path, contents: bytes | None, condition: dict, limit: int = 256 * 1024
) -> None:
    if contents is not None and len(contents) > limit:
        raise GearFifthError(
            "output_limit",
            f"The new content of {path.name} ({len(contents):,} bytes) is more than the "
            f"{limit:,} bytes Gear Fifth writes to one file, so nothing was changed",
        )
    with parent_handle(path) as fd:
        _check_at(fd, path.name, condition, limit)
        if contents is None:
            if condition["kind"] != "must_not_exist":
                os.unlink(path.name, dir_fd=fd)
            try:
                os.fsync(fd)
            except OSError as error:
                raise GearFifthError("io", str(error), side_effect="happened") from error
            return
        _remove_leftovers(fd)
        temp = f".gearfifth-write-{uuid.uuid4().hex}"
        mode = None
        try:
            mode = stat.S_IMODE(os.stat(path.name, dir_fd=fd, follow_symlinks=False).st_mode)
        except FileNotFoundError:
            pass
        target = os.open(
            temp,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o666 if mode is None else 0o600,
            dir_fd=fd,
        )
        stream = os.fdopen(target, "wb")
        held = None
        try:
            try:
                # Held until the file is renamed or removed, through a second descriptor
                # that outlives the stream, so no other write takes it for a leftover.
                fcntl.flock(target, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = os.dup(target)
            except OSError as error:
                if error.errno not in {errno.ENOLCK, errno.EOPNOTSUPP, errno.ENOTSUP}:
                    raise
            with stream:
                stream.write(contents)
                stream.flush()
                if mode is not None:
                    os.fchmod(stream.fileno(), mode)
                os.fsync(stream.fileno())
            _check_at(fd, path.name, condition, limit)
            if condition["kind"] == "must_not_exist":
                # link publishes without replacing a file created concurrently.
                os.link(temp, path.name, src_dir_fd=fd, dst_dir_fd=fd, follow_symlinks=False)
                os.unlink(temp, dir_fd=fd)
            else:
                os.replace(temp, path.name, src_dir_fd=fd, dst_dir_fd=fd)
            try:
                os.fsync(fd)
            except OSError as error:
                raise GearFifthError("io", str(error), side_effect="happened") from error
        finally:
            stream.close()
            try:
                os.unlink(temp, dir_fd=fd)
            except FileNotFoundError:
                pass
            if held is not None:
                os.close(held)


# ------------------------------------------------------------- edit matching
#
# An edit replaces the one place where its old text occurs exactly. Only when old
# occurs nowhere exactly is it compared once more, line by line, after these
# differences are set aside on both sides:
#
# - whitespace at the end of a line (before its line feed, or at the end of the
#   file); whitespace at the very end of old counts only where the match ends at
#   a line end of the file;
# - the carriage return of a CRLF line end;
# - typographic quotes, read as the ASCII quote they stand for.
#
# Nothing else is set aside: indentation, spaces inside a line, letters and line
# feeds must agree. That comparison must find exactly one place, or the edit is
# refused. The place found is the file's own text, and only lines the edit changes
# take the model's new text, with the file's line ends; lines that new keeps as old
# had them keep the file's text. Files with a NUL character are matched exactly only.

QUOTES = str.maketrans(
    {
        "\u2018": "'",
        "\u2019": "'",
        "\u201a": "'",
        "\u201b": "'",
        "\u201c": '"',
        "\u201d": '"',
        "\u201e": '"',
        "\u201f": '"',
    }
)
# The closest-lines hint looks at files of at most this many lines when no line
# of old occurs in the file, and shows at most this many lines.
HINT_SEARCH_LINES = 20_000
HINT_LINES = 12
HINT_LINE_CHARS = 200
SET_ASIDE = "line ends, trailing whitespace and quote styles"


class _Lines:
    """``text`` compared tolerantly: ``normal`` is its lines without trailing
    whitespace and CR, with ASCII quotes, joined by line feeds; the arrays map a
    position in ``normal`` back to ``text``."""

    def __init__(self, text: str):
        self.starts, self.ends, self.normals = array("q"), array("q"), array("q")
        parts, position, normal = [], 0, 0
        for part in text.split("\n"):
            end = position + len(part)  # this line's line feed, or the end of text
            # A line end starts at the CR of a CRLF; trailing whitespace before it
            # belongs to the line.
            terminator = end - 1 if part.endswith("\r") and end < len(text) else end
            kept = text[position:terminator].rstrip().translate(QUOTES)
            self.starts.append(position)
            self.ends.append(terminator)
            self.normals.append(normal)
            parts.append(kept)
            position, normal = end + 1, normal + len(kept) + 1
        self.normal = "\n".join(parts)
        # Whether the last line lost whitespace at its end.
        self.trimmed_tail = len(parts[-1]) < len(text) - self.starts[-1]

    def _line(self, position: int) -> tuple[int, int, int]:
        line = bisect.bisect_right(self.normals, position) - 1
        following = self.normals[line + 1] - 1 if line + 1 < len(self.normals) else len(self.normal)
        return line, position - self.normals[line], following - self.normals[line]

    def start(self, position: int) -> int:
        """Where a match that begins at ``position`` of ``normal`` begins in ``text``."""
        line, column, width = self._line(position)
        return self.starts[line] + column if column < width else self.ends[line]

    def end(self, position: int) -> int:
        """Where a match that ends before ``position`` of ``normal`` ends in ``text``."""
        if position == 0:
            return 0
        line, column, width = self._line(position - 1)
        return self.starts[line] + column + 1 if column < width else self.starts[line + 1]


def tolerant_matches(text: str, old: str, limit: int = 2) -> list[tuple[int, int]]:
    """The places of ``text`` that ``old`` matches tolerantly, as ``(start, end)``
    offsets of the file's own text; at most ``limit``, overlapping ones included."""
    lines, wanted = _Lines(text), _Lines(old)
    needle = wanted.normal
    if not needle.strip():
        return []
    found = []
    position = lines.normal.find(needle)
    while position >= 0 and len(found) < limit:
        end = position + len(needle)
        if not wanted.trimmed_tail or end == len(lines.normal) or lines.normal[end] == "\n":
            found.append((lines.start(position), lines.end(end)))
        position = lines.normal.find(needle, position + 1)
    return found


def _segments(text: str) -> list[str]:
    """``text`` cut after each line feed; the last piece may be empty."""
    parts = text.split("\n")
    return [part + "\n" for part in parts[:-1]] + [parts[-1]]


def _line_end(text: str) -> str | None:
    """ "\\r\\n" or "\\n" when every line end of ``text`` is that one, else None."""
    feeds = text.count("\n")
    if not feeds:
        return None
    returns = text.count("\r\n")
    return "\r\n" if returns == feeds else "\n" if not returns else None


def _ended(segment: str, ending: str | None) -> str:
    if ending is None or not segment.endswith("\n"):
        return segment
    return segment.removesuffix("\r\n").removesuffix("\n") + ending


def tolerant_replace(text: str, old: str, new: str, span: tuple[int, int]) -> str:
    """``text`` with the place ``span`` that ``old`` matched replaced by ``new``.

    The comparison keeps every line feed, so the matched text and ``old`` have the
    same lines. Where ``new`` keeps a line of ``old`` unchanged, the file's line
    stays as it is; the lines ``new`` adds or changes get the file's line ends.
    """
    start, end = span
    real, wanted, given = _segments(text[start:end]), _segments(old), _segments(new)
    if len(real) != len(wanted):
        raise GearFifthError("no_match", "old did not match")
    ending = _line_end(text[start:end]) if "\n" in text[start:end] else _line_end(text)
    merged = []
    matcher = difflib.SequenceMatcher(None, wanted, given, autojunk=False)
    for tag, first, last, new_first, new_last in matcher.get_opcodes():
        if tag == "equal":
            merged.extend(real[first:last])
        else:
            merged.extend(_ended(segment, ending) for segment in given[new_first:new_last])
    return text[:start] + "".join(merged) + text[end:]


def closest_lines(text: str, old: str) -> str:
    """For an edit that matched nowhere: the numbered lines of ``text`` most like
    ``old``, introduced by one line; "" when no line is alike."""
    lines = text.split("\n")
    keys = [line.translate(QUOTES).strip() for line in lines]
    wanted = [line.translate(QUOTES).strip() for line in old.split("\n")]
    known = {key for key in wanted if key}
    if not known:
        return ""
    width = len(wanted)
    hits = [0]
    for key in keys:
        hits.append(hits[-1] + (key in known))
    starts = range(max(1, len(lines) - width + 1))
    best = max((hits[min(s + width, len(lines))] - hits[s] for s in starts), default=0)
    if best:
        tied = [s for s in starts if hits[min(s + width, len(lines))] - hits[s] == best][:64]
        first = max(
            tied,
            key=lambda s: (
                sum(keys[s + j] == wanted[j] for j in range(min(width, len(lines) - s))),
                -s,
            ),
        )
    elif len(lines) <= HINT_SEARCH_LINES:
        # No line of old occurs in the file: the line most like old's first line.
        offset, target = next((j, key) for j, key in enumerate(wanted) if key)
        matcher = difflib.SequenceMatcher(None, autojunk=False)
        matcher.set_seq2(target)
        score, line = 0.6, None
        for index, key in enumerate(keys):
            matcher.set_seq1(key)
            if key and matcher.real_quick_ratio() > score and matcher.quick_ratio() > score:
                ratio = matcher.ratio()
                if ratio > score:
                    score, line = ratio, index
        if line is None:
            return ""
        first = max(0, line - offset)
    else:
        return ""
    shown = lines[first : first + min(width, HINT_LINES)]
    numbered = [
        f"{first + number}: "
        + (row.removesuffix("\r")[:HINT_LINE_CHARS] + ("…" if len(row) > HINT_LINE_CHARS else ""))
        for number, row in enumerate(shown, 1)
    ]
    span = f"line {first + 1}" if len(shown) == 1 else f"lines {first + 1}-{first + len(shown)}"
    return f". The most similar text in the file, {span}:\n" + "\n".join(numbered)


def _exact_match_locations(text: str, old: str, first: int, second: int) -> str:
    """Describe the first four overlapping starts, using one-based character columns."""
    starts = [first, second]
    # A fifth hit suffices to say there are more, even on a highly repetitive line.
    while len(starts) < 5:
        following = text.find(old, starts[-1] + 1)
        if following < 0:
            break
        starts.append(following)

    places = []
    previous, line, line_start = 0, 1, 0
    for start in starts[:4]:
        feeds = text.count("\n", previous, start)
        if feeds:
            line += feeds
            line_start = text.rfind("\n", previous, start) + 1
        places.append(f"{line}:{start - line_start + 1}")
        previous = start
    more = " (more matches exist)" if len(starts) > 4 else ""
    return ", ".join(places) + more


def replace_once(
    text: str, old: str, new: str, *, tolerant: bool = True, at_line: int | None = None
) -> str:
    """``text`` with the one place that ``old`` matches replaced by ``new``.

    An exact match is used when there is one; two exact matches, overlapping ones
    included, are refused. Without one, and with ``tolerant``, the rules above
    apply. A refusal that finds no place names the most similar lines.
    """
    if not old:
        raise GearFifthError("invalid_arguments", "old must not be empty")
    if at_line is not None:
        if type(at_line) is not int or at_line < 1:
            raise GearFifthError("invalid_arguments", "at_line must be a positive integer.")
        start = 0
        for _ in range(1, at_line):
            newline = text.find("\n", start)
            if newline < 0:
                raise GearFifthError("no_match", f"Line {at_line} is outside the file.")
            start = newline + 1
        # Only the start must be on this line; old can span several lines.
        newline = text.find("\n", start)
        end = len(text) if newline < 0 else newline + len(old)
        offset = text.find(old, start, end)
        if offset < 0:
            raise GearFifthError("no_match", f"old did not match exactly on line {at_line}.")
        if text.find(old, offset + 1, end) >= 0:
            raise GearFifthError(
                "ambiguous_match", f"old has multiple starts on line {at_line}; include more text."
            )
        return text[:offset] + new + text[offset + len(old) :]
    offset = text.find(old)
    if offset >= 0:
        second = text.find(old, offset + 1)
        if second >= 0:
            raise GearFifthError(
                "ambiguous_match",
                "old must match exactly once, including overlapping matches. "
                f"Exact matches start at line:column {_exact_match_locations(text, old, offset, second)}. "
                "Read surrounding lines and include distinguishing text in old.",
            )
        return text[:offset] + new + text[offset + len(old) :]
    if not tolerant or "\0" in text:
        raise GearFifthError("no_match", "old did not match")
    spans = tolerant_matches(text, old)
    if len(spans) == 1:
        return tolerant_replace(text, old, new, spans[0])
    if spans:
        where = " and ".join(str(text.count("\n", 0, start) + 1) for start, _ in spans)
        raise GearFifthError(
            "ambiguous_match",
            f"old did not match exactly, and with {SET_ASIDE} set aside it matches more than "
            f"one place (from lines {where}); include more lines so that it matches one place",
        )
    raise GearFifthError("no_match", "old did not match" + closest_lines(text, old))
