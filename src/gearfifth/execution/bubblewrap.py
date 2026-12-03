"""Linux namespaces with a filtered, descriptor-pinned workspace view.

Directories are immutable. workspace_write permits in-place writes to existing
regular files; new files belong in scratch or go through Gear Fifth's file tools.
There is deliberately no whole-workspace bind followed by a racy denylist scan.
"""

from __future__ import annotations

import copy
import fcntl
import os
import platform
import re
import resource
import stat
import subprocess
import sys
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path

from ..protocol import GearFifthError
from .sandbox import (
    CARGO_HIDDEN,
    HOMEBREW_FOLDERS,
    NIX_FOLDERS,
    Scope,
    Scratch,
    cache_environment,
    command_folder,
    command_note,
    configured_toolchains,
    download_environment,
    linux_toolchain_variables,
    make_cache,
    public_bundle,
    remove_command_folder,
    sandbox_protected,
    toolchains,
)
from .storage import create_private_directories

MAX_ENTRIES = 12_000
MAX_FILES = 4096
MAX_ARGUMENT_BYTES = 2 * 1024 * 1024
SYSTEM_ROOTS = ("/usr", "/bin", "/sbin", "/lib", "/lib64")
# Homebrew on Linux, and Nix: machine-wide toolchains outside the system roots.
MACHINE_TOOLCHAINS = (
    *("/home/linuxbrew/.linuxbrew/" + name for name in HOMEBREW_FOLDERS),
    *NIX_FOLDERS,
)
# Inside a toolchain folder, Gear Fifth looks for files with protected names in the
# toolchain's own folders, not in these, which hold libraries, documentation and
# downloaded package sources; that look stops after this many entries in a folder.
TOOLCHAIN_LOOK_SKIPS = frozenset(
    {"lib", "lib64", "share", "include", "src", "doc", "docs", "man", "node_modules"}
    | {"site-packages", "dist-packages", "registry", "git", "pkg", "cache", ".cache"}
    | {"store", "gems", "pkgs", "sdk", "packs", "shared"}
)
TOOLCHAIN_LOOK_DEPTH = 6
TOOLCHAIN_LOOK_ENTRIES = 5000
SYSTEM_FILES = (
    "/etc/ld.so.cache",
    "/etc/ld.so.conf",
    "/etc/nsswitch.conf",
    "/etc/resolv.conf",
    "/etc/hosts",
    "/etc/ssl/certs",
    "/etc/ssl/openssl.cnf",
)
# Public certificate bundles that TLS clients read, shown read-only and only with the
# network on, each as what its link names: OpenSSL's default file (Alpine, Arch),
# openSUSE's bundle and its folder, Fedora's and RHEL's, and Arch's extracted bundles.
# Debian and Ubuntu keep theirs in /etc/ssl/certs (SYSTEM_FILES), whose links lead
# into /usr; Homebrew on Linux keeps its own in folders mounted with its programs.
CERTIFICATE_PATHS = (
    "/etc/ssl/cert.pem",
    "/etc/ssl/ca-bundle.pem",
    "/etc/pki/tls/cert.pem",
    "/etc/pki/tls/certs",
    "/etc/pki/ca-trust/extracted",
    "/etc/ca-certificates/extracted",
    "/var/lib/ca-certificates",
)


def certificate_binds(root: Path = Path("/")) -> list[str]:
    """bubblewrap arguments that show the certificate bundles below ``root`` read-only."""
    args = []
    for value in CERTIFICATE_PATHS:
        try:
            source = (root / value.lstrip("/")).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        args.extend(("--ro-bind", str(source), value))
    return args


def _unavailable(message: str) -> GearFifthError:
    return GearFifthError("isolation_unavailable", message)


