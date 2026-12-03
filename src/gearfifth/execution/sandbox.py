"""Shared sandbox parts: scratch ownership, toolchains, caches and refusal notes.

The toolchain rule, the same on macOS and Linux:

- Commands may read and run installed toolchains, never change them. Outside the
  workspace that means the system and Homebrew folders, the well-known folders
  where toolchain managers install under the home folder (``HOME_TOOLCHAINS``),
  the folders that a toolchain's own variable names when ``[shell] pass_env``
  passes it to commands, and the folders listed in ``[sandbox] toolchains`` in
  the user's configuration. Nothing else in the home folder opens.
- Files whose names hold credentials stay closed inside those folders too: the
  protected names of ``sandbox_protected``, such as a registry token in
  ``etc/npmrc`` or ``.cargo/credentials.toml`` next to the binaries.
- Caches go to one folder per workspace that Gear Fifth makes in the user's cache
  folder and points each toolchain at through its documented variable
  (``CACHE_VARIABLES``). It is never a cache that commands outside the sandbox
  use: a sandboxed command could leave a changed build result or package there,
  and a later command outside the sandbox would run it.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import re
import shutil
import stat
import tempfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from ..protocol import GearFifthError
from .storage import create_private_directories, lock_file

# Each command's own temporary folder (TMPDIR, and HOME on Linux) inside the scratch root.
COMMAND_FOLDER = "cmd-"

# Where toolchain managers install, relative to the home folder. Each opens for
# reading and running when it exists.
HOME_TOOLCHAINS = (
    # uv's Pythons and tools, and the folder for the commands of uv and pipx
    ".local/share/uv/python",
    ".local/share/uv/tools",
    ".local/bin",
    ".local/pipx",
    ".local/share/pipx",
    ".pyenv",
    "miniconda3",
    "miniforge3",
    "anaconda3",
    "mambaforge",
    "micromamba",
    "opt/anaconda3",
    "opt/miniconda3",
    ".rustup",
    ".cargo",
    # Go's installed commands, its module cache and the Go versions of golang.org/dl
    "go/bin",
    "go/pkg/mod",
    "sdk",
    ".nvm",
    ".volta",
    ".fnm",
    ".local/share/fnm",
    "Library/Application Support/fnm",
    ".bun",
    ".deno",
    "Library/pnpm",
    ".local/share/pnpm",
    ".cache/node/corepack",
    ".sdkman/candidates",
    ".asdf",
    ".local/share/mise",
    "Library/Java/JavaVirtualMachines",
    ".jdks",
    ".rbenv",
    ".rubies",
    ".gem",
    "Library/Developer/Toolchains",
    ".ghcup",
    ".elan",
    ".dotnet",
)

# A toolchain's documented variable that moves its folder. Commands use one only
# when it reaches them through [shell] pass_env; the folder it names (or the
# subfolders listed) then opens like the default one.
TOOLCHAIN_VARIABLES = {
    "CARGO_HOME": ("",),
    "RUSTUP_HOME": ("",),
    "GOROOT": ("",),
    "GOPATH": ("bin", "pkg/mod"),
    "GOMODCACHE": ("",),
    "UV_PYTHON_INSTALL_DIR": ("",),
    "UV_TOOL_DIR": ("",),
    "UV_TOOL_BIN_DIR": ("",),
    "PYENV_ROOT": ("",),
    "PIPX_HOME": ("",),
    "PIPX_BIN_DIR": ("",),
    "NVM_DIR": ("",),
    "VOLTA_HOME": ("",),
    "FNM_DIR": ("",),
    "BUN_INSTALL": ("",),
    "DENO_INSTALL": ("",),
    "PNPM_HOME": ("",),
    "SDKMAN_DIR": ("candidates",),
    "ASDF_DATA_DIR": ("",),
    "MISE_DATA_DIR": ("",),
    "JAVA_HOME": ("",),
}

# On Linux, HOME inside the sandbox is the command's own folder, so a toolchain at
# its default place under the real home folder is named by its variable instead,
# when the command does not have that variable already.
LINUX_HOME_VARIABLES = {
    "RUSTUP_HOME": ".rustup",
    "CARGO_HOME": ".cargo",
    "GOMODCACHE": "go/pkg/mod",
    "UV_PYTHON_INSTALL_DIR": ".local/share/uv/python",
    "UV_TOOL_DIR": ".local/share/uv/tools",
    "PYENV_ROOT": ".pyenv",
    "NVM_DIR": ".nvm",
    "VOLTA_HOME": ".volta",
    "BUN_INSTALL": ".bun",
    "ASDF_DATA_DIR": ".asdf",
    "MISE_DATA_DIR": ".local/share/mise",
}

# The parts of a Homebrew prefix that hold programs and libraries; its other
# configuration in etc stays closed.
HOMEBREW_FOLDERS = (
    "bin",
    "sbin",
    "lib",
    "libexec",
    "share",
    "opt",
    "Cellar",
    "Frameworks",
    # Homebrew's OpenSSL reads its configuration and certificates at startup;
    # Node and Python built on it fail without them.
    "etc/openssl@3",
    "etc/ca-certificates",
)

# Machine-wide toolchain folders outside the system roots of each backend.
NIX_FOLDERS = ("/nix/store", "/nix/var/nix/profiles", "/run/current-system")

# Variables that point each toolchain's cache into the workspace's cache folder,
# with the subfolder each one gets.
CACHE_VARIABLES = (
    ("XDG_CACHE_HOME", "xdg"),
    ("UV_CACHE_DIR", "uv"),
    ("PIP_CACHE_DIR", "pip"),
    ("npm_config_cache", "npm"),
    ("YARN_CACHE_FOLDER", "yarn"),
    ("GOCACHE", "go-build"),
)
# The Linux sandbox cannot create files in the workspace, so Cargo builds and
# Python's compiled files go to the cache folder there too.
LINUX_CACHE_VARIABLES = (
    ("CARGO_TARGET_DIR", "cargo-target"),
    ("PYTHONPYCACHEPREFIX", "pycache"),
    ("RUFF_CACHE_DIR", "ruff"),
    ("MYPY_CACHE_DIR", "mypy"),
)

# With the network on, package downloads go to the cache folder too, each through the
# variable that moves where its tool keeps them. GOMODCACHE is Go's module cache;
# GOPATH is needed as well, because Go keeps its checksum database's state in
# GOPATH/pkg/sumdb (GOPATH also names where go install puts programs when GOBIN is
# not set). CARGO_HOME holds Cargo's registry and Git checkouts; it also names where
# Cargo reads its settings and saved tokens, which stay closed in the sandbox anyway,
# and where cargo install puts programs. Without the network nothing is downloaded,
# and commands read the toolchains' own module caches as before.
DOWNLOAD_VARIABLES = (
    ("GOPATH", "go"),
    ("GOMODCACHE", "go/pkg/mod"),
    ("CARGO_HOME", "cargo"),
)

# Names that hold credentials or settings with tokens, closed to sandboxed
# commands at every depth: the file tools' protected names, and these.
SANDBOX_NAMES = {".config", "credentials", "credentials.toml", "pip.conf", "pip.ini"}
SANDBOX_PAIRS = {
    (".cargo", "config"),
    (".cargo", "config.toml"),
    # npm's global configuration in a Node installation, where npm keeps tokens
    ("etc", "npmrc"),
}
# In a Cargo home, wherever it is: its configuration and the tokens Cargo saves.
CARGO_HIDDEN = ("config", "config.toml", "credentials", "credentials.toml")


class Scratch:
    def __init__(self):
        self.root = Path(tempfile.mkdtemp(prefix="gearfifth-sandbox-")).resolve(strict=True)
        os.chmod(self.root, 0o700)
        self.work = self.root / "work"
        self.work.mkdir(mode=0o700)
        self.lease = lock_file(self.root / "lease", shared=True)
        self.fd = self.lease.__enter__()
        self.closed = False

    def close(self) -> None:
        if not self.closed:
            self.lease.__exit__(None, None, None)
            self.closed = True
            cleanup_scratch(self.root)


def cleanup_scratch(root: Path) -> None:
    try:
        with lock_file(root / "lease"):
            shutil.rmtree(root)
    except (OSError, GearFifthError):
        # A detached supervisor still owns this scratch directory, or removed it.
        pass


def in_use(anchor: Path) -> bool:
    """Whether a process still holds a job's anchor. Its supervisor gives the command
    the anchor's open file with a shared lock on it, which every process that
    inherits it keeps until it closes it or ends; a lock taken alone here fails while
    one does. Callers look one at a time (jobs.JobStore._recovering, or the job's
    supervisor, which alone holds the job then)."""
    try:
        fd = os.open(anchor, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def command_folder(root: Path) -> Path:
    """Make a private temporary folder for one command run inside a scratch root.

    The command gets it as TMPDIR (and on Linux as HOME) and nothing else of the
    scratch root, so no other command or job of the session sees what it leaves
    there. ``remove_command_folder`` removes it when the command ends.
    """
    return Path(tempfile.mkdtemp(prefix=COMMAND_FOLDER, dir=root)).resolve(strict=True)


def remove_command_folder(folder: str | os.PathLike | None) -> None:
    """Remove a command's temporary folder; leave anything that is not one alone."""
    if not folder:
        return
    path = Path(folder)
    if not (
        path.is_absolute()
        and path.name.startswith(COMMAND_FOLDER)
        and path.parent.name.startswith("gearfifth-sandbox-")
    ):
        return
    try:
        info = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid():
        return
    shutil.rmtree(path, ignore_errors=True)
    if os.path.lexists(path):
        # Some tools leave folders without write permission, such as Go's module
        # cache under HOME; open them up, without following links, and try again.
        _open_folders(path)
        shutil.rmtree(path, ignore_errors=True)


