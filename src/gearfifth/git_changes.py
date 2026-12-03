"""The working tree's changes as git sees them, read without changing anything.

``read_git_changes`` lists what ``git status`` reports inside the workspace, staged
and not staged, with line counts and bounded diffs that Python makes from the
blobs git stores and the files on disk. Every path passes the same protected-path
and read rules as the read tool before any of its bytes are read; binary, large,
linked and submodule entries are summarised, never shown.

Git runs read-only: no optional locks (the index is never rewritten), no
file-system monitor, no clean or smudge filters, no external diff or text
conversion, no lazy fetch and no transport at all, so nothing reaches the network
and no program other than git runs. Every git command shares one time bound, and
each one's output is bounded in bytes.
"""

from __future__ import annotations

import difflib
import os
import re
import selectors
import shutil
import subprocess
import threading
import time
from pathlib import Path

from .inspection import (
    MAX_DIFF_BYTES,
    MAX_DIFF_INPUT,
    MAX_DIFF_LINES,
    TOTAL_DIFF_BYTES,
    _diff,
    _read_action,
)
from .protocol import GearFifthError
from .tools import filesystem as fs

GIT_SECONDS = 10  # all git commands of one reading together
MAX_GIT_FILES = 200  # rows in one reply
STATUS_BYTES = 4 << 20  # git status output
CONFIG_BYTES = 256 << 10  # git config --list output
BLOB_BYTES = 8 << 20  # blob contents read for one reply
LINK, SUBMODULE = "120000", "160000"
STATUS_WORDS = {
    "A": "added",
    "M": "modified",
    "D": "deleted",
    "T": "type_changed",
    "U": "unmerged",
}
NOTICE = (
    "What git reports in the workspace, read without changing anything. "
    "Binary, large, linked and protected files are listed without their contents."
)


class GitSlow(Exception):
    """A git command ran past the reading's time bound."""


def _environment() -> dict:
    """The user's environment without GIT_* variables that redirect or change git."""
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(
        GIT_OPTIONAL_LOCKS="0",
        GIT_NO_LAZY_FETCH="1",
        GIT_TERMINAL_PROMPT="0",
        GIT_PAGER="cat",
        LC_ALL="C",
    )
    return env


