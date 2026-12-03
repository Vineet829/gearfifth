"""Immutable, project-private file trees shared by agent timelines.

Git stores raw bytes. Each captured root has its own durable ref. Directory
markers preserve empty directories and permissions. Nonstandard regular-file
modes use sidecars. Live project names are hex encoded inside trees: project
attributes, filters and repository metadata never participate in object I/O.
"""

from __future__ import annotations

import contextlib
import ctypes
import errno
import fcntl
import hashlib
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import uuid
from collections.abc import Iterable
from pathlib import Path

from .policy import CREDENTIAL_STORES, fold, protected_component, protected_path
from .tools.filesystem import TEMPORARY

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
_FILE = os.O_RDONLY | os.O_CLOEXEC | os.O_NONBLOCK | os.O_NOFOLLOW
_OID = re.compile(r"[0-9a-f]{40}")
_REFS = "refs/gearfifth/roots/"
_CREDENTIALS = frozenset(fold(word) for group in CREDENTIAL_STORES for word in group) | {
    "keychains"
}
_CHUNK = 1024 * 1024
_PACK_AFTER = 32


@contextlib.contextmanager
def _lock(path, how):
    fd = os.open(path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
    try:
        fcntl.flock(fd, how)
        yield
    finally:
        os.close(fd)


def _sync_dir(path):
    fd = os.open(path, _DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _private(path):
    path.mkdir(parents=True, mode=0o700, exist_ok=True)
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PermissionError(f"Timeline storage must be a private directory owned by you: {path}")


def _entry(parts, prefix=b"p"):
    return (
        b"/".join(b"p" + os.fsencode(part).hex().encode() for part in parts[:-1])
        + (b"/" if len(parts) > 1 else b"")
        + prefix
        + os.fsencode(parts[-1]).hex().encode()
    )


def _marker(parts):
    return (_entry(parts) + b"/m") if parts else b"m"


def _mode(bits):
    return f"{bits:04o}".encode()


def _decode_mode(data):
    if len(data) != 4 or any(byte not in b"01234567" for byte in data):
        raise OSError("Invalid file mode in timeline")
    return int(data, 8)


def _root_id(root):
    if not isinstance(root, str) or not _OID.fullmatch(root):
        raise ValueError("Invalid timeline file root")
    return root


def _publish_directory(source, destination):
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(destination)
    if sys.platform == "darwin":
        result = libc.renamex_np(src, dst, 4)  # RENAME_EXCL
    elif sys.platform.startswith("linux") and hasattr(libc, "renameat2"):
        result = libc.renameat2(-100, src, -100, dst, 1)  # RENAME_NOREPLACE
    else:
        raise OSError(errno.ENOTSUP, "Exclusive directory publication is unavailable")
    if result:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


class TimelineFiles:
    """Store file snapshots for one project. Multiple independent writers may share store.

    For a known edit pass every affected path, including both ends of a rename.
    An unknown writer uses paths=None. Existing project links are saved as links.
    ACLs, xattrs, timestamps and external side effects are outside the file state.
    """

    def __init__(self, store: Path, workspace: Path):
        raw = Path(store).absolute()
        self.store = raw.parent.resolve() / raw.name
        self.given_workspace = Path(workspace).absolute()
        self.workspace = self.given_workspace.resolve()
        self.repo = self.store / "objects.git"
        if self.workspace == self.store or self.workspace.is_relative_to(self.repo):
            raise ValueError("Timeline storage and the captured workspace must be distinct")
        _private(self.store)
        git = shutil.which("git")
        if not git:
            raise FileNotFoundError("Git is required for timeline file storage")
        self.env = {
            "PATH": os.environ.get("PATH", os.defpath),
            "HOME": str(self.store),
            "XDG_CONFIG_HOME": str(self.store),
            "LC_ALL": "C",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_ATTR_NOSYSTEM": "1",
            "GIT_NO_REPLACE_OBJECTS": "1",
            "GIT_LITERAL_PATHSPECS": "1",
            "GIT_TERMINAL_PROMPT": "0",
        }
        self.command = [
            git,
            f"--git-dir={self.repo}",
            "-c",
            "core.hooksPath=/dev/null",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.untrackedCache=false",
            "-c",
            "core.excludesFile=",
            "-c",
            "core.fsync=committed",
            "-c",
            "gc.auto=0",
            "-c",
            "pack.threads=1",
            "-c",
            "pack.windowMemory=32m",
            "-c",
            "repack.writeBitmaps=false",
        ]
        if not self.repo.exists():
            with _lock(self.store / "initialize.lock", fcntl.LOCK_EX):
                if not self.repo.exists():
                    with tempfile.TemporaryDirectory(dir=self.store, prefix=".init-") as tmp:
                        building = Path(tmp) / "repo"
                        subprocess.run(
                            [
                                git,
                                "init",
                                "--bare",
                                "--quiet",
                                "--template=",
                                "--object-format=sha1",
                                str(building),
                            ],
                            env=self.env,
                            cwd=self.store,
                            check=True,
                        )
                        building.chmod(0o700)
                        building.rename(self.repo)
                        _sync_dir(self.store)
        _private(self.repo)

    def _git(self, *args, data=None, cwd=None, timeout=None):
        result = subprocess.run(
            [*self.command, *args],
            input=data,
            capture_output=True,
            cwd=cwd or self.store,
            env=self.env,
            timeout=timeout,
        )
        if result.returncode:
            detail = result.stderr.decode(errors="replace").strip()
            raise OSError(f"Timeline Git operation failed ({args[0]}): {detail[:1024]}")
        return result.stdout

    def _pinned(self, root):
        root = _root_id(root)
        value = self._git("rev-parse", "--verify", _REFS + root).decode().strip()
        if value != root:
            raise OSError("Invalid timeline root reference")
        return root

    def _relative(self, path):
        path = Path(path)
        if ".." in path.parts:
            raise ValueError("Timeline edit path contains a parent traversal")
        if not path.is_absolute():
            return path.parts
        for base in (self.given_workspace, self.workspace):
            if path.is_relative_to(base):
                return path.relative_to(base).parts
        raise ValueError(f"Timeline edit path is outside the workspace: {path}")

    def _excluded(self, parts):
        name = parts[-1]
        path = self.workspace.joinpath(*parts)
        return (
            protected_component(name)
            or TEMPORARY.fullmatch(name) is not None
            or path.is_relative_to(self.store)
            and not self.workspace.is_relative_to(self.store)
            or fold(name) in _CREDENTIALS
            and protected_path(self.workspace, path)
        )

    def _workspace_protected(self):
        return any(
            protected_path(base, base / "file") for base in (self.given_workspace, self.workspace)
        )

    def capture(self, previous: str | None, paths: Iterable[str | Path] | None = None) -> str:
        with _lock(self.store / "maintenance.lock", fcntl.LOCK_SH):
            if previous is not None:
                self._pinned(previous)
            selected = None
            if paths is not None and previous is not None:
                if isinstance(paths, (str, Path)):
                    paths = (paths,)
                selected = {self._relative(p) for p in paths}
                if not selected:
                    return previous
                selected = {
                    p[:-1] if p and p[-1] in {".gitignore", ".git"} else p for p in selected
                }
                if () in selected:
                    selected = None
            if self._workspace_protected():
                raise PermissionError("Cannot capture a protected workspace")
            with tempfile.TemporaryDirectory(dir=self.store, prefix=".capture-") as tmp:
                marks = Path(tmp) / "marks"
                cmd = [
                    *self.command,
                    "fast-import",
                    "--quiet",
                    "--done",
                    "--export-marks=" + str(marks),
                ]
                with (
                    tempfile.TemporaryFile(dir=tmp) as errors,
                    subprocess.Popen(
                        cmd,
                        stdin=subprocess.PIPE,
                        stdout=subprocess.DEVNULL,
                        stderr=errors,
                        cwd=self.store,
                        env=self.env,
                    ) as process,
                ):
                    branch = ("refs/gearfifth/import/" + uuid.uuid4().hex).encode()
                    writer = process.stdin
                    try:
                        writer.write(
                            b"commit "
                            + branch
                            + b"\nmark :1\ncommitter GearFifth <timeline@localhost> "
                            b"0 +0000\ndata 0\n"
                        )
                        if selected is not None:
                            writer.write(b"M 040000 " + previous.encode() + b' ""\n')
                        rootfd = os.open(self.workspace, _DIRECTORY)
                        try:
                            _Capture(self, rootfd, writer).run(selected)
                        finally:
                            os.close(rootfd)
                        writer.write(b"\nreset " + branch + b"\n\ndone\n")
                        writer.close()
                        status = process.wait()
                        if status:
                            errors.seek(0)
                            raise OSError(
                                "Could not save timeline files: "
                                + errors.read(1024).decode(errors="replace")
                            )
                    except BaseException:
                        process.kill()
                        process.wait()
                        with contextlib.suppress(BrokenPipeError):
                            writer.close()
                        raise
                mark, commit = marks.read_text().split()
                if mark != ":1":
                    raise OSError("Invalid timeline import")
                root = _root_id(
                    self._git("rev-parse", "--verify", _root_id(commit) + "^{tree}")
                    .decode()
                    .strip()
                )
                with _lock(self.store / "publish.lock", fcntl.LOCK_EX):
                    self._git("update-ref", _REFS + root, root)
                    pending = self.store / "pack-count"
                    try:
                        count = int(pending.read_text())
                    except (ValueError, FileNotFoundError):
                        count = 0
                    if previous != root:
                        count += 1
                        pending.write_text(str(count))
        if count >= _PACK_AFTER:
            self._maintain()
        return root

    def _maintain(self):
        # Pending captures hold shared leases. A later writer can perform maintenance.
        try:
            with _lock(self.store / "maintenance.lock", fcntl.LOCK_EX | fcntl.LOCK_NB):
                prune = self.store / "prune-due"
                if prune.exists():
                    # All captures and materializations take a shared lease. With the
                    # exclusive lease, immediate pruning cannot race an unpublished root.
                    self._git("-c", "gc.autoDetach=false", "gc", "--quiet", "--prune=now")
                    prune.unlink()
                else:
                    self._git("repack", "-dq", "--geometric=2", "--window=16", "--depth=20")
                self._git("pack-refs", "--all")
                (self.store / "pack-count").write_text("0")
        except OSError:
            # Root publication succeeded. Keep the due counter for the next attempt.
            pass

    def release(self, root: str) -> None:
        """Drop the durable pin only after the caller determines no timeline needs this root."""
        root = _root_id(root)
        with _lock(self.store / "maintenance.lock", fcntl.LOCK_EX):
            self._git("update-ref", "-d", _REFS + root)
            (self.store / "prune-due").touch(mode=0o600)

    def prune_unused(self, retained: Iterable[str]) -> None:
        """Reconcile durable pins with all surviving checkpoints in this project."""
        keep = {_root_id(root) for root in retained}
        with _lock(self.store / "maintenance.lock", fcntl.LOCK_EX):
            refs = (
                self._git("for-each-ref", "--format=%(refname)", _REFS).decode("ascii").splitlines()
            )
            dropped = [ref for ref in refs if _root_id(ref.removeprefix(_REFS)) not in keep]
            if dropped:
                self._git(
                    "update-ref",
                    "--stdin",
                    data="".join(f"delete {ref}\n" for ref in dropped).encode("ascii"),
                )
                (self.store / "prune-due").touch(mode=0o600)
        if dropped or (self.store / "prune-due").exists():
            self._maintain()

    def materialize(self, root: str, destination: Path) -> None:
        raw = Path(destination).absolute()
        if not raw.name or raw.name in {".", ".."}:
            raise ValueError("Invalid timeline workspace destination")
        raw.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        target = raw.parent.resolve() / raw.name
        if os.path.lexists(target):
            raise FileExistsError(errno.EEXIST, os.strerror(errno.EEXIST), target)
        if target.is_relative_to(self.repo):
            raise ValueError("Cannot publish a workspace in the private Git database")
        with _lock(self.store / "maintenance.lock", fcntl.LOCK_SH):
            self._pinned(root)
            with tempfile.TemporaryDirectory(
                dir=target.parent, prefix=".gearfifth-materialize-"
            ) as tmp:
                stage = Path(tmp) / "workspace"
                stage.mkdir(mode=0o700)
                src = None
                if not self._workspace_protected():
                    with contextlib.suppress(OSError):
                        src = os.open(self.workspace, _DIRECTORY)
                try:
                    with _Objects(self) as objects:
                        if sys.platform == "darwin":
                            with tempfile.TemporaryFile(dir=stage) as empty:
                                objects.default_provenance = _mac_provenance(empty.fileno())
                        _restore(
                            self,
                            objects,
                            root,
                            stage,
                            (),
                            src,
                            os.fstat(src).st_dev if src is not None else None,
                        )
                finally:
                    if src is not None:
                        os.close(src)
                _publish_directory(stage, target)
                _sync_dir(target.parent)

    def changed_paths(self, before_tree: str, after_tree: str) -> list[dict]:
        """List changes between two pinned snapshots, independent of the working files."""
        from .timeline_file_diff import comparison

        with comparison(self, before_tree, after_tree) as saved:
            return saved.changes(before_tree, after_tree)

    def file_diff(self, before_tree: str, after_tree: str, path: str) -> dict:
        """Read a bounded unified diff or a description of an archived metadata change."""
        from .timeline_file_diff import comparison

        with comparison(self, before_tree, after_tree) as saved:
            return saved.preview(before_tree, after_tree, path)


class _ObjectTooLarge(ValueError):
    """A size-limited reader must close this batch process before reading another object."""


class _Objects:
    def __init__(self, files):
        self.files = files
        self.default_provenance = None

    def __enter__(self):
        self.proc = subprocess.Popen(
            [*self.files.command, "cat-file", "--batch"],
            cwd=self.files.store,
            env=self.files.env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
        return self

    def __exit__(self, *_):
        self.proc.stdin.close()
        self.proc.stdout.close()
        self.proc.kill()
        self.proc.wait()

    def chunks(self, oid, kind, limit=None):
        self.proc.stdin.write(oid.encode() + b"\n")
        self.proc.stdin.flush()
        fields = self.proc.stdout.readline().split()
        if len(fields) != 3 or fields[:2] != [oid.encode(), kind]:
            raise OSError("Missing or invalid timeline object")
        remaining = int(fields[2])
        if limit is not None and remaining > limit:
            raise _ObjectTooLarge("Timeline object exceeds preview size")
        while remaining:
            data = self.proc.stdout.read(min(remaining, _CHUNK))
            if not data:
                raise OSError("Incomplete timeline object")
            remaining -= len(data)
            yield data
        if self.proc.stdout.read(1) != b"\n":
            raise OSError("Invalid timeline object framing")

    def read(self, oid, kind=b"blob", *, limit=None):
        return b"".join(self.chunks(oid, kind, limit))


def _tree(data):
    marker = None
    children, modes = {}, {}
    position = 0
    while position < len(data):
        end = data.index(b"\0", position)
        mode, key = data[position:end].split(b" ", 1)
        raw = data[end + 1 : end + 21]
        if len(raw) != 20:
            raise OSError("Incomplete timeline tree")
        oid = raw.hex()
        position = end + 21
        if key == b"m" and mode == b"100644":
            marker = oid
            continue
        if key[:1] not in (b"p", b"q"):
            raise OSError("Invalid timeline tree entry")
        name = os.fsdecode(bytes.fromhex(key[1:].decode("ascii")))
        if (
            not name
            or name in (".", "..")
            or "/" in name
            or "\0" in name
            or protected_component(name)
        ):
            raise OSError("Invalid path in timeline tree")
        if key[:1] == b"q":
            if mode != b"100644":
                raise OSError("Invalid timeline mode entry")
            modes[name] = oid
        else:
            children[name] = (mode, oid)
    if marker is None or modes.keys() - children.keys():
        raise OSError("Invalid timeline directory")
    return marker, children, modes


def _mac_provenance(fd):
    """Accept plain files and the system's normal provenance attribute on this Mac."""
    libc = ctypes.CDLL(None, use_errno=True)
    libc.flistxattr.restype = ctypes.c_ssize_t
    libc.fgetxattr.restype = ctypes.c_ssize_t
    attr = b"com.apple.provenance"
    names = ctypes.create_string_buffer(len(attr) + 1)
    size = libc.flistxattr(fd, names, len(names), 0)
    if size == 0:
        return b""
    if size != len(names) or names.raw != attr + b"\0":
        return None
    value = ctypes.create_string_buffer(64)
    length = libc.fgetxattr(fd, attr, value, len(value), 0, 0)
    return value.raw[:length] if length >= 0 else None


def _verified_clone(infd, destination, oid, default_provenance):
    """Share data extents only if the independent copy hashes to the archived blob."""
    source = os.fstat(infd)
    if not stat.S_ISREG(source.st_mode):
        return False
    created = False
    passed = False
    try:
        if sys.platform == "darwin":
            libc = ctypes.CDLL(None, use_errno=True)
            # Mac clones can inherit extended attributes and BSD flags. A plain
            # archived file is the authoritative fallback when these extras exist.
            provenance = _mac_provenance(infd)
            if source.st_flags or provenance is None or provenance not in (b"", default_provenance):
                return False
            if libc.fclonefileat(infd, -2, os.fsencode(destination), 0x2):  # CLONE_NOOWNERCOPY
                if ctypes.get_errno() == errno.EEXIST:
                    raise FileExistsError(destination)
                return False
            created = True
        elif sys.platform.startswith("linux"):
            with destination.open("xb") as cloned:
                created = True
                try:
                    fcntl.ioctl(cloned.fileno(), 0x40049409, infd)  # FICLONE
                except OSError:
                    return False
        else:
            return False
        destination.chmod(0o600)
        with destination.open("rb") as file:
            if sys.platform == "darwin":
                provenance = _mac_provenance(file.fileno())
                if provenance is None or provenance not in (b"", default_provenance):
                    return False
            size = os.fstat(file.fileno()).st_size
            digest = hashlib.sha1(f"blob {size}\0".encode())
            for block in iter(lambda: file.read(_CHUNK), b""):
                digest.update(block)
            passed = digest.hexdigest() == oid
            if passed:
                os.fsync(file.fileno())
        return passed
    finally:
        if created and not passed:
            destination.unlink()


def _candidate(directory, name, flags, device):
    if directory is not None:
        try:
            before = os.stat(name, dir_fd=directory, follow_symlinks=False)
            accepts = stat.S_ISDIR if flags == _DIRECTORY else stat.S_ISREG
            if before.st_dev != device or not accepts(before.st_mode):
                return None
            desc = os.open(name, flags, dir_fd=directory)
        except OSError:
            return None
        opened = os.fstat(desc)
        if opened.st_dev == device and accepts(opened.st_mode):
            return desc
        os.close(desc)
    return None


def _restore(files, objects, tree, destination, prefix, candidate, device):
    marker, children, modes = _tree(objects.read(tree, b"tree"))
    for name, (kind, oid) in children.items():
        parts = prefix + (name,)
        if files._excluded(parts):
            raise OSError("Protected or internal path in timeline tree")
        output = destination / name
        if kind == b"40000":
            output.mkdir(mode=0o700)
            child = _candidate(candidate, name, _DIRECTORY, device)
            try:
                _restore(files, objects, oid, output, parts, child, device)
            finally:
                if child is not None:
                    os.close(child)
        elif kind == b"120000":
            output.symlink_to(os.fsdecode(objects.read(oid)))
        elif kind in (b"100644", b"100755"):
            copied = False
            child = _candidate(candidate, name, _FILE, device)
            if child is not None:
                try:
                    copied = _verified_clone(child, output, oid, objects.default_provenance)
                finally:
                    os.close(child)
            bits = (
                _decode_mode(objects.read(modes[name])) if name in modes else int(kind, 8) & 0o777
            )
            if not copied:
                with output.open("xb") as out:
                    for chunk in objects.chunks(oid, b"blob"):
                        out.write(chunk)
                    out.flush()
                    os.fchmod(out.fileno(), bits)
                    os.fsync(out.fileno())
            else:
                output.chmod(bits)
        else:
            raise OSError("Invalid timeline file type")
    bits = _decode_mode(objects.read(marker))
    _sync_dir(destination)
    destination.chmod(bits)


class _Capture:
    def __init__(self, files, rootfd, writer):
        self.files = files
        self.rootfd = rootfd
        self.device = os.fstat(rootfd).st_dev
        self.out = writer
        self.ignored = set()

    def _ignores(self, anchor, target=()):
        tree = self.files.workspace.joinpath(*anchor)
        args = [
            f"--work-tree={tree}",
            "ls-files",
            "-z",
            "--others",
            "--ignored",
            "--exclude-standard",
            "--directory",
        ]
        if target:
            args += ["--", "/".join(target)]
        for entry in self.files._git(*args, cwd=tree).split(b"\0"):
            if entry:
                self.ignored.add(anchor + tuple(os.fsdecode(entry).rstrip("/").split("/")))

    def _check_ancestors(self, anchor, end):
        tree = self.files.workspace.joinpath(*anchor)
        paths = [
            b"./" + os.fsencode("/".join(end[len(anchor) : i]))
            for i in range(len(anchor) + 1, len(end) + 1)
        ]
        if not paths:
            return
        args = [
            *self.files.command,
            f"--work-tree={tree}",
            "check-ignore",
            "--no-index",
            "-z",
            "--stdin",
        ]
        # check-ignore accepts concrete filenames and rejects Git's literal-pathspec magic.
        # A leading ./ also keeps a filename beginning with ':' ordinary.
        result = subprocess.run(
            args,
            input=b"\0".join(paths) + b"\0",
            capture_output=True,
            cwd=tree,
            env=dict(self.files.env, GIT_LITERAL_PATHSPECS="0"),
        )
        if result.returncode not in (0, 1):
            raise OSError(f"Could not read timeline ignore rules in {tree}")
        for path in result.stdout.split(b"\0"):
            if path:
                self.ignored.add(anchor + tuple(os.fsdecode(path.removeprefix(b"./")).split("/")))

    def _data(self, kind, path, data):
        self.out.write(
            b"M "
            + kind
            + b" inline "
            + path
            + b"\ndata "
            + str(len(data)).encode()
            + b"\n"
            + data
            + b"\n"
        )

    def _drop(self, parts):
        self.out.write(b"D " + _entry(parts) + b"\nD " + _entry(parts, b"q") + b"\n")

    def _directory(self, fd, parts):
        self._data(b"100644", _marker(parts), _mode(stat.S_IMODE(os.fstat(fd).st_mode)))
        if parts:
            try:
                os.stat(".git", dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            else:
                self._ignores(parts)
        for name in sorted(os.listdir(fd)):
            self._node(fd, parts + (name,))

    def _node(self, parent, parts):
        if self.files._excluded(parts) or parts in self.ignored:
            return
        name = parts[-1]
        try:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            return
        if info.st_dev != self.device:
            return
        if stat.S_ISDIR(info.st_mode):
            child = os.open(name, _DIRECTORY, dir_fd=parent)
            try:
                if os.fstat(child).st_dev == self.device:
                    self._directory(child, parts)
            finally:
                os.close(child)
        elif stat.S_ISLNK(info.st_mode):
            data = os.fsencode(os.readlink(name, dir_fd=parent))
            self._data(b"120000", _entry(parts), data)
        elif stat.S_ISREG(info.st_mode):
            with os.fdopen(os.open(name, _FILE, dir_fd=parent), "rb") as stream:
                before = os.fstat(stream.fileno())
                if not stat.S_ISREG(before.st_mode) or before.st_dev != self.device:
                    raise OSError("Workspace file changed type during capture")
                mode = stat.S_IMODE(before.st_mode)
                standard = 0o755 if mode & stat.S_IXUSR else 0o644
                if mode != standard:
                    self._data(b"100644", _entry(parts, b"q"), _mode(mode))
                self.out.write(
                    b"M "
                    + (b"100755" if standard == 0o755 else b"100644")
                    + b" inline "
                    + _entry(parts)
                    + b"\ndata "
                    + str(before.st_size).encode()
                    + b"\n"
                )
                left = before.st_size
                while left:
                    chunk = stream.read(min(left, _CHUNK))
                    if not chunk:
                        raise OSError("Workspace file shortened during capture")
                    self.out.write(chunk)
                    left -= len(chunk)
                after = os.fstat(stream.fileno())
                if (before.st_size, before.st_ctime_ns) != (after.st_size, after.st_ctime_ns):
                    raise OSError("Workspace file changed during capture")
                self.out.write(b"\n")

    def _known(self, wanted):
        # Stop at the first actual link, absent path or nondirectory; never traverse it.
        fd = os.dup(self.rootfd)
        path = ()
        anchors = [()]
        ancestors = []
        try:
            for i, given in enumerate(wanted):
                name = given
                try:
                    info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    info = None
                if info is not None:
                    names = os.listdir(fd)
                    if name not in names:
                        aliases = [n for n in names if fold(n) == fold(name)]
                        if len(aliases) != 1:
                            raise OSError(
                                "Could not identify the stored spelling of a workspace path"
                            )
                        name = aliases[0]
                path += (name,)
                if path != wanted[: len(path)]:
                    self._drop(wanted[: len(path)])
                if (
                    self.files._excluded(path)
                    or info is None
                    or info.st_dev != self.device
                    or not stat.S_ISDIR(info.st_mode)
                    or i == len(wanted) - 1
                ):
                    break
                child = os.open(name, _DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = child
                if os.fstat(fd).st_dev != self.device:
                    self._drop(path)
                    return
                ancestors.append((path, os.fstat(fd).st_mode))
                try:
                    os.stat(".git", dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    anchors.append(path)
            # A repository nested in the workspace is its own ignore boundary.
            # Its enclosing repository can ignore the whole nested directory.
            for anchor, end in zip(anchors, [*anchors[1:], path]):
                self._check_ancestors(anchor, end)
            for prefix, bits in ancestors:
                if prefix in self.ignored:
                    self._drop(prefix)
                    return
                self.out.write(b"D " + _entry(prefix, b"q") + b"\n")
                self._data(b"100644", _marker(prefix), _mode(stat.S_IMODE(bits)))
            self._drop(path)
            if (
                path not in self.ignored
                and not self.files._excluded(path)
                and info is not None
                and stat.S_ISDIR(info.st_mode)
            ):
                self._ignores(anchors[-1], path[len(anchors[-1]) :])
            self._node(fd, path)
        finally:
            os.close(fd)

    def run(self, selected):
        if selected is None:
            self._ignores(())
            self._directory(self.rootfd, ())
            return
        self._data(b"100644", b"m", _mode(stat.S_IMODE(os.fstat(self.rootfd).st_mode)))
        for path in sorted(selected):
            if not any(path[:i] in selected for i in range(1, len(path))):
                self._known(path)