# Linux interface numbers that Python leaves out when it was built against older C
# headers, as some standalone builds are (uv installs such builds). A published
# kernel interface number never changes. From the kernel's user-space headers:
# include/uapi/linux/fcntl.h: F_ADD_SEALS and F_GET_SEALS are F_LINUX_SPECIFIC_BASE
# (1024) + 9 and + 10; F_SEAL_SEAL 0x1, F_SEAL_SHRINK 0x2, F_SEAL_GROW 0x4 and
# F_SEAL_WRITE 0x8 (Linux 3.17); the same on every architecture.
# include/uapi/linux/memfd.h: MFD_CLOEXEC 0x1, MFD_ALLOW_SEALING 0x2.
# include/uapi/asm-generic/fcntl.h: O_PATH 010000000 (Linux 2.6.39); alpha, parisc
# and sparc define it otherwise, so the number is used only on these machines.
KERNEL_NUMBERS = {
    "F_ADD_SEALS": 1024 + 9,
    "F_GET_SEALS": 1024 + 10,
    "F_SEAL_SEAL": 0x1,
    "F_SEAL_SHRINK": 0x2,
    "F_SEAL_GROW": 0x4,
    "F_SEAL_WRITE": 0x8,
    "MFD_CLOEXEC": 0x1,
    "MFD_ALLOW_SEALING": 0x2,
}
GENERIC_O_PATH = 0o10000000
GENERIC_MACHINES = frozenset(
    {
        "x86_64",
        "amd64",
        "i386",
        "i486",
        "i586",
        "i686",
        "aarch64",
        "arm64",
        "armv6l",
        "armv7l",
        "armv8l",
        "riscv64",
        "ppc64",
        "ppc64le",
        "s390x",
        "loongarch64",
    }
)
REINSTALL = (
    "Reinstall Gear Fifth with a Python that has it, such as the system's python3 3.12 "
    "or newer: uv tool install --reinstall --python /usr/bin/python3 "
    "git+https://github.com/Vineet829/gearfifth"
)


def _lacks(what: str) -> GearFifthError:
    version = platform.python_version()
    return _unavailable(
        f"The Linux sandbox cannot run on this Python {version}: it lacks {what}. {REINSTALL}"
    )


@dataclass(frozen=True)
class Interface:
    """The Linux calls and numbers the sandbox relies on, from Python or the kernel."""

    o_path: int
    memfd_create: Callable[[str, int], int]
    memfd_flags: int
    add_seals: int
    get_seals: int
    seals: int
    sources: dict


def _number(module, name: str, sources: dict) -> int:
    value = getattr(module, name, None)
    sources[name] = "python" if value is not None else "kernel number"
    return value if value is not None else KERNEL_NUMBERS[name]


