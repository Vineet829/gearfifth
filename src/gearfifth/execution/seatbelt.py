"""macOS Seatbelt policy; requested isolation never falls back to host execution."""

from __future__ import annotations

import copy
import os
import sys
from pathlib import Path

from ..protocol import GearFifthError
from .sandbox import (  # noqa: F401 - cleanup_scratch is an internal import
    CARGO_HIDDEN,
    HOMEBREW_FOLDERS,
    NIX_FOLDERS,
    Scope,
    Scratch,
    cache_environment,
    cleanup_scratch,
    command_folder,
    command_note,
    configured_toolchains,
    download_environment,
    make_cache,
    toolchains,
)
from .storage import create_private_directories

BASE = '(version 1)\n(deny default)\n(allow process-exec process-fork)\n(allow signal (target same-sandbox))\n(allow process-info* (target same-sandbox))\n(allow sysctl-read (sysctl-name-prefix "hw.") (sysctl-name "kern.ostype") (sysctl-name "kern.osrelease") (sysctl-name "kern.osversion") (sysctl-name "kern.osproductversion") (sysctl-name "kern.version") (sysctl-name "kern.argmax") (sysctl-name "kern.maxfilesperproc") (sysctl-name "kern.maxproc") (sysctl-name "kern.hostname"))\n(allow file-read-metadata)\n(allow file-read* (literal "/"))\n(allow file-read* (literal "/private/etc/ssl/openssl.cnf"))\n(allow file-read* (literal "/private/etc/hosts"))\n(allow file-read* (subpath (param "WORKSPACE")) (subpath (param "SCRATCH")))\n(allow file-write* (subpath (param "SCRATCH")))\n(allow file-read* (literal "/dev/null") (literal "/dev/zero") (literal "/dev/random") (literal "/dev/urandom"))\n(allow file-write-data (literal "/dev/null"))\n'

PROTECTED = '\n(deny file-read-data file-write*\n  (regex #"/([.][Gg][Ii][Tt]|[.][Gg][Ee][Aa][Rr][Ff][Ii][Ff][Tt][Hh]|[.][Ss][Ss][Hh]|[.][Aa][Ww][Ss]|[.][Nn][Pp][Mm][Rr][Cc]|[.][Nn][Ee][Tt][Rr][Cc]|[.][Gg][Ii][Tt]-[Cc][Rr][Ee][Dd][Ee][Nn][Tt][Ii][Aa][Ll][Ss]|[.][Pp][Yy][Pp][Ii][Rr][Cc]|[.][Dd][Oo][Cc][Kk][Ee][Rr]|[.][Kk][Uu][Bb][Ee]|[.][Gg][Nn][Uu][Pp][Gg]|[.][Cc][Oo][Nn][Ff][Ii][Gg]|[.][Aa][Zz][Uu][Rr][Ee]|[.][Pp][Gg][Pp][Aa][Ss][Ss]|[.][Mm][Yy][.][Cc][Nn][Ff]|[.][Ss]3[Cc][Ff][Gg]|[.][Bb][Oo][Tt][Oo]|[.][Vv][Aa][Uu][Ll][Tt]-[Tt][Oo][Kk][Ee][Nn])(/|$)")\n  (regex #"/[.][Ee][Nn][Vv][^/]*(/|$)")\n  (regex #"/[.][^/]*_[Hh][Ii][Ss][Tt][Oo][Rr][Yy](/|$)")\n  (regex #"/([.][Zz][Hh][Ii][Ss][Tt][Oo][Rr][Yy]|[.][Hh][Ii][Ss][Tt][Ff][Ii][Ll][Ee]|[.][Zz][Ss][Hh]_[Ss][Ee][Ss][Ss][Ii][Oo][Nn][Ss]|[Ff][Ii][Ss][Hh]_[Hh][Ii][Ss][Tt][Oo][Rr][Yy])(/|$)")\n  (regex #"/[^/]*[.]([Pp][Ee][Mm]|[Kk][Ee][Yy])(/|$)")\n  (regex #"/[Ii][Dd]_([Rr][Ss][Aa]|[Dd][Ss][Aa]|[Ee][Cc][Dd][Ss][Aa]|[Ee][Dd]25519)[^/]*(/|$)")\n  (regex #"/[Cc][Rr][Ee][Dd][Ee][Nn][Tt][Ii][Aa][Ll][Ss]([.]([Tt][Oo][Mm][Ll]|[Jj][Ss][Oo][Nn]))?(/|$)")\n  (regex #"/[.][Tt][Ee][Rr][Rr][Aa][Ff][Oo][Rr][Mm][.][Dd]/[Cc][Rr][Ee][Dd][Ee][Nn][Tt][Ii][Aa][Ll][Ss][.][Tt][Ff][Rr][Cc][.][Jj][Ss][Oo][Nn](/|$)")\n  (regex #"/[.][Ll][Oo][Cc][Aa][Ll]/[Ss][Hh][Aa][Rr][Ee]/[Kk][Ee][Yy][Rr][Ii][Nn][Gg][Ss](/|$)"))\n(deny file-read-data file-write* (regex #"/[.][Cc][Aa][Rr][Gg][Oo]/[Cc][Oo][Nn][Ff][Ii][Gg]([.][Tt][Oo][Mm][Ll])?(/|$)"))\n(deny file-read-data file-write* (regex #"/[Pp][Ii][Pp][.]([Cc][Oo][Nn][Ff]|[Ii][Nn][Ii])(/|$)") (regex #"/[Ee][Tt][Cc]/[Nn][Pp][Mm][Rr][Cc](/|$)"))\n(deny file-write-unlink (regex #"/[.][Cc][Aa][Rr][Gg][Oo]$"))\n'