def public_bundle(parts: Iterable[str]) -> bool:
    """Whether a path, given as its parts, is the certificate bundle that certifi ships.

    Python's requests and pip read it for their trust store. Its name ends in .pem,
    which is otherwise protected; with the network on, sandboxed commands may read it.
    """
    return tuple(str(part) for part in parts)[-2:] == ("certifi", "cacert.pem")


def sandbox_protected(parts: Iterable[str]) -> bool:
    """Whether a path, given as its parts, is closed to sandboxed commands by name.

    These are the file tools' protected names, ``SANDBOX_NAMES`` and
    ``SANDBOX_PAIRS``, compared without case, as the macOS profile compares them.
    """
    from ..policy import fold, protected_component

    parts = [str(part) for part in parts]
    folded = [fold(part) for part in parts]
    return any(
        protected_component(part)
        or name in SANDBOX_NAMES
        or name.startswith((".env", "id_rsa", "id_dsa", "id_ecdsa", "id_ed25519"))
        for part, name in zip(parts, folded)
    ) or any(pair in SANDBOX_PAIRS for pair in zip(folded, folded[1:]))


def _unsafe_folder(path: Path, home: Path) -> str | None:
    """Why a folder cannot open as a toolchain folder, or None when it can."""
    if path == Path(path.anchor):
        return "it is the root folder"
    if home == path or home.is_relative_to(path):
        return "it holds your home folder"
    if sandbox_protected(path.parts[1:]):
        return "it has a protected name, which stays closed"
    return None


