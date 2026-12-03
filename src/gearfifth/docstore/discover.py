"""Find the documents in a folder: a bounded walk that reads nothing but ignore files.

The walk honours the same ignore files as the search tools (``.ignore``,
``.gitignore``, ``.git/info/exclude``, through ``tools.search.Walker``), skips
protected paths (keys, credentials, the state folder), hidden and tool folders,
and never follows a link. Entries are visited in name order, so the result is
the same on every run.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path

from ..policy import METADATA_NAMES, fold, protected_folder, protected_path
from ..protocol import GearFifthError
from ..tools.search import Walker
from . import kinds

PROTECTED = "protected: may hold keys or credentials; never read"
LINK = "a link; links are not followed"


@dataclass(frozen=True)
class Candidate:
    """A document the walk found: its path relative to the folder and its metadata."""

    path: str
    kind: str
    size: int
    mtime_ns: int


@dataclass
class Found:
    folder: Path
    documents: list[Candidate] = field(default_factory=list)
    # (relative path, reason) for each document or folder that is not read.
    left_out: list[tuple[str, str]] = field(default_factory=list)


def canonical(folder: Path | str) -> Path:
    """The folder as an absolute path with every link resolved; it must exist."""
    try:
        path = Path(folder).expanduser().resolve(strict=True)
    except (OSError, RuntimeError) as error:
        raise GearFifthError("path_not_found", f"There is no folder {folder}") from error
    if not path.is_dir():
        raise GearFifthError("invalid_arguments", f"{folder} is not a folder")
    if protected_folder(path) is not None:
        raise GearFifthError(
            "policy_denied",
            f"{folder} may hold keys or credentials, or is Gear Fifth's state folder; "
            "docs mode does not read it",
        )
    return path


def _shown(relative: str) -> str:
    """A name that can be stored and printed even when it is not valid UTF-8."""
    return relative.encode("utf-8", "backslashreplace").decode("utf-8")


class _Rules(Walker):
    """The search tools' ignore rules, applied one folder at a time."""

    def layer(self, directory: Path):
        return self._rules(directory)

    def ignored(self, path: Path, directory: bool, layers) -> bool:
        return self._ignored(path, directory, layers)


def find(folder: Path, cancel=None) -> Found:
    """Walk folder (canonical, see canonical()) and return what docs mode would read."""
    found = Found(folder)
    rules = _Rules(folder)
    visited = 0
    stopped = False

    def visit(directory: Path, depth: int, layers: list) -> None:
        nonlocal visited, stopped
        if cancel is not None and cancel.is_set():
            raise GearFifthError("cancelled", "Stopped while looking at the folder")
        # The folder itself must be readable: a walk that saw nothing there would
        # otherwise remove every document from the index.
        try:
            layers = [*layers, rules.layer(directory)]
        except GearFifthError as error:
            if directory == folder:
                raise
            reason = f"its ignore rules cannot be read, so it was skipped ({error})"
            found.left_out.append((_shown(_relative(directory)), reason))
            return
        try:
            # At most the entries the limit still allows are held, even in a huge folder.
            entries = []
            with os.scandir(directory) as listing:
                for entry in listing:
                    entries.append(entry)
                    if visited + len(entries) > kinds.MAX_ENTRIES:
                        break
            entries.sort(key=lambda entry: entry.name)
        except OSError as error:
            if directory == folder:
                raise GearFifthError("io", f"Cannot list the folder {folder}: {error}") from error
            reason = f"cannot be listed ({error.strerror or error})"
            found.left_out.append((_shown(_relative(directory)), reason))
            return
        for entry in entries:
            if stopped:
                return
            visited += 1
            if visited > kinds.MAX_ENTRIES:
                stopped = True
                found.left_out.append(
                    (
                        ".",
                        f"more than {kinds.MAX_ENTRIES:,} files and folders; the rest were not looked at",
                    )
                )
                return
            path = Path(entry.path)
            relative = _relative(path)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            is_directory = stat.S_ISDIR(info.st_mode)
            is_link = stat.S_ISLNK(info.st_mode)
            if not (is_directory or is_link or stat.S_ISREG(info.st_mode)):
                continue  # sockets, pipes and devices are never documents
            if rules.ignored(path, is_directory, layers):
                continue
            name = entry.name
            folded = fold(name)
            if protected_path(folder, path):
                if folded not in METADATA_NAMES:
                    found.left_out.append((_shown(relative), PROTECTED))
                continue
            if name.startswith(".") or (is_directory and name in kinds.TOOL_FOLDERS):
                continue
            if is_link:
                # Only links a person would miss are listed: to a document or a folder.
                if kinds.kind_of(name) or kinds.not_read(name) or _links_to_folder(path):
                    found.left_out.append((_shown(relative), LINK))
                continue
            if is_directory:
                if (path / "pyvenv.cfg").is_file():
                    continue  # a Python virtual environment
                if depth >= kinds.MAX_DEPTH:
                    found.left_out.append(
                        (_shown(relative), f"deeper than {kinds.MAX_DEPTH} folders; not looked at")
                    )
                    continue
                visit(path, depth + 1, layers)
                continue
            reason = kinds.not_read(name)
            kind = kinds.kind_of(name)
            if reason is None and kind is None:
                continue  # images, archives, programs: not documents
            if reason is None and info.st_size > kinds.max_bytes(kind):
                reason = f"larger than {kinds.megabytes(kinds.max_bytes(kind))}"
            if reason is None and _shown(relative) != relative:
                reason = "its name is not valid UTF-8"
            if reason is not None:
                found.left_out.append((_shown(relative), reason))
                continue
            if len(found.documents) >= kinds.MAX_DOCUMENTS:
                stopped = True
                found.left_out.append(
                    (
                        ".",
                        f"more than {kinds.MAX_DOCUMENTS:,} documents; only the first "
                        f"{kinds.MAX_DOCUMENTS:,} are read; choose a smaller folder",
                    )
                )
                return
            found.documents.append(Candidate(relative, kind, info.st_size, info.st_mtime_ns))

    def _relative(path: Path) -> str:
        return path.relative_to(folder).as_posix() if path != folder else ""

    visit(folder, 1, [])
    return found


def _links_to_folder(path: Path) -> bool:
    try:
        return path.is_dir()
    except OSError:
        return False