# Machine-wide folders that hold programs and libraries, read-only.
SYSTEM_ROOTS = (
    "/System/Library",
    "/System/Cryptexes",
    "/System/DriverKit",
    "/Library/Developer",
    "/Library/Apple",
    "/Library/Java",
    # python.org's Python and other installed frameworks
    "/Library/Frameworks",
    "/usr/bin",
    "/usr/sbin",
    "/usr/lib",
    "/usr/libexec",
    "/usr/share",
    "/bin",
    "/sbin",
    # Go's own installer
    "/usr/local/go",
    *(
        prefix + "/" + name
        for prefix in ("/opt/homebrew", "/usr/local")
        for name in HOMEBREW_FOLDERS
    ),
    # MacPorts
    *(
        "/opt/local/" + name
        for name in ("bin", "sbin", "lib", "libexec", "share", "Library/Frameworks")
    ),
    *NIX_FOLDERS,
)


# Public certificate bundles that TLS clients read for their trust store, read only and
# only with the network on: the system's, which curl, Git and Python's ssl read; those
# of Homebrew's OpenSSL, LibreSSL and GnuTLS (on Apple silicon and Intel), MacPorts'
# OpenSSL and python.org's Python. Their names end in .pem, which the protected names
# otherwise close. Paths are below the root folder.
TRUST_FILES = (
    "private/etc/ssl/cert.pem",
    "opt/local/etc/openssl/cert.pem",
    *(
        f"{brew}/etc/{name}/cert.pem"
        for brew in ("opt/homebrew", "usr/local")
        for name in ("ca-certificates", "libressl", "gnutls")
    ),
)
TRUST_FOLDERS = ("private/etc/ssl/certs",)
# Each OpenSSL version that Homebrew installs keeps its own cert.pem and certs folder.
OPENSSL_FOLDERS = ("opt/homebrew/etc", "usr/local/etc")
PYTHON_ORG_BUNDLES = "Library/Frameworks/Python.framework/Versions/*/etc/openssl/cert.pem"
# The services that check a certificate for the Security framework, which Go, Swift,
# Rust's native TLS and pip (through truststore) ask.
TRUST_SERVICES = '(allow mach-lookup (global-name "com.apple.trustd.agent"))\n'


def trust_stores(root: Path = Path("/")) -> list[tuple[Path, bool]]:
    """The trust stores below ``root`` that exist, each with whether it is a folder,
    and after each link the file or folder it names."""
    candidates = [(root / name, False) for name in TRUST_FILES]
    candidates += [(root / name, True) for name in TRUST_FOLDERS]
    for folder in OPENSSL_FOLDERS:
        for openssl in sorted((root / folder).glob("openssl*")):
            candidates += [(openssl / "cert.pem", False), (openssl / "certs", True)]
    candidates += [(path, False) for path in sorted(root.glob(PYTHON_ORG_BUNDLES))]
    found: dict[Path, bool] = {}
    for path, folder in candidates:
        try:
            target = path.resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if target.is_dir() == folder:
            found.setdefault(path, folder)
            found.setdefault(target, folder)
    return list(found.items())