@dataclass(frozen=True)
class Toolchain:
    """A folder that sandboxed commands may read and run, and never change."""

    path: Path
    cargo: bool = False  # a Cargo home: its configuration and saved tokens stay closed
    sources: bool = False  # downloaded package sources, such as Go's module cache
    # Where commands name it, when a link leads there: Linux shows it at both.
    place: Path | None = None


def configured_toolchains(home: Path | None = None) -> tuple[Path, ...]:
    """The folders of ``[sandbox] toolchains`` in the user's configuration.

    Only the user's own configuration file can list them; a project's cannot.
    """
    from ..config import sandbox_toolchains

    home = Path(home or Path.home())
    return tuple(
        home / entry[2:] if entry.startswith("~/") else Path(entry)
        for entry in sandbox_toolchains(home)
    )


def toolchains(
    env: Mapping[str, str], home: Path, configured: Iterable[Path] = ()
) -> list[Toolchain]:
    """The toolchain folders open to one command, resolved, without duplicates.

    ``env`` is the command's environment: a toolchain variable counts only when
    the command receives it. A configured folder that cannot open is an error;
    a default or variable one is left out.
    """
    found: dict[Path, Toolchain] = {}

    def add(
        path: Path, cargo: bool = False, sources: bool = False, *, source: str | None = None
    ) -> None:
        try:
            resolved = path.resolve(strict=True)
        except (OSError, RuntimeError):
            return
        if not resolved.is_dir():
            return
        reason = _unsafe_folder(resolved, home)
        if reason is not None:
            if source is not None:
                raise GearFifthError(
                    "isolation_unavailable",
                    f"[sandbox] toolchains in your configuration lists {source}, which cannot "
                    f"open in the sandbox: {reason}. Remove it from ~/.gearfifth/config.toml",
                )
            return
        known = found.get(resolved, Toolchain(resolved, place=Path(os.path.abspath(path))))
        found[resolved] = Toolchain(
            resolved, cargo or known.cargo, sources or known.sources, known.place
        )

    for name in HOME_TOOLCHAINS:
        add(home / name, cargo=name == ".cargo", sources=name == "go/pkg/mod")
    for name, subfolders in TOOLCHAIN_VARIABLES.items():
        values = (env.get(name) or "").split(os.pathsep) if name == "GOPATH" else [env.get(name)]
        for value in values:
            if value and os.path.isabs(value):
                for sub in subfolders:
                    add(
                        Path(value) / sub if sub else Path(value),
                        cargo=name == "CARGO_HOME",
                        sources=name == "GOMODCACHE" or sub == "pkg/mod",
                    )
    for path in configured:
        add(path, source=str(path))
    return list(found.values())