def _libc_memfd_create():
    """The C library's memfd_create (glibc 2.27, musl 1.1.20), when Python has none."""
    try:
        import ctypes

        function = ctypes.CDLL(None, use_errno=True).memfd_create
    except (ImportError, OSError, AttributeError):
        return None
    function.argtypes = [ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int

    def create(name: str, flags: int) -> int:
        fd = function(os.fsencode(name), flags)
        if fd < 0:
            number = ctypes.get_errno()
            raise OSError(number, os.strerror(number))
        return fd

    return create


def _means_o_path(flag: int) -> bool:
    """Whether the kernel reports flag back as the flag of a path-only descriptor."""
    try:
        fd = os.open("/", flag | os.O_DIRECTORY)
    except OSError:
        return False
    try:
        return bool(fcntl.fcntl(fd, fcntl.F_GETFL) & flag)
    except OSError:
        return False
    finally:
        os.close(fd)


def linux_interface() -> Interface:
    """What this Python offers of the Linux interface the sandbox needs.

    A constant that the build left out is taken from the kernel's headers; a call
    without a stand-in, or a number that differs on this machine, refuses the
    sandbox with a line saying what to do. Never a Python error.
    """
    sources: dict = {}
    o_path = getattr(os, "O_PATH", None)
    sources["O_PATH"] = "python"
    if o_path is None:
        if platform.machine().lower() not in GENERIC_MACHINES:
            raise _lacks("os.O_PATH")
        o_path, sources["O_PATH"] = GENERIC_O_PATH, "kernel number"
        if sys.platform == "linux" and not _means_o_path(o_path):
            raise _lacks("os.O_PATH")
    create = getattr(os, "memfd_create", None)
    sources["memfd_create"] = "python"
    if create is None:
        create, sources["memfd_create"] = _libc_memfd_create(), "C library"
    if create is None:
        raise _lacks("memfd_create, in Python and in its C library")
    flags = _number(os, "MFD_CLOEXEC", sources) | _number(os, "MFD_ALLOW_SEALING", sources)
    seals = 0
    for name in ("F_SEAL_WRITE", "F_SEAL_GROW", "F_SEAL_SHRINK", "F_SEAL_SEAL"):
        seals |= _number(fcntl, name, sources)
    return Interface(
        o_path=o_path,
        memfd_create=create,
        memfd_flags=flags,
        add_seals=_number(fcntl, "F_ADD_SEALS", sources),
        get_seals=_number(fcntl, "F_GET_SEALS", sources),
        seals=seals,
        sources=sources,
    )


def sealed_arguments(payload: bytes, interface: Interface) -> int:
    """A sealed memory file holding these bytes, for bubblewrap's --args.

    Once sealed, nothing can change, grow or shrink it, so bubblewrap reads what
    was checked. A seal that does not hold refuses the sandbox.
    """
    try:
        fd = interface.memfd_create("gearfifth-bwrap", interface.memfd_flags)
    except OSError as error:
        raise _unavailable(
            f"The Linux sandbox cannot make a sealed memory file: {error}"
        ) from error
    try:
        view = memoryview(payload)
        while view:
            view = view[os.write(fd, view) :]
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            fcntl.fcntl(fd, interface.add_seals, interface.seals)
            sealed = fcntl.fcntl(fd, interface.get_seals)
        except OSError as error:
            raise _unavailable(
                f"The Linux sandbox cannot seal what it passes to bubblewrap: {error}"
            ) from error
        if sealed & interface.seals != interface.seals:
            raise _unavailable("The Linux sandbox cannot seal what it passes to bubblewrap")
    except BaseException:
        os.close(fd)
        raise
    return fd


def _protected(path: Path) -> bool:
    # Match Seatbelt's stricter shell privacy scope, including public templates.
    return sandbox_protected(path.parts)


def hidden_in_toolchain(root: Path, cargo: bool = False) -> list[tuple[Path, bool]] | None:
    """The files and folders with a protected name in a toolchain folder, each with
    whether it is a folder; None when there are too many entries to look through.

    Links are not followed and not listed: what a link names is hidden, or not,
    by its own name. ``TOOLCHAIN_LOOK_SKIPS`` folders are not entered.
    """
    found: list[tuple[Path, bool]] = []
    if cargo:
        found.extend((root / name, False) for name in CARGO_HIDDEN if (root / name).is_file())
    pending, entries = [(root, 0)], 0
    while pending:
        folder, depth = pending.pop()
        try:
            with os.scandir(folder) as listing:
                for entry in listing:
                    entries += 1
                    if entries > TOOLCHAIN_LOOK_ENTRIES:
                        return None
                    if entry.is_symlink():
                        continue
                    path = Path(entry.path)
                    is_folder = entry.is_dir(follow_symlinks=False)
                    if not is_folder and not entry.is_file(follow_symlinks=False):
                        continue
                    if sandbox_protected(path.relative_to(root.parent).parts):
                        found.append((path, is_folder))
                    elif (
                        is_folder
                        and depth + 1 < TOOLCHAIN_LOOK_DEPTH
                        and entry.name.lower() not in TOOLCHAIN_LOOK_SKIPS
                    ):
                        pending.append((path, depth + 1))
        except OSError:
            continue
    return sorted(set(found))


def _binary() -> Path:
    if sys.platform != "linux":
        raise _unavailable("Linux bubblewrap is unavailable on this platform")
    # Never resolve an executable from an untrusted workspace or PATH entry.
    binary = Path("/usr/bin/bwrap")
    try:
        info = binary.stat()
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != 0
            or info.st_mode & (stat.S_ISUID | stat.S_ISGID | 0o022)
        ):
            raise _unavailable(
                "bubblewrap must be root-owned, non-setuid and not writable by users"
            )
        version = subprocess.run(
            [str(binary), "--version"],
            capture_output=True,
            timeout=2,
            check=True,
            env={"PATH": "/usr/bin:/bin"},
        ).stdout.decode("ascii", errors="replace")
    except (OSError, subprocess.SubprocessError) as error:
        raise _unavailable("Install bubblewrap 0.12.0 or newer at /usr/bin/bwrap") from error
    match = re.fullmatch(r"bubblewrap (\d+)\.(\d+)\.(\d+)\s*", version)
    if not match or tuple(map(int, match.groups())) < (0, 12, 0):
        installed = (
            f"bubblewrap {'.'.join(match.groups())} is installed"
            if match
            else "/usr/bin/bwrap does not say which bubblewrap it is"
        )
        # 0.12.0 has the fix for sandbox paths that the descriptor mounts rely on.
        raise _unavailable(
            f"{installed}, and the Linux sandbox needs bubblewrap 0.12.0 or newer at "
            "/usr/bin/bwrap: install a newer one from your distribution if it has one, "
            "or build it from https://github.com/containers/bubblewrap/releases"
        )
    return binary


