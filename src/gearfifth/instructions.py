"""Bounded, non-executable project guidance with race-resistant file reads."""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from typing import BinaryIO

from gearfifth.protocol import GearFifthError

CUT = "\n[truncated]\n"


def unreadable(error: OSError, path: Path) -> GearFifthError:
    """One plain line naming the file and what is wrong, never an errno text."""
    number = error.errno
    if number == errno.ELOOP or number == errno.ENOTDIR and os.path.islink(path):
        reason = "is a symbolic link, which Gear Fifth does not follow"
    elif number == errno.ENOTDIR:
        reason = "is not a folder"
    elif number == errno.ENOENT and os.path.islink(path):
        reason = f"is a link to {os.readlink(path)}, which does not exist"
    elif number == errno.ENOENT:
        reason = "does not exist"
    elif number in {errno.EACCES, errno.EPERM}:
        reason = "cannot be read: permission denied"
    else:
        reason = f"cannot be read: {os.strerror(number).lower()}" if number else "cannot be read"
    return GearFifthError("io", f"{path} {reason}")


def open_regular_file(path: Path) -> BinaryIO:
    """Open an absolute canonical path without following replaced parent links."""
    path = Path(path)
    if not path.is_absolute() or ".." in path.parts:
        raise GearFifthError(
            "invalid_arguments", "Expected a canonical absolute configuration path"
        )
    directory = None
    fd = None
    # The part of the path being opened, named in an error.
    current = Path("/")
    try:
        if os.name == "posix":
            directory = os.open("/", os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
            for part in path.parts[1:-1]:
                current = current / part
                child = os.open(
                    part,
                    os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                    dir_fd=directory,
                )
                os.close(directory)
                directory = child
            current = path
            fd = os.open(
                path.name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=directory,
            )
        else:
            current = path
            fd = os.open(path, os.O_RDONLY)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise GearFifthError("invalid_arguments", f"{path} is not a regular file")
        result = os.fdopen(fd, "rb")
        fd = None
        return result
    except OSError as error:
        raise unreadable(error, current) from error
    finally:
        if directory is not None:
            os.close(directory)
        if fd is not None:
            os.close(fd)


def read_text(path: Path, budget: int) -> tuple[str, bool]:
    with open_regular_file(path) as source:
        raw = source.read(budget + 1)
    decoded = raw.decode("utf-8", errors="replace")
    encoded = decoded.encode("utf-8")
    return encoded[:budget].decode("utf-8", errors="ignore"), len(encoded) > budget


def check_file(path: Path, project: bool, root: Path) -> Path:
    try:
        if project and path.is_symlink():
            raise GearFifthError("policy_denied", f"Skipped symlinked instruction file {path}")
        resolved = path.resolve(strict=True)
        if project and resolved != path:
            raise GearFifthError("policy_denied", f"Skipped aliased instruction file {path}")
        if project and not resolved.is_relative_to(root):
            raise GearFifthError(
                "policy_denied", "Skipped an instruction symlink outside the workspace"
            )
        str(resolved).encode("utf-8", errors="strict")
        return resolved
    except OSError as error:
        raise unreadable(error, path) from error
    except UnicodeError:
        raise GearFifthError("io", f"{path!r} has a name that is not UTF-8") from None


def _directories(workspace: Path, cwd: Path) -> tuple[Path, Path]:
    try:
        root, directory = Path(workspace).resolve(strict=True), Path(cwd).resolve(strict=True)
    except OSError as error:
        raise GearFifthError("io", str(error)) from error
    if not directory.is_relative_to(root):
        raise GearFifthError(
            "path_outside_workspace", "Instruction directory is outside the workspace"
        )
    return root, directory


def _absent(path: Path, project: bool) -> GearFifthError | None:
    """None when the file is there to be checked; a skip notice, or "" when only a missing
    name means nothing to load. A project folder's AGENTS.md that is a broken link, passed
    over for its CLAUDE.md, is named too."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        linked = path.with_name("AGENTS.md")
        if project and path.name == "CLAUDE.md" and os.path.islink(linked):
            return GearFifthError("policy_denied", f"Skipped symlinked instruction file {linked}")
        return GearFifthError("io", "")
    except OSError as error:
        return unreadable(error, path)
    return None


def _preferred(directory: Path) -> Path:
    preferred = directory / "AGENTS.md"
    try:
        found = preferred.is_file()
    except OSError:
        # A folder that cannot be entered: _absent says so for its AGENTS.md.
        return preferred
    return preferred if found else directory / "CLAUDE.md"


# The project's own instruction file that the last start-up load used, per workspace
# and home, or "" when it used none: the start line names only what the model got.
_PROJECT_FILE: dict[tuple[str, str], str] = {}


def project_instructions(root: Path, home: Path | None) -> str | None:
    """The name of the project's instruction file the last load used, "" for none, or
    None when this workspace has not been loaded in this process."""
    return _PROJECT_FILE.get((str(Path(root).resolve()), str(Path(home or Path.home()))))


def load_instructions(
    workspace: Path, cwd: Path | None = None, home: Path | None = None, max_bytes: int = 32 * 1024
) -> dict:
    """Global guidance followed by workspace-to-current-directory instructions."""
    root, directory = _directories(workspace, cwd or workspace)
    ancestors = [directory]
    while ancestors[-1] != root:
        ancestors.append(ancestors[-1].parent)
    mine = Path(home or Path.home()) / ".gearfifth/AGENTS.md"
    paths = [(mine, False)]
    paths.extend((_preferred(folder), True) for folder in reversed(ancestors))
    loaded = {"text": "", "sources": [], "warnings": []}
    used = []  # the project's own files that were read
    for path, project in paths:
        if project and _same_file(path, mine):
            # Your own file, which this workspace holds (or a link of yours leads to):
            # read once, as yours.
            continue
        # Only a missing name means nothing to load; anything else is a notice.
        absent = _absent(path, project)
        if absent is not None:
            if absent.message:
                loaded["warnings"].append(_skipped(absent))
            continue
        try:
            path = check_file(path, project, root)
        except GearFifthError as error:
            loaded["warnings"].append(_skipped(error))
            continue
        header = f"\n--- {path} ---\n"
        remaining = max_bytes - len(loaded["text"].encode())
        budget = remaining - len(header.encode()) - 16
        if budget <= 0:
            # Each file the shared budget leaves out is named, so none goes missing unseen.
            loaded["warnings"].append(
                f"Left out {path}: the instruction budget (limits.instructions_max_bytes = "
                f"{max_bytes}) was used up by the files before it"
            )
            continue
        try:
            text, truncated = read_text(path, budget)
        except GearFifthError as error:
            # An unreadable file is skipped with a notice; it never stops a start.
            loaded["warnings"].append(_skipped(error))
            continue
        loaded["text"] += header + text + (CUT if truncated else "")
        loaded["sources"].append(
            {"path": str(path), "bytes": len(text.encode()), "truncated": truncated}
        )
        if project:
            used.append(path)
    top = {_preferred(root).resolve()} if _preferred(root).is_file() else set()
    used = [path.name for path in used if path in top]
    _PROJECT_FILE[(str(root), str(Path(home or Path.home())))] = used[0] if used else ""
    return loaded


def _same_file(path: Path, mine: Path) -> bool:
    """Whether a project's instruction file is the user's own ``mine``. A project
    file that is a link is not: it is skipped with its notice."""
    try:
        return not path.is_symlink() and os.path.samefile(path, mine)
    except OSError:
        return False


def _skipped(error: GearFifthError) -> str:
    if error.message.startswith("Skipped"):
        return error.message
    return f"Skipped instruction file: {error.message}"


def load_folder_instructions(
    workspace: Path,
    directory: Path,
    max_bytes: int = 32 * 1024,
    skipped: list[str] | None = None,
) -> tuple[dict, str] | None:
    """A subfolder's instructions, cut with a marker at ``max_bytes``.

    A file that cannot be used (unreadable, or a link) is skipped: it never fails or
    holds back the action that reached its folder. ``skipped`` gets the line that
    names it and says why, as for the files read at the start.
    """
    root, directory = _directories(workspace, directory)
    path = _preferred(directory)
    absent = _absent(path, True)
    try:
        if absent is not None:
            if not absent.message:
                return None
            raise absent
        path = check_file(path, True, root)
        text, truncated = read_text(path, max(0, max_bytes - len(CUT)))
    except GearFifthError as error:
        # Nothing the model could follow: skipped, so that it does not hold back the
        # action that reached this folder as new instructions would.
        if skipped is not None:
            skipped.append(_skipped(error))
        return None
    source = {"path": str(path), "bytes": len(text.encode()), "truncated": truncated}
    return source, text + (CUT if truncated else "")