def linux_toolchain_variables(env: Mapping[str, str], home: Path) -> dict[str, str]:
    """Variables that name toolchains at their default places, for HOME inside Linux's sandbox."""
    result = {}
    for name, relative in LINUX_HOME_VARIABLES.items():
        path = home / relative
        if name not in env and path.is_dir():
            result[name] = str(path)
    return result


def cache_base(home: Path, *, linux: bool) -> Path:
    """The folder that holds the sandbox's caches of every workspace."""
    if linux:
        xdg = os.environ.get("XDG_CACHE_HOME", "")
        base = Path(xdg) if os.path.isabs(xdg) else home / ".cache"
    else:
        base = home / "Library" / "Caches"
    return base / "gearfifth" / "sandbox"


def cache_folder(workspace: Path, home: Path, *, linux: bool) -> Path:
    """Where sandboxed commands in workspace keep their caches between commands and sessions.

    One folder per workspace, in the user's cache folder, apart from the caches of
    commands that run outside the sandbox.
    """
    digest = hashlib.sha256(os.fsencode(workspace)).hexdigest()[:16]
    # The hash comes first, so the folder's name is never a protected one.
    name = re.sub(r"[^A-Za-z0-9_-]+", "-", workspace.name)[:40].strip("-")
    return cache_base(home, linux=linux) / (f"{digest}-{name}" if name else digest)


def make_cache(workspace: Path, home: Path, fallback: Path, *, linux: bool) -> Path:
    """Make the workspace's cache folder, private to this user, and return it resolved.

    When the cache folder cannot be made or is not this user's own folder, the
    caches live in ``fallback`` (the session's scratch folder) and last one session.
    """
    folder = cache_folder(workspace, home, linux=linux)
    try:
        create_private_directories(folder)
        info = os.lstat(folder)
        resolved = folder.resolve(strict=True)
        if (
            stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.getuid()
            and not workspace.is_relative_to(resolved)
        ):
            if info.st_mode & 0o077:
                os.chmod(folder, 0o700)
            return resolved
    except OSError:
        pass
    fallback.mkdir(mode=0o700, exist_ok=True)
    return fallback.resolve(strict=True)


def cache_environment(cache: Path, *, linux: bool) -> dict[str, str]:
    """The variables that point each toolchain's cache into cache."""
    pairs = (*CACHE_VARIABLES, *(LINUX_CACHE_VARIABLES if linux else ()))
    return {name: str(cache / folder) for name, folder in pairs}