class Bubblewrap:
    def __init__(self, workspace: Path, enforcement: dict):
        self.binary = _binary()
        self.interface = linux_interface()
        if enforcement.get("fs") not in {"read_only", "workspace_write"}:
            raise _unavailable("bubblewrap requires scoped filesystem access")
        if not isinstance(enforcement.get("network"), bool):
            raise _unavailable("bubblewrap requires an explicit network setting")
        self.workspace = workspace.resolve(strict=True)
        if (
            self.workspace == Path("/")
            or _protected(self.workspace)
            or any(
                self.workspace.is_relative_to(root)
                for root in (*SYSTEM_ROOTS, "/etc", "/dev", "/proc")
            )
        ):
            raise _unavailable(
                "Choose a regular project directory outside system or protected paths"
            )
        try:
            self.home = Path.home().resolve()
            # Read now, so that a folder that cannot open fails the self-check.
            self.configured = configured_toolchains(self.home)
        except (GearFifthError, RuntimeError) as error:
            raise _unavailable(f"[sandbox] in your configuration: {error}") from error
        self.enforcement = dict(enforcement)
        self._identity = self.workspace.stat()
        self._scratch = Scratch()
        self.scratch_root, self.scratch = self._scratch.root, self._scratch.work
        self.lease_fd = self._scratch.fd
        try:
            self.cache = make_cache(
                self.workspace, self.home, self.scratch_root / "cache", linux=True
            )
            # What a hidden folder or file in a toolchain shows instead: nothing.
            self._empty = self.scratch_root / "empty"
            self._empty.mkdir(mode=0o500)
            self._empty_file = self.scratch_root / "empty-file"
            os.close(os.open(self._empty_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o400))
        except BaseException:
            self._scratch.close()
            raise

    def check(self, command: dict) -> None:
        if self._scratch.closed:
            raise _unavailable("bubblewrap executor is closed")
        try:
            current = self.workspace.stat()
            if (current.st_dev, current.st_ino) != (self._identity.st_dev, self._identity.st_ino):
                raise _unavailable("bubblewrap workspace identity changed")
            if not os.path.lexists(self.cache):
                # Removed while the session runs: make it again, empty.
                create_private_directories(self.cache)
            for path in (self.workspace, self.scratch, self.cache):
                if path.resolve(strict=True) != path or not path.is_dir():
                    raise _unavailable("bubblewrap authority directory changed")
            cwd = Path(command["cwd"])
            if cwd.resolve(strict=True) != cwd or not cwd.is_relative_to(self.workspace):
                raise _unavailable("Command directory moved outside the workspace")
        except OSError as error:
            raise _unavailable(f"Cannot validate bubblewrap directories: {error}") from error

    def prepare(self, command: dict) -> dict:
        self.check(command)
        command = copy.deepcopy(command)
        command["env"].update(TMPDIR=str(self.scratch), HOME=str(self.scratch))
        command["env"].update(cache_environment(self.cache, linux=True))
        network = bool(self.enforcement["network"])
        command["env"].update(download_environment(self.cache, network=network))
        # HOME is the command's own folder, so toolchains at their default places
        # under the real home folder are named by their variables.
        command["env"].update(linux_toolchain_variables(command["env"], self.home))
        return command

    def toolchains(self, env: dict) -> list:
        """The toolchain folders a command with environment env sees, read-only.

        A folder that holds the workspace, lies inside it or overlaps the scratch
        or cache folder is left out: it would show workspace files that the
        filtered view leaves out, or hide that view.
        """
        result = []
        for tool in toolchains(env, self.home, self.configured):
            if any(
                path.is_relative_to(other) or other.is_relative_to(path)
                for path in {tool.path, tool.place or tool.path}
                for other in (self.workspace, self.scratch_root, self.cache)
            ):
                continue
            result.append(tool)
        return result

    def scope(self, env: dict) -> Scope:
        """What commands with environment env may reach, for explaining a refusal."""
        system = [Path(value) for value in (*SYSTEM_ROOTS, *MACHINE_TOOLCHAINS)]
        return Scope(
            workspace=self.workspace,
            readable=(*system, *(tool.path for tool in self.toolchains(env))),
            writable=(
                *((self.workspace,) if self.enforcement["fs"] == "workspace_write" else ()),
                self.scratch_root,
                self.cache,
            ),
            network=bool(self.enforcement["network"]),
            linux=True,
            home=self.home,
        )

    def explain(self, outcome: dict, command: dict, context=None) -> str:
        """One or two lines on what the sandbox refused a failed command; see refusal_note."""
        try:
            scope = self.scope(command.get("env") or {})
        except GearFifthError:
            return ""
        return command_note(outcome, scope, command, context)

    def toolchain_mounts(self, env: dict) -> list[str]:
        """bubblewrap arguments that show toolchains read-only, with protected files empty."""
        args = []
        for value in MACHINE_TOOLCHAINS:
            path = Path(value)
            if path.is_dir():
                args.extend(("--ro-bind", str(path.resolve(strict=True)), value))
        for tool in self.toolchains(env):
            # Downloaded package sources are not the user's files: shown as they are.
            hidden = [] if tool.sources else hidden_in_toolchain(tool.path, tool.cargo)
            if hidden is None:
                continue  # too large to look through, so it stays closed
            for place in dict.fromkeys((tool.path, tool.place or tool.path)):
                args.extend(("--ro-bind", str(tool.path), str(place)))
                for path, is_folder in hidden:
                    source = self._empty if is_folder else self._empty_file
                    args.extend(
                        ("--ro-bind", str(source), str(place / path.relative_to(tool.path)))
                    )
        return args

    def wrap(self, command: dict, cancel=None) -> dict:
        # These local imports reuse the same bounded ignore and no-follow policy
        # as file tools without coupling module initialization to the registry.
        from ..tools.filesystem import parent_handle
        from ..tools.search import Walker

        self.check(command)
        env = command["env"]
        if any(env.get(key) != str(self.scratch) for key in ("TMPDIR", "HOME")) or any(
            env.get(name) != value
            for name, value in {
                **cache_environment(self.cache, linux=True),
                **download_environment(self.cache, network=bool(self.enforcement["network"])),
            }.items()
        ):
            raise _unavailable("Command sandbox context changed after approval")
        if cancel and cancel.is_set():
            raise GearFifthError("cancelled", "Sandbox launch cancelled")
        # This run's own temporary folder, its TMPDIR and HOME; execution.run removes it.
        folder = command_folder(self.scratch_root)
        try:
            return self._wrap(command, cancel, folder, parent_handle, Walker)
        except BaseException:
            remove_command_folder(folder)
            raise

    def _wrap(self, command: dict, cancel, folder: Path, parent_handle, Walker) -> dict:
        fds = []
        args = [
            "--unshare-user",
            "--unshare-pid",
            "--unshare-ipc",
            "--unshare-uts",
            "--disable-userns",
            "--cap-drop",
            "ALL",
            "--new-session",
            "--die-with-parent",
            "--hostname",
            "gearfifth",
            "--sync-fd",
            str(self.lease_fd),
        ]
        if not self.enforcement["network"]:
            args.append("--unshare-net")
        for value in (*SYSTEM_ROOTS, *SYSTEM_FILES):
            path = Path(value)
            if path.exists():
                args.extend(("--ro-bind", str(path.resolve(strict=True)), value))
        if self.enforcement["network"]:
            args.extend(certificate_binds())
        args.extend(("--proc", "/proc", "--dev", "/dev"))
        args.extend(self.toolchain_mounts(command["env"]))
        args.extend(("--dir", str(self.workspace)))
        with ExitStack() as cleanup, ExitStack() as descriptors:

            def own(fd):
                fds.append(fd)
                descriptors.callback(os.close, fd)
                return fd

            o_path = self.interface.o_path
            scratch = own(os.open(folder, o_path | os.O_DIRECTORY | os.O_NOFOLLOW))
            args.extend(("--bind-fd", str(scratch), str(folder)))
            cache = own(os.open(self.cache, o_path | os.O_DIRECTORY | os.O_NOFOLLOW))
            args.extend(("--bind-fd", str(cache), str(self.cache)))
            root = cleanup.enter_context(parent_handle(self.workspace / "_anchor"))
            identity = os.fstat(root)
            if (identity.st_dev, identity.st_ino) != (self._identity.st_dev, self._identity.st_ino):
                raise _unavailable("bubblewrap workspace identity changed")
            walker = Walker(self.workspace, cancel, maximum=MAX_ENTRIES)
            files = 0
            soft_limit = resource.getrlimit(resource.RLIMIT_NOFILE)[0]
            file_limit = min(MAX_FILES, max(0, soft_limit - 128)) if soft_limit >= 0 else MAX_FILES
            for path, directory in walker.walk(self.workspace):
                relative = path.relative_to(self.workspace)
                # certifi's certificate bundle is public: with the network on, commands
                # read it, as in a virtual environment of the workspace.
                shown = (
                    self.enforcement["network"]
                    and not directory
                    and public_bundle(relative.parts)
                    and not _protected(relative.parent)
                )
                if (_protected(relative) and not shown) or any(
                    path.is_relative_to(other) for other in (self.scratch_root, self.cache)
                ):
                    continue
                if directory:
                    if len(path.relative_to(self.workspace).parts) >= 64:
                        raise _unavailable(
                            "Linux sandbox workspace exceeds its 64-level traversal depth"
                        )
                    args.extend(("--dir", str(path)))
                    continue
                files += 1
                if files > file_limit:
                    raise _unavailable(
                        f"Linux sandbox exceeds its {file_limit}-file descriptor budget; use a smaller workspace"
                    )
                # Resolve beneath the pinned workspace, not a path which an
                # outside process could replace between validation and open.
                parent = os.dup(root)
                try:
                    for part in path.relative_to(self.workspace).parts[:-1]:
                        child = os.open(
                            part,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC,
                            dir_fd=parent,
                        )
                        os.close(parent)
                        parent = child
                    fd = own(
                        os.open(path.name, o_path | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=parent)
                    )
                finally:
                    os.close(parent)
                info = os.fstat(fd)
                if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                    raise _unavailable(
                        "Linux sandbox cannot expose special, symlink or hardlinked files"
                    )
                option = (
                    "--bind-fd" if self.enforcement["fs"] == "workspace_write" else "--ro-bind-fd"
                )
                args.extend((option, str(fd), str(path)))
            if walker.truncated:
                raise _unavailable(
                    "Linux sandbox workspace exceeds its bounded traversal; use a smaller workspace"
                )
            args.extend(("--remount-ro", "/", "--chdir", command["cwd"]))
            payload = b"\0".join(os.fsencode(arg) for arg in args) + b"\0"
            if len(payload) > MAX_ARGUMENT_BYTES:
                raise _unavailable("Linux sandbox mount specification exceeds its byte budget")
            arguments = own(sealed_arguments(payload, self.interface))
            self.check(command)
            # The walker root closes here; mount descriptors transfer to launch.
            descriptors.pop_all()
        return {
            **command,
            "env": {**command["env"], "TMPDIR": str(folder), "HOME": str(folder)},
            "program": str(self.binary),
            "args": ["--args", str(arguments), "--", command["program"], *command["args"]],
            "_pass_fds": [*fds, self.lease_fd],
            "_owned_fds": fds,
            "_temporary": str(folder),
            # Everything the command starts lives in its PID namespace and ends with
            # it, so the run's marker descriptor stays outside (see leftovers.py).
            "_own_pid_namespace": True,
        }

    def close(self) -> None:
        self._scratch.close()