def _run(command: list, cwd: Path, deadline: float, limit: int, data: bytes | None = None):
    """Run one git command; return (exit code, output, error text). Output past
    ``limit`` stops it (code None); past the deadline it is stopped (GitSlow)."""
    process = subprocess.Popen(
        command,
        cwd=cwd,
        env=_environment(),
        stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if data is not None:

        def feed():
            try:
                process.stdin.write(data)
                process.stdin.close()
            except OSError:
                pass

        threading.Thread(target=feed, name="gearfifth-git-input", daemon=True).start()
    output, error, over = bytearray(), bytearray(), False
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            selector.register(process.stderr, selectors.EVENT_READ)
            streams = 2
            while streams and not over:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise GitSlow()
                for key, _ in selector.select(remaining):
                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        selector.unregister(key.fileobj)
                        streams -= 1
                    elif key.fileobj is process.stdout:
                        output += chunk
                        over = len(output) > limit
                    elif len(error) < 4096:
                        error += chunk
        if over:
            return None, bytes(output[:limit]), ""
        code = process.wait(timeout=max(0.01, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        raise GitSlow() from None
    finally:
        if process.poll() is None:
            process.kill()
        process.wait()
        for stream in (process.stdout, process.stderr):
            stream.close()
    return code, bytes(output), error.decode("utf-8", "replace").strip()


class Git:
    """One reading's git: the binary, its read-only settings and the shared deadline."""

    def __init__(self, workspace: Path, deadline: float):
        self.workspace, self.deadline = workspace, deadline
        binary = shutil.which("git")
        if binary is None:
            raise GearFifthError("git_unavailable", "git was not found")
        self.base = [
            binary,
            "--no-optional-locks",
            "--literal-pathspecs",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-c",
            "core.attributesFile=" + os.devnull,
            "-c",
            "diff.external=",
            "-c",
            "protocol.allow=never",
        ]

    def run(self, *arguments, limit: int, data: bytes | None = None):
        return _run([*self.base, *arguments], self.workspace, self.deadline, limit, data)

    def without_filters(self) -> None:
        """Turn off every clean, smudge and process filter that any configuration
        names: comparing a file with the index otherwise runs its filter."""
        code, output, _ = self.run("config", "-z", "--list", limit=CONFIG_BYTES)
        names = set()
        for entry in output.split(b"\0"):
            key = entry.split(b"\n", 1)[0].decode("utf-8", "replace")
            match = re.fullmatch(r"filter\.(.+)\.(clean|smudge|process|required)", key, re.I)
            if match:
                names.add(match.group(1))
        for name in sorted(names):
            for key, value in (
                ("clean", ""),
                ("smudge", ""),
                ("process", ""),
                ("required", "false"),
            ):
                self.base += ["-c", f"filter.{name}.{key}={value}"]
        if code is None:
            raise GearFifthError("git_failed", "git's configuration is too large to read")


def _entries(output: bytes) -> tuple[dict, list[dict]]:
    """``git status --porcelain=v2 -z --branch`` as branch facts and entries."""
    branch, entries = {}, []
    fields = output.split(b"\0")
    for raw in fields:
        if not raw:
            continue
        line = raw.decode("utf-8", "surrogateescape")
        if line.startswith("# branch.head "):
            branch["head"] = line[len("# branch.head ") :]
        elif line.startswith("# branch.oid "):
            branch["oid"] = line[len("# branch.oid ") :]
        elif line.startswith("1 "):
            parts = line.split(" ", 8)
            if len(parts) == 9:
                _, xy, _sub, m_head, m_index, m_tree, h_head, h_index, path = parts
                entries.append(
                    {
                        "xy": xy,
                        "modes": (m_head, m_index, m_tree),
                        "head": h_head,
                        "index": h_index,
                        "path": path,
                    }
                )
        elif line.startswith("u "):
            parts = line.split(" ", 10)
            if len(parts) == 11:
                _, xy, _sub, m1, m2, m3, m_tree, _h1, h2, _h3, path = parts
                entries.append(
                    {
                        "xy": "UU",
                        "modes": (m1, m2, m3, m_tree),
                        "head": h2,
                        "index": h2,
                        "path": path,
                        "unmerged": True,
                    }
                )
        elif line.startswith("? "):
            entries.append({"xy": "?", "modes": (), "path": line[2:], "untracked": True})
    return branch, entries


def _rows(entries: list[dict]) -> list[dict]:
    """One row per area: staged (HEAD to index), then not staged (index to disk)."""
    staged, unstaged = [], []
    for entry in entries:
        xy = entry["xy"]
        if entry.get("untracked"):
            unstaged.append({"entry": entry, "area": "unstaged", "letter": "A", "untracked": True})
        elif entry.get("unmerged"):
            unstaged.append({"entry": entry, "area": "unstaged", "letter": "U"})
        else:
            if xy[0] in STATUS_WORDS:
                staged.append({"entry": entry, "area": "staged", "letter": xy[0]})
            if xy[1] in STATUS_WORDS:
                unstaged.append({"entry": entry, "area": "unstaged", "letter": xy[1]})
    return staged + unstaged


def _lines(data: bytes) -> list[str] | None:
    """Lines as the diff splits them, or None for binary bytes."""
    if b"\0" in data:
        return None
    try:
        return re.findall(r"[^\n]*\n|[^\n]+", data.decode("utf-8"))
    except UnicodeError:
        return None


def _counts(old: list[str], new: list[str]) -> tuple[int, int]:
    added = removed = 0
    matcher = difflib.SequenceMatcher(None, old, new, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag != "equal":
            removed += i2 - i1
            added += j2 - j1
    return added, removed


def read_git_changes(
    workspace: Path, policy, read_spec: dict, *, path: str | None = None, seconds=GIT_SECONDS
) -> dict:
    """The working tree's changes inside ``workspace``; see the module docstring.

    ``path`` (relative to the workspace) limits the reply to that file's rows, so a
    diff the combined bound left out can be read alone.
    """
    workspace = Path(workspace)
    deadline = time.monotonic() + seconds
    try:
        git = Git(workspace, deadline)
    except GearFifthError:
        return {"repository": False, "files": [], "message": "git was not found"}
    try:
        return _read(git, workspace, policy, read_spec, path)
    except GitSlow:
        raise GearFifthError(
            "git_timeout", f"git did not answer within {seconds:g} seconds"
        ) from None


def _read(git: Git, workspace: Path, policy, read_spec: dict, wanted: str | None) -> dict:
    code, output, error = git.run("rev-parse", "--show-toplevel", limit=64 << 10)
    if code != 0:
        if "not a git repository" in error.lower() or code is None:
            return {"repository": False, "files": []}
        raise GearFifthError("git_failed", error.splitlines()[0] if error else "git failed")
    root = Path(os.fsdecode(output.rstrip(b"\n")))
    git.without_filters()
    code, output, error = git.run(
        "status",
        "--porcelain=v2",
        "-z",
        "--branch",
        "--untracked-files=all",
        "--no-renames",
        "--ignore-submodules=dirty",
        "--",
        ".",
        limit=STATUS_BYTES,
    )
    listing_cut = code is None
    if code not in (0, None):
        raise GearFifthError("git_failed", error.splitlines()[0] if error else "git status failed")
    if listing_cut:
        # The last entry may be cut: drop it.
        output = output[: output.rfind(b"\0") + 1]
    branch, entries = _entries(output)
    rows = []
    # git names the top folder by its real path; the workspace may be spelled through a link.
    real = Path(os.path.realpath(workspace))
    for row in _rows(entries):
        absolute = root / row["entry"]["path"]
        if not absolute.is_relative_to(real):
            continue
        row["path"] = absolute.relative_to(real).as_posix()
        if wanted is None or row["path"] == wanted:
            rows.append(row)
    total = len(rows)
    staged_total = sum(1 for row in rows if row["area"] == "staged")
    rows = rows[:MAX_GIT_FILES]
    for row in rows:
        _prepare(row, workspace, policy, read_spec)
    _fetch_blobs(git, rows)
    budget = TOTAL_DIFF_BYTES
    files = []
    for row in rows:
        shown = _finish(row, workspace, budget)
        budget -= len(shown["diff"].encode())
        files.append(shown)
    head = branch.get("head")
    return {
        "repository": True,
        "branch": None if head in (None, "(detached)") else head,
        "detached": head == "(detached)",
        "commit": (branch.get("oid") or "")[:12] if branch.get("oid") != "(initial)" else "",
        "files": files,
        "staged": staged_total,
        "unstaged": total - staged_total,
        "total_files": total,
        "truncated": listing_cut or total > len(files) or any(row["truncated"] for row in files),
        "notice": NOTICE,
    }


def _prepare(row: dict, workspace: Path, policy, read_spec: dict) -> None:
    """Decide what the row's two sides are, after the path passes the read rules."""
    entry, area = row["entry"], row["area"]
    row.update(kind="text", message="", old=None, new=None, old_blob=None, new_blob=None)
    try:
        resolved = fs.resolve(workspace, workspace, row["path"], True)
        policy.check(_read_action(workspace, resolved), read_spec)
    except (GearFifthError, OSError, UnicodeError) as error:
        row.update(kind="protected", message=str(error) or "This path cannot be read")
        return
    modes = entry.get("modes") or ()
    if SUBMODULE in modes:
        row.update(kind="submodule", message="Submodule: its commits are not shown here.")
        return
    if LINK in modes:
        row.update(kind="link", message="Symbolic link: not shown.")
        return
    row["resolved"] = resolved
    letter = row["letter"]
    if area == "staged":
        row["old_blob"] = None if letter == "A" else entry["head"]
        row["new_blob"] = None if letter == "D" else entry["index"]
    else:
        row["old_blob"] = None if row.get("untracked") else entry["index"]
        row["on_disk"] = letter != "D"


def _fetch_blobs(git: Git, rows: list[dict]) -> None:
    """Read the small blobs the rows need: sizes first, then contents within bounds."""
    wanted = []
    for row in rows:
        for side in ("old_blob", "new_blob"):
            oid = row.get(side)
            if oid and set(oid) != {"0"} and oid not in wanted:
                wanted.append(oid)
    if not wanted:
        return
    code, output, _ = git.run(
        "cat-file",
        "--batch-check",
        limit=1 << 20,
        data="".join(f"{oid}\n" for oid in wanted).encode(),
    )
    sizes = {}
    for line in output.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 3 and parts[1] == "blob" and parts[2].isdigit():
            sizes[parts[0]] = int(parts[2])
    small, budget = [], BLOB_BYTES
    for oid in wanted:
        if oid in sizes and sizes[oid] <= MAX_DIFF_INPUT and sizes[oid] <= budget:
            small.append(oid)
            budget -= sizes[oid]
    contents = {}
    if small:
        code, output, _ = git.run(
            "cat-file",
            "--batch",
            limit=BLOB_BYTES + 128 * len(small),
            data="".join(f"{oid}\n" for oid in small).encode(),
        )
        index = 0
        while index < len(output):
            end = output.find(b"\n", index)
            if end < 0:
                break
            parts = output[index:end].split()
            if len(parts) != 3 or not parts[2].isdigit():
                break
            size = int(parts[2])
            contents[parts[0].decode()] = output[end + 1 : end + 1 + size]
            index = end + 1 + size + 1
    for row in rows:
        for side in ("old_blob", "new_blob"):
            oid = row.get(side)
            if oid:
                row[side + "_size"] = sizes.get(oid)
                row[side + "_data"] = contents.get(oid)


def _side(row: dict, side: str, workspace: Path):
    """One side's bytes, None for no file, or a (kind, message) summary."""
    if side == "new" and "on_disk" in row:
        if not row["on_disk"]:
            return None
        try:
            return fs.read(row["resolved"], MAX_DIFF_INPUT)
        except fs.FileTooLarge:
            size = row["resolved"].stat().st_size
            return ("large", f"Large file ({_size(size)}): not shown.")
        except FileNotFoundError:
            return None
    oid = row.get(side + "_blob")
    if not oid or set(oid) == {"0"}:
        return None
    data = row.get(side + "_blob_data")
    if data is not None:
        return data
    size = row.get(side + "_blob_size")
    if size is not None and size > MAX_DIFF_INPUT:
        return ("large", f"Large file ({_size(size)}): not shown.")
    return ("unavailable", "git did not give this file's stored contents.")


def _size(count: int) -> str:
    if count >= 1 << 20:
        return f"{count / (1 << 20):.1f} MB"
    return f"{max(1, round(count / 1024))} KB"


def _finish(row: dict, workspace: Path, budget: int) -> dict:
    shown = {
        "path": row["path"],
        "area": row["area"],
        "status": "untracked" if row.get("untracked") else STATUS_WORDS[row["letter"]],
        "letter": row["letter"],
        "kind": row["kind"],
        "added": None,
        "removed": None,
        "diff": "",
        "truncated": False,
        "omitted": False,
    }
    if row["kind"] != "text":
        shown["message"] = row["message"]
        return shown
    try:
        old, new = _side(row, "old", workspace), _side(row, "new", workspace)
    except (GearFifthError, OSError) as error:
        shown.update(kind="unavailable", message=str(error))
        return shown
    for value in (old, new):
        if isinstance(value, tuple):
            shown.update(kind=value[0], message=value[1])
            return shown
    old_lines, new_lines = _lines(old or b""), _lines(new or b"")
    if old_lines is None or new_lines is None:
        shown.update(kind="binary", message="Binary file: not shown.")
        return shown
    if len(old_lines) + len(new_lines) > MAX_DIFF_LINES:
        shown.update(kind="large", message="File has too many lines for a diff preview.")
        return shown
    shown["added"], shown["removed"] = _counts(old_lines, new_lines)
    if budget <= 0:
        shown.update(omitted=True, message="Left out to keep this reply small; select it to read.")
        return shown
    preview = _diff(
        old, new, row["path"], min(MAX_DIFF_BYTES, budget), from_label="a", to_label="b"
    )
    shown.update(diff=preview["diff"], truncated=preview["truncated"])
    if preview.get("message"):
        shown["message"] = preview["message"]
    return shown


def recheck(policy, read_spec: dict, workspace: Path, data: dict) -> dict:
    """Apply the current read rules again before a finished reading is returned."""
    for row in data.get("files", []):
        if row["kind"] == "protected":
            continue
        try:
            policy.check(_read_action(workspace, workspace / row["path"]), read_spec)
        except GearFifthError as error:
            row.update(kind="protected", diff="", added=None, removed=None, message=str(error))
    return data