def download_environment(cache: Path, *, network: bool) -> dict[str, str]:
    """The variables that point package downloads into cache, with the network on."""
    if not network:
        return {}
    return {name: str(cache / folder) for name, folder in DOWNLOAD_VARIABLES}


# Errors that mean a command could not reach the network: of the system's name lookup,
# curl and Git, pip and uv, Cargo, Go and npm.
NETWORK_ERRORS = re.compile(
    r"could(?: not|n't) resolve (?:host|proxy)|nodename nor servname|name or service not known|"
    r"temporary failure in name resolution|\bENOTFOUND\b|\bEAI_AGAIN\b|no such host|"
    r"failed to lookup address|dns error|network is unreachable|\bENETUNREACH\b|"
    r"failed to establish a new connection|name resolution|getaddrinfo|"
    r"connect(?:ion)?(?: to [^\n]*)?: operation not permitted|couldn't connect to server|"
    r"error sending request for url|^npm (?:error|ERR!) network ",
    re.IGNORECASE | re.MULTILINE,
)
# A line that reports a refused file access, on each backend.
MAC_DENIED = re.compile(r"operation not permitted|sandbox blocked|\bEPERM\b", re.IGNORECASE)
LINUX_DENIED = re.compile(
    r"operation not permitted|permission denied|read-only file system|\bEROFS\b|\bEPERM\b|"
    r"\bEACCES\b|no such file or directory|\bENOENT\b|not found",
    re.IGNORECASE,
)
_REPORTER = re.compile(r"^\s*/[^\s:]+:(?: line \d+:| \d+:)?")
_PATH = re.compile(r"""['"`]((?:~|/)[^'"`\n]+)['"`]|((?:~|/)[^\s'"`:,;()<>\[\]{}]+)""")


@dataclass(frozen=True)
class Scope:
    """What a sandbox lets commands reach, for explaining what it refused."""

    workspace: Path
    readable: tuple[Path, ...]
    writable: tuple[Path, ...]
    network: bool
    linux: bool
    home: Path
    cwd: Path | None = None  # the command's folder, for the relative paths it prints
    code: str = ""  # the command's text


def command_note(outcome: Mapping, scope: Scope, command: Mapping, context=None) -> str:
    """refusal_note for a prepared command, with its folder and text."""
    cwd = command.get("cwd")
    return refusal_note(
        outcome,
        replace(
            scope,
            cwd=Path(cwd) if cwd else None,
            code=" ".join(str(arg) for arg in command.get("args") or ()),
        ),
        context,
    )


def refusal_note(outcome: Mapping, scope: Scope, context=None) -> str:
    """One or two lines saying what the sandbox refused a failed command, and what to do.

    Empty when the command was stopped, or its output shows no refusal. Without a
    network, an output that shows a network error is explained also when the command
    ended with 0, as a pipe such as ``| tail`` makes it; refused files only when it
    failed. Paths count only on a line that reports a refused access, or the line
    after a path that such a line follows, so a failing test's traceback adds nothing.
    """
    if outcome.get("cancelled") or outcome.get("timed_out"):
        return ""
    # A program the loader cannot start ends by a signal (SIGABRT), without an exit code.
    failed = outcome.get("exit_code") not in (0, None) or outcome.get("signal") is not None
    text = (outcome.get("stderr") or "")[-16384:] + "\n" + (outcome.get("stdout") or "")[-4096:]
    notes: list[str] = []
    if not scope.network and NETWORK_ERRORS.search(text):
        notes.append(
            "Sandbox: commands here have no network, so this one could not connect. "
            + _leave(context, network=True)
        )
    if not failed:
        return "\n".join(f"[{note}]" for note in notes)
    denied = LINUX_DENIED if scope.linux else MAC_DENIED
    lines = text.splitlines()
    candidates: list[tuple[str, str]] = []
    for index, line in enumerate(lines):
        if denied.search(line):
            for nearby in (line, *reversed(lines[max(0, index - 3) : index])):
                # Not the program that reports, as in "/bin/sh: line 1: ...".
                nearby = _REPORTER.sub("", nearby)
                found = [a or b for a, b in _PATH.findall(nearby)]
                found += [name for name in _NAMED.findall(nearby) if name[0] not in "/~"]
                if found:
                    candidates.extend((path, line) for path in found)
                    break
    seen = set()
    for candidate, line in candidates[:32]:
        note = _path_note(candidate.rstrip(".)"), line, scope, context)
        if note and note not in seen:
            seen.add(note)
            notes.append(note)
        if len(notes) >= 2:
            break
    if not seen and _NO_GIT.search(text) and _has_git(scope.workspace):
        # Git says so when it cannot open .git, without naming it.
        notes.append(_GIT + _leave(context))
    elif not seen and scope.linux and _CREATE.search(text):
        notes.append(_LINUX_CREATE + _leave(context))
    elif not seen and scope.linux and _MISSING.search(text) and (folder := _dependencies(scope)):
        # Installed packages that the Linux view leaves out, as an error without a path.
        notes.append(f"Sandbox: {folder} {_LINUX_HIDDEN}" + _leave(context))
    return "\n".join(f"[{note}]" for note in notes[:2])