class Seatbelt:
    def __init__(self, workspace: Path, enforcement: dict):
        if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").is_file():
            raise GearFifthError("isolation_unavailable", "macOS Seatbelt is unavailable")
        if enforcement.get("fs") not in {"read_only", "workspace_write"}:
            raise GearFifthError(
                "isolation_unavailable", "Seatbelt requires scoped filesystem access"
            )
        self.workspace = workspace.resolve(strict=True)
        if self.workspace == Path("/"):
            raise GearFifthError(
                "isolation_unavailable", "Seatbelt workspace cannot be filesystem root"
            )
        try:
            self.home = Path.home().resolve()
            # Read now, so that a folder that cannot open fails the self-check.
            self.configured = configured_toolchains(self.home)
        except (GearFifthError, RuntimeError) as error:
            raise GearFifthError(
                "isolation_unavailable", f"[sandbox] in your configuration: {error}"
            ) from error
        self.writable = enforcement["fs"] == "workspace_write"
        self.network = bool(enforcement.get("network"))
        self._scratch = Scratch()
        self.scratch_root, self.scratch = self._scratch.root, self._scratch.work
        self.lease_fd = self._scratch.fd
        try:
            self.cache = make_cache(
                self.workspace, self.home, self.scratch_root / "cache", linux=False
            )
        except BaseException:
            self._scratch.close()
            raise
        self.params = [
            ("WORKSPACE", self.workspace),
            ("SCRATCH", self.scratch),
            ("CACHE", self.cache),
        ]
        self.system = []
        self._head = BASE
        for root in SYSTEM_ROOTS:
            path = Path(root)
            if path.exists():
                key = f"SYSTEM_{len(self.params)}"
                self._head += f'(allow file-read* (subpath (param "{key}")))\n'
                self.system.append(path.resolve(strict=True))
                self.params.append((key, self.system[-1]))
        if self.writable:
            self._middle = '(allow file-write* (subpath (param "WORKSPACE")))\n'
        else:
            self._middle = ""
        if self.network:
            # Name lookups go through the system resolver's socket (mDNSResponder);
            # without it no name resolves, and no download by name works.
            self._middle += (
                "(allow network-outbound (remote ip))\n"
                '(allow network-outbound (literal "/private/var/run/mDNSResponder"))\n'
                "(allow network-inbound (local ip))\n(allow network-bind (local ip))\n"
                "(allow system-socket (socket-domain AF_INET) (socket-domain AF_INET6))\n"
            )
        # With the network on, TLS clients read the public trust stores, and the
        # Security framework's checks reach trustd; read only, after the protected names.
        # A rule that names file-read-data outranks the protected names' rule, which
        # names it too, only when it comes later; file-read* alone never does.
        self.trust = trust_stores() if self.network else []
        self._trust = TRUST_SERVICES if self.network else ""
        for path, folder in self.trust:
            key = f"CA_{len(self.params)}"
            kind = "subpath" if folder else "literal"
            self._trust += f'(allow file-read* file-read-data ({kind} (param "{key}")))\n'
            self.params.append((key, path))
        self._middle += (
            '(deny file-write-unlink (literal (param "WORKSPACE")) (literal (param "SCRATCH")))\n'
            + PROTECTED
        )
        # Only the user's keychains: /System/Library/Keychains holds the root
        # certificates that TLS clients read.
        self._tail = ""
        keychains = (self.home / "Library" / "Keychains").resolve()
        if keychains.is_relative_to(self.workspace):
            self.params.append(("KEYCHAINS", keychains))
            self._tail += '(deny file-read-data file-write* (subpath (param "KEYCHAINS")))\n'
        # The cache folder holds only what sandboxed commands wrote there, so the
        # protected names do not apply inside it: uv, for one, writes a .git file
        # in its cache. Its own root cannot be renamed or removed.
        self._tail += (
            '(allow file-read* file-write* (subpath (param "CACHE")))\n'
            '(deny file-write-unlink (literal (param "CACHE")))\n'
        )

    def profile(self, env: dict) -> tuple[str, list]:
        """The profile for a command with environment env, and the parameters it names.

        Toolchain folders depend on the variables the command receives, such as a
        CARGO_HOME that [shell] pass_env passes.
        """
        params = list(self.params)
        text = self._head
        hidden = ""
        for tool in toolchains(env, self.home, self.configured):
            key = f"TOOL_{len(params)}"
            text += f'(allow file-read* (subpath (param "{key}")))\n'
            params.append((key, tool.path))
            if tool.cargo:
                # A Cargo home that is not named .cargo: its configuration and tokens.
                for name in CARGO_HIDDEN:
                    key = f"HIDE_{len(params)}"
                    hidden += f'(deny file-read-data file-write* (literal (param "{key}")))\n'
                    params.append((key, tool.path / name))
        trust = self._trust
        if self.network:
            # certifi's bundle, wherever commands may read: in a virtual environment of
            # the workspace or inside an installed Python, such as pip's own.
            readable = " ".join(
                f'(subpath (param "{key}"))'
                for key, _ in params
                if key in {"WORKSPACE", "SCRATCH", "CACHE"} or key.startswith(("SYSTEM_", "TOOL_"))
            )
            trust += (
                '(allow file-read* file-read-data (require-all (regex #"/certifi/cacert[.]pem$") '
                f"(require-any {readable})))\n"
            )
        return text + self._middle + hidden + self._tail + trust, params

    def scope(self, env: dict) -> Scope:
        """What commands with environment env may reach, for explaining a refusal."""
        return Scope(
            workspace=self.workspace,
            readable=(
                *self.system,
                *(tool.path for tool in toolchains(env, self.home, self.configured)),
                *(path for path, _ in self.trust),
            ),
            writable=(*((self.workspace,) if self.writable else ()), self.scratch_root, self.cache),
            network=self.network,
            linux=False,
            home=self.home,
        )

    def explain(self, outcome: dict, command: dict, context=None) -> str:
        """One or two lines on what the sandbox refused a failed command; see refusal_note."""
        try:
            scope = self.scope(command.get("env") or {})
        except GearFifthError:
            return ""
        return command_note(outcome, scope, command, context)

    def check(self, command: dict) -> None:
        if self._scratch.closed:
            raise GearFifthError("isolation_unavailable", "Seatbelt executor is closed")
        if not os.path.lexists(self.cache):
            # Removed while the session runs: make it again, empty.
            create_private_directories(self.cache)
        for root in (self.workspace, self.scratch, self.cache):
            if root.resolve(strict=True) != root or not root.is_dir():
                raise GearFifthError(
                    "isolation_unavailable", "Seatbelt authority directory changed"
                )
        cwd = Path(command["cwd"])
        if cwd.resolve(strict=True) != cwd or not cwd.is_relative_to(self.workspace):
            raise GearFifthError(
                "isolation_unavailable", "Command directory moved outside the workspace"
            )

    def prepare(self, command: dict) -> dict:
        self.check(command)
        command = copy.deepcopy(command)
        command["env"]["TMPDIR"] = str(self.scratch)
        command["env"].update(cache_environment(self.cache, linux=False))
        command["env"].update(download_environment(self.cache, network=self.network))
        # Homebrew's Git stops when it cannot read its system configuration, which
        # the sandbox closes; Git leaves it unread.
        command["env"]["GIT_CONFIG_NOSYSTEM"] = "1"
        return command

    def wrap(self, command: dict) -> dict:
        """The command under sandbox-exec, with a temporary folder of its own.

        Preparation set TMPDIR to the session's scratch folder; this run gets a
        new folder inside the scratch root instead, the only scratch path its
        profile opens. execution.run removes it when the command ends.
        """
        self.check(command)
        env = command["env"]
        if env.get("TMPDIR") != str(self.scratch) or any(
            env.get(name) != value
            for name, value in {
                **cache_environment(self.cache, linux=False),
                **download_environment(self.cache, network=self.network),
            }.items()
        ):
            raise GearFifthError(
                "isolation_unavailable", "Command sandbox context changed after approval"
            )
        profile, params = self.profile(env)
        folder = command_folder(self.scratch_root)
        params = [(key, folder if key == "SCRATCH" else path) for key, path in params]
        return {
            **command,
            "env": {**command["env"], "TMPDIR": str(folder)},
            "program": "/usr/bin/sandbox-exec",
            "args": [
                "-p",
                profile,
                *[f"-D{key}={path}" for key, path in params],
                command["program"],
                *command["args"],
            ],
            "_temporary": str(folder),
        }

    def close(self) -> None:
        self._scratch.close()