_NO_GIT = re.compile(r"not a git repository", re.IGNORECASE)
# The path a tool names before the error, as in "cat: .env: Operation not permitted".
_NAMED = re.compile(
    r"([^\s:'\"`]+): (?:operation not permitted|read-only file system|no such file or "
    r"directory|permission denied|not found)",
    re.IGNORECASE,
)
# Errors of a program or package that is not there.
_MISSING = re.compile(
    r"no module named|modulenotfounderror|cannot find module|module_not_found|"
    r"could not determine executable|missing packages|not found|no such file or directory",
    re.IGNORECASE,
)
# Folders of installed packages, with the tools that use them. The Linux view leaves
# them out: Git ignores them, and they hold links.
DEPENDENCY_FOLDERS = {
    "node_modules": ("node", "npm", "npx", "yarn", "pnpm", "bun", "tsc", "jest", "vitest"),
    ".venv": ("python", "pytest", "uv", "poetry", "pip", "tox", "nox", "ruff", "mypy"),
    "venv": ("python", "pytest", "pip", "tox", "nox", "ruff", "mypy"),
}


def _dependencies(scope: Scope) -> str | None:
    """A folder of installed packages that the failed command likely needed, if any."""
    words = set(re.findall(r"[\w.-]+", scope.code))
    folder = scope.cwd if scope.cwd and scope.cwd.is_relative_to(scope.workspace) else None
    for name, tools in DEPENDENCY_FOLDERS.items():
        used = name in scope.code or any(
            word == tool or word.startswith(tool + ".") or word.endswith("/" + tool)
            for word in words
            for tool in tools
        )
        if not used:
            continue
        for parent in (folder, *(folder.parents if folder else ())):
            if parent is None or not parent.is_relative_to(scope.workspace):
                break
            if (parent / name).is_dir():
                return str((parent / name).relative_to(scope.workspace))
    return None


_CREATE = re.compile(r"read-only file system|\bEROFS\b", re.IGNORECASE)
_WRITE = re.compile(
    r"operation not permitted|permission denied|read-only file system|\bEROFS\b|\bEPERM\b|"
    r"\bEACCES\b",
    re.IGNORECASE,
)
_LINUX_CREATE = (
    "Sandbox: on Linux, commands here cannot create, rename or delete files in this "
    "folder; they can only change files that already exist. Send new files to $TMPDIR. "
)
_LINUX_HIDDEN = (
    "is not in the Linux sandbox's view of this folder, which shows only files that Git "
    "does not ignore, without links. "
)
_GIT = (
    "Sandbox: Git cannot run here, because the folder's .git and Git's settings stay "
    "closed to commands in the sandbox: they can hold credentials, and Git's hooks run "
    "later outside the sandbox. "
)


def _has_git(folder: Path) -> bool:
    return any(os.path.lexists(parent / ".git") for parent in (folder, *folder.parents))


def _shown(path: Path, real: Path, home: Path) -> str:
    """The path as the output printed it, with ~ for the home folder."""
    for candidate in (path, real):
        if candidate.is_relative_to(home):
            return "~/" + str(candidate.relative_to(home))
    return str(path)


def _path_note(text: str, line: str, scope: Scope, context) -> str | None:
    if text.startswith("~/"):
        path = scope.home / text[2:]
    elif text.startswith("/"):
        path = Path(text)
    else:
        path = (scope.cwd or scope.workspace) / text
    path = Path(os.path.normpath(path))
    # The nearest folder or file that exists on this computer, as the kernel names it.
    existing = path
    while not os.path.lexists(existing) and existing != existing.parent:
        existing = existing.parent
    try:
        real = Path(os.path.realpath(existing))
    except (OSError, ValueError):
        return None
    if real == Path(real.anchor):
        return None
    leave = _leave(context)
    if real.is_relative_to(scope.workspace):
        inside = real.relative_to(scope.workspace)
        if any(part.lower() == ".git" for part in inside.parts) or "gitconfig" in text:
            return _GIT + leave
        if sandbox_protected(inside.parts):
            return (
                f"Sandbox: {inside} stays closed to commands here, because files with that "
                "name can hold credentials. " + leave
            )
        if scope.workspace not in scope.writable:
            return "Sandbox: commands here cannot change files in this folder. " + leave
        if scope.linux and _CREATE.search(line):
            return _LINUX_CREATE + leave
        if scope.linux and existing == path:
            return f"Sandbox: {inside} {_LINUX_HIDDEN}" + leave
        return None
    shown = _shown(path, real, scope.home)
    if path.name in {"gitconfig", ".gitconfig"} or "/git/config" in text:
        return _GIT + leave
    if sandbox_protected(real.parts[1:]):
        return (
            f"Sandbox: {shown} stays closed to commands here, because files with that name "
            "can hold credentials or tokens. " + leave
        )
    if any(real.is_relative_to(root) for root in scope.writable):
        return None
    # On Linux, a path that is missing in the sandbox is reported as not found; it
    # is a refusal only when it exists on this computer.
    missing = scope.linux and not _WRITE.search(line)
    if any(real.is_relative_to(root) for root in scope.readable):
        if missing:
            return None
        return (
            f"Sandbox: commands here cannot change {shown}; they change files only in this "
            "folder, their temporary folder and the sandbox's cache, and toolchains stay as "
            "they are. " + leave
        )
    if missing and existing != path:
        return None
    return (
        f"Sandbox: commands here cannot open {shown}. Outside this folder they read only "
        "system programs and known toolchains. If it belongs to a toolchain, add the "
        "toolchain's folder to [sandbox] toolchains in ~/.gearfifth/config.toml; otherwise "
        + _lower(leave)
    )


def _lower(text: str) -> str:
    return text[:1].lower() + text[1:]


def way_out(context, *, network: bool = False) -> str:
    """How to run a command outside the sandbox, as the notes here say it."""
    return _leave(context, network=network)


def _leave(context, *, network: bool = False) -> str:
    """How to run the command outside the sandbox, as the web and MCP refusals say it."""
    from ..mcp import _context, configured_sandbox

    after_ask = _context(context, "isolation_after_ask") if context is not None else None
    if isinstance(after_ask, dict) and (
        after_ask.get("kind") == "host" or (network and after_ask.get("network") is True)
    ):
        return "Switch to Ask or Auto (Shift-Tab, /ask or /auto) to run it on this computer."
    config = _context(context, "config") if context is not None else None
    options = configured_sandbox(config, network=network)
    if options is not None:
        return (
            "Your configuration runs commands in the OS sandbox ([isolation]); "
            f"a session started with {options} can run it."
        )
    return "A session started without --sandbox can run it."


def _open_folders(path: Path) -> None:
    folders = [str(path)]
    while folders:
        folder = folders.pop()
        try:
            if not stat.S_ISDIR(os.lstat(folder).st_mode):
                continue
            try:
                os.chmod(folder, 0o700, follow_symlinks=False)
            except NotImplementedError:
                os.chmod(folder, 0o700)  # checked above to be a folder, not a link
            with os.scandir(folder) as entries:
                folders.extend(
                    entry.path for entry in entries if entry.is_dir(follow_symlinks=False)
                )
        except (OSError, NotImplementedError):
            continue
