"""Find and stop the processes a command leaves running, by a marker each run carries.

A command runs in a process group of its own, and the whole group is stopped when
the command ends. A process that leaves the group, for example by starting a new
session, would keep running after that. So every run also carries a marker that
its processes inherit:

- the environment variable ``GEARFIFTH_RUN`` set to a random value, and
- the write end of a pipe that Gear Fifth makes for this run alone.

When the command ends or is stopped, Gear Fifth looks for this user's processes
that still carry the marker and stops them. It selects by the marker only, never
by name, port or parent. The pipe also tells, at no cost, whether any process may
still hold it: Gear Fifth keeps the read end, which reports end of file once no
process holds the write end.

What each platform shows of other processes:

- Linux: ``/proc`` shows the open descriptors and the environment of this user's
  processes.
- macOS: libproc shows the open descriptors. The system shows the environment only
  of programs this user may debug, and not of its own programs (``/bin/sh``,
  ``/usr/bin/perl`` and others), so for those the descriptor is the marker.

On both, the environment of a process in the middle of exec cannot be read for a
moment, so such a process is read again (``EXEC_WAIT``).

A process that both closes the inherited descriptor and drops or hides the
variable is not found. The background tool is the one way for work to outlive a
command.

A command in the Linux sandbox gets the variable but not the descriptor. Its
processes live in the sandbox's PID namespace, which ends with the command, and
the descriptor would let one of them hand it, over a Unix socket, to a process
outside the sandbox, which the stop would then end.

A Gear Fifth that a command runs passes that command's markers on to its own
commands, so that they end with the outer command, even when the inner Gear Fifth
itself is stopped outright: the variable's value lists the token of each run a
process is inside, this run's first, and ``GEARFIFTH_RUN_FDS`` the numbers of the
marker descriptors it holds. Gear Fifth reads both once, as it starts, and keeps
its own copy of each descriptor that is the write end of a pipe. A background
job's supervisor gets neither, so that the job outlives the command it started in.
"""

from __future__ import annotations

import errno
import fcntl
import os
import re
import secrets
import signal
import stat
import struct
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

VARIABLE = "GEARFIFTH_RUN"
DESCRIPTORS = "GEARFIFTH_RUN_FDS"
# How many runs deep markers are passed on, which bounds the variables' length.
DEPTH = 8
TOKEN = re.compile(r"[0-9a-f]{32}")


def carries(strings, entry: bytes) -> bool:
    """Whether a process's environment strings carry a run's marker entry
    (``GEARFIFTH_RUN=token``): the variable's value lists the tokens of the runs it
    is inside."""
    name, _, token = entry.partition(b"=")
    prefix = name + b"="
    return any(
        string.startswith(prefix) and token in string[len(prefix) :].split(b" ")
        for string in strings
    )


def _inherited() -> tuple[tuple[str, ...], tuple[int, ...]]:
    tokens = [word for word in os.environ.get(VARIABLE, "").split() if TOKEN.fullmatch(word)]
    descriptors = []
    for word in os.environ.get(DESCRIPTORS, "").split()[:DEPTH]:
        try:
            fd = int(word)
            if (
                fd > 2
                and stat.S_ISFIFO(os.fstat(fd).st_mode)
                and fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE == os.O_WRONLY
            ):
                # A copy of its own, which nothing in this process closes or reuses.
                descriptors.append(os.dup(fd))
        except (ValueError, OSError):
            continue
    return tuple(tokens[: DEPTH - 1]), tuple(descriptors)


# Read as this Gear Fifth starts, while what it inherited is still as it was.
_INHERITED = _inherited()


def inherited() -> tuple[tuple[str, ...], tuple[int, ...]]:
    """The markers of the runs this Gear Fifth is inside: their tokens, and its own
    copies of their descriptors."""
    return _INHERITED


def passed_on(env: dict) -> tuple[dict, tuple[int, ...]]:
    """env and descriptors for a process that is not a command run of its own, such
    as an MCP server: the markers of the runs this Gear Fifth is inside, so that it
    ends with them; none when this Gear Fifth runs inside no command."""
    tokens, descriptors = inherited()
    result = {key: value for key, value in env.items() if key not in {VARIABLE, DESCRIPTORS}}
    if tokens:
        result[VARIABLE] = " ".join(tokens)
    if descriptors:
        result[DESCRIPTORS] = " ".join(str(fd) for fd in descriptors)
    return result, descriptors


class Marker:
    """The marker of one command run. Close it once the run has been cleaned up."""

    def __init__(self):
        self.token = secrets.token_hex(16)
        self.entry = f"{VARIABLE}={self.token}".encode()
        self._lock = threading.Lock()
        self._read, self._write = os.pipe()
        os.set_blocking(self._read, False)
        # On Linux both ends share this inode number; on macOS it identifies the
        # read end, and a holder of the write end names it as the pipe's peer.
        self.pipe = os.fstat(self._read).st_ino

    @property
    def descriptor(self) -> int:
        """The write end, for the command to inherit."""
        if self._write is None:
            raise ValueError("The marker was already handed to a command")
        return self._write

    def environment(self, env: dict, descriptors: tuple[int, ...] = ()) -> dict:
        """env for a command of this run: this run's token, then those of the runs
        this Gear Fifth is inside, and the numbers of the marker descriptors that
        the command gets."""
        result = {**env, VARIABLE: " ".join((self.token, *inherited()[0]))}
        result.pop(DESCRIPTORS, None)
        if descriptors:
            result[DESCRIPTORS] = " ".join(str(fd) for fd in descriptors)
        return result

    def launched(self) -> None:
        """Drop Gear Fifth's own copy of the write end once the command holds it."""
        with self._lock:
            if self._write is not None:
                os.close(self._write)
                self._write = None

    def held(self) -> bool:
        """Whether some process other than Gear Fifth may still hold the write end."""
        with self._lock:
            if self._read is None:
                return False
            if self._write is not None:
                # Not handed over yet, or the launch failed: look by the pipe anyway.
                return True
            try:
                # Nothing should write here; a process that keeps writing still holds it.
                for _ in range(16):
                    if not os.read(self._read, 65536):
                        return False
            except OSError:
                pass
            return True

    def close(self) -> None:
        with self._lock:
            for fd in (self._read, self._write):
                if fd is not None:
                    os.close(fd)
            self._read = self._write = None


def procargs_environment(data: bytes) -> list[bytes]:
    """The environment strings of a macOS KERN_PROCARGS2 record.

    The record holds the argument count, the executable path, padding, the
    arguments and then the environment, each string ending in a NUL byte.
    """
    if len(data) < 4:
        return []
    count = int.from_bytes(data[:4], sys.byteorder)
    position = data.find(b"\0", 4)
    if position < 0:
        return []
    while position < len(data) and data[position] == 0:
        position += 1
    for _ in range(count):
        end = data.find(b"\0", position)
        if end < 0:
            return []
        position = end + 1
    strings = []
    while position < len(data):
        end = data.find(b"\0", position)
        if end <= position:
            break
        strings.append(data[position:end])
        position = end + 1
    return strings


# While a process is in the middle of exec, its environment cannot be read for a
# millisecond or two: macOS answers EIO or EINVAL, and Linux shows it empty. A
# launcher that starts the real program with a second exec, as python.org's Python
# on macOS does a few milliseconds in, can be there just as the command that
# started it ends, and so can a child the command started last. A process that
# cannot be read yet is read again until this many seconds after the scan began;
# counting it as unmarked would let it keep running.
EXEC_WAIT = 0.25


class Window:
    """What one look has waited for. A process that cannot be read yet is read again
    for ``EXEC_WAIT`` seconds from the first time this look found it so, and then
    left out: a look that surveys for many jobs waits for each such process once,
    not once per job. Other waits of the look (jobs.JobStore._recovering) end by
    ``until`` in all."""

    def __init__(self, wait: float = 0.0):
        self.unreadable: dict[int, float] = {}
        self.until = time.monotonic() + wait


def _read(pids, read, window: Window | None = None) -> dict:
    """``read(pid)`` for each process. It is None for a process that cannot be read
    yet; that one is read again, every millisecond, for ``EXEC_WAIT`` seconds (see
    Window), and is otherwise left out. Every decision that a process belongs to a
    run or to a job goes through here."""
    values = {}
    window = window if window is not None else Window()
    while pids:
        later = []
        for pid in pids:
            value = read(pid)
            if value is not None:
                values[pid] = value
                continue
            now = time.monotonic()
            if now < window.unreadable.setdefault(pid, now) + EXEC_WAIT:
                later.append(pid)
        if not later:
            break
        pids = later
        time.sleep(0.001)
    return values


def _scan(pids, verdict) -> set[int]:
    """The processes for which ``verdict(pid)`` is true. It is None for a process
    that cannot be read yet; that one is read again (see _read)."""
    return {pid for pid, value in _read(pids, verdict).items() if value}


class ProcScanner:
    """This user's processes that carry a marker, read from a Linux /proc."""

    def __init__(self, root: Path = Path("/proc")):
        self.root = Path(root)

    def processes(self) -> list[int]:
        """This user's processes."""
        try:
            entries = list(os.scandir(self.root))
        except OSError:
            return []
        pids = []
        for item in entries:
            if not item.name.isdigit():
                continue
            try:
                if item.stat(follow_symlinks=False).st_uid == os.geteuid():
                    pids.append(int(item.name))
            except OSError:
                continue
        return pids

    def marked(self, entry: bytes, pipe: int | None) -> set[int]:
        link = f"pipe:[{pipe}]"

        def verdict(pid):
            folder = self.root / str(pid)
            if pipe is not None and self._holds(folder, link):
                return True
            strings = self._environment(folder)
            return None if strings is None else carries(strings, entry)

        return _scan(self.processes(), verdict)

    @staticmethod
    def _environment(folder: Path) -> list[bytes] | None:
        """The environment strings of the process in ``folder``; None while it is in
        the middle of exec."""
        try:
            data = (folder / "environ").read_bytes()
        except OSError:
            return []
        if data:
            return data.split(b"\0")
        # During exec the environment reads as empty: the new program's is not set
        # up yet (its end is 0 in stat), or the read met the old program's as it
        # went. Only a process that ended, or one whose environment is empty (its
        # start and end are equal), has none.
        try:
            text = (folder / "stat").read_text()
            fields = text[text.rindex(")") + 2 :].split()
            state, start, end = fields[0], int(fields[47]), int(fields[48])
        except (OSError, ValueError, IndexError):
            return []
        if state in "ZXx" or (end and start == end):
            return []
        return None

    @staticmethod
    def _holds(folder: Path, link: str) -> bool:
        try:
            with os.scandir(folder / "fd") as descriptors:
                for descriptor in descriptors:
                    try:
                        if os.readlink(descriptor.path) == link:
                            return True
                    except OSError:
                        continue
        except OSError:
            return False
        return False

    @staticmethod
    def _holds_file(folder: Path, anchor) -> bool:
        number, device, inode, offset = anchor
        try:
            held = os.stat(folder / "fd" / str(number))
            if (held.st_dev, held.st_ino) != (device, inode):
                return False
            fields = (folder / "fdinfo" / str(number)).read_text().split()
            return fields[fields.index("pos:") + 1] == str(offset)
        except (OSError, ValueError, IndexError):
            return False

    def boot(self) -> str | None:
        try:
            return (self.root / "sys" / "kernel" / "random" / "boot_id").read_text().strip()
        except OSError:
            return None

    def _stat(self, folder: Path) -> tuple[int, str] | None:
        """The process group and start time (field 22, in clock ticks since boot) of
        /proc/PID/stat; the fields after the program name, which may hold spaces."""
        try:
            fields = (folder / "stat").read_text().rpartition(")")[2].split()
            return int(fields[2]), fields[19]
        except (OSError, ValueError, IndexError):
            return None

    def started(self, pid: int) -> str | None:
        found = self._stat(self.root / str(pid))
        return found[1] if found else None

    def survey(self, entry: bytes, anchor, window=None) -> dict[int, tuple[int, str, bool]]:
        """For each of this user's processes: its group, its start and whether it
        carries the marker variable or holds the anchor file at its number. One in
        the middle of exec is read again (see _read)."""

        def read(pid):
            folder = self.root / str(pid)
            stat_line = self._stat(folder)
            if stat_line is None:
                return ()  # It ended.
            if anchor is not None and self._holds_file(folder, anchor):
                return (*stat_line, True)
            strings = self._environment(folder)
            if strings is None:
                return None
            return (*stat_line, carries(strings, entry))

        found = _read(self.processes(), read, window)
        return {pid: value for pid, value in found.items() if value}


class DarwinScanner:
    """This user's processes that carry a marker, read through libproc and sysctl."""

    PROC_UID_ONLY = 4
    PROC_PIDLISTFDS = 1
    # struct proc_bsdinfo, whose second field is the process status, and whose
    # pbi_pgid follows twelve integers, the 16 and 32 bytes of the program's names
    # and pbi_nfiles.
    PROC_PIDTBSDINFO, BSDINFO_SIZE, STATUS_AT, SZOMB, PGID_AT = 3, 136, 4, 5, 100
    PROC_PIDFDPIPEINFO = 6
    PROX_FDTYPE_PIPE = 6
    # struct pipe_fdinfo: struct proc_fileinfo (24 bytes), then struct pipe_info,
    # whose struct vinfo_stat (136 bytes) is followed by the pipe's own handle and
    # its peer's handle.
    PIPE_FDINFO_SIZE = 184
    HANDLES_AT = 24 + 136
    CTL_KERN, KERN_ARGMAX, KERN_PROCARGS2 = 1, 8, 49
    # kern.proc.pid gives a struct kinfo_proc, whose extern_proc's p_stat follows a
    # 16-byte union, two pointers and p_flag.
    KERN_PROC, KERN_PROC_PID, KINFO_PROC_SIZE, P_STAT_AT = 14, 1, 648, 36
    # struct proc_uniqidentifierinfo: a 16-byte UUID, then p_uniqueid, a number that
    # no other process gets until the system restarts.
    PROC_PIDUNIQIDENTIFIERINFO, UNIQUE_SIZE, UNIQUE_AT = 17, 56, 16
    # struct vnode_fdinfo: struct proc_fileinfo, whose fi_offset follows two 32-bit
    # fields, 24 bytes in all, then struct vinfo_stat, which starts with vst_dev (32
    # bits), vst_mode and vst_nlink, then vst_ino.
    PROC_PIDFDVNODEINFO, VNODE_FDINFO_SIZE, OFFSET_AT, DEV_AT, INO_AT = 1, 176, 8, 24, 32

    def __init__(self):
        import ctypes

        self.ctypes = ctypes
        library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        self.listpids = library.proc_listpids
        self.listpids.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int]
        self.listpids.restype = ctypes.c_int
        self.pidinfo = library.proc_pidinfo
        self.pidinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_uint64,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        self.pidinfo.restype = ctypes.c_int
        self.pidfdinfo = library.proc_pidfdinfo
        self.pidfdinfo.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_void_p,
            ctypes.c_int,
        ]
        self.pidfdinfo.restype = ctypes.c_int
        self.sysctl = library.sysctl
        self.sysctl.argtypes = [
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        self.sysctl.restype = ctypes.c_int
        self.sysctlbyname = library.sysctlbyname
        self.sysctlbyname.argtypes = [
            ctypes.c_char_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        self.sysctlbyname.restype = ctypes.c_int
        value = ctypes.c_int(0)
        size = ctypes.c_size_t(ctypes.sizeof(value))
        mib = (ctypes.c_int * 2)(self.CTL_KERN, self.KERN_ARGMAX)
        if self.sysctl(mib, 2, ctypes.byref(value), ctypes.byref(size), None, 0) != 0:
            raise OSError("kern.argmax is unavailable")
        self.argmax = max(value.value, 4096)

    def processes(self) -> list[int]:
        ctypes, uid = self.ctypes, os.geteuid()
        size = self.listpids(self.PROC_UID_ONLY, uid, None, 0)
        while size > 0:
            count = size // 4 + 256
            buffer = (ctypes.c_int * count)()
            filled = self.listpids(self.PROC_UID_ONLY, uid, buffer, ctypes.sizeof(buffer))
            if filled < ctypes.sizeof(buffer):
                return [pid for pid in buffer[: max(0, filled) // 4] if pid > 0]
            size = ctypes.sizeof(buffer) * 2
        return []

    def marked(self, entry: bytes, pipe: int | None) -> set[int]:
        ctypes = self.ctypes
        arguments = ctypes.create_string_buffer(self.argmax)
        pipe_info = ctypes.create_string_buffer(self.PIPE_FDINFO_SIZE)

        def verdict(pid):
            holds = self._holds(pid, pipe, pipe_info) if pipe is not None else False
            if holds:
                return True
            strings = self._environment(pid, arguments)
            if strings is None:
                return None
            return True if carries(strings, entry) else None if holds is None else False

        return _scan(self.processes(), verdict)

    def _holds(self, pid: int, pipe: int, pipe_info) -> bool | None:
        """Whether ``pid`` holds the pipe; None while that cannot be read yet."""
        ctypes = self.ctypes
        size = self.pidinfo(pid, self.PROC_PIDLISTFDS, 0, None, 0)
        if size <= 0:
            return None if self._in_exec(pid) else False
        listing = ctypes.create_string_buffer(size + 8 * 64)
        filled = self.pidinfo(pid, self.PROC_PIDLISTFDS, 0, listing, len(listing))
        if filled <= 0:
            return None if self._in_exec(pid) else False
        raw = ctypes.string_at(listing, filled)
        for offset in range(0, filled - filled % 8, 8):
            fd, kind = struct.unpack_from("=iI", raw, offset)
            if kind != self.PROX_FDTYPE_PIPE:
                continue
            got = self.pidfdinfo(pid, fd, self.PROC_PIDFDPIPEINFO, pipe_info, self.PIPE_FDINFO_SIZE)
            if got != self.PIPE_FDINFO_SIZE:
                continue
            handles = struct.unpack_from(
                "=QQ", ctypes.string_at(pipe_info, self.PIPE_FDINFO_SIZE), self.HANDLES_AT
            )
            if pipe in handles:
                return True
        return False

    def _environment(self, pid: int, buffer) -> list[bytes] | None:
        """The environment strings of ``pid``; None while it is in the middle of exec."""
        ctypes = self.ctypes
        mib = (ctypes.c_int * 3)(self.CTL_KERN, self.KERN_PROCARGS2, pid)
        size = ctypes.c_size_t(len(buffer))
        if self.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0) != 0:
            # During exec the answer is EIO, or for a shorter moment EINVAL. EINVAL
            # is also the answer for a process that ended, a zombie among them,
            # which has nothing left to read; only one that has not ended is in the
            # middle of exec.
            if ctypes.get_errno() in (errno.EIO, errno.EINVAL) and self._running(pid):
                return None
            return []
        return procargs_environment(ctypes.string_at(buffer, size.value))

    def boot(self) -> str | None:
        """This system start: kern.bootsessionuuid, made once per boot. Not
        kern.boottime, which the kernel moves when the calendar clock is set."""
        ctypes = self.ctypes
        value = ctypes.create_string_buffer(64)
        size = ctypes.c_size_t(64)
        if self.sysctlbyname(b"kern.bootsessionuuid", value, ctypes.byref(size), None, 0) != 0:
            return None
        return value.value.decode("ascii", "replace") or None

    def started(self, pid: int) -> str | None:
        info = self.ctypes.create_string_buffer(self.UNIQUE_SIZE)
        got = self.pidinfo(pid, self.PROC_PIDUNIQIDENTIFIERINFO, 0, info, self.UNIQUE_SIZE)
        if got != self.UNIQUE_SIZE:
            return None
        return str(struct.unpack_from("=Q", info.raw, self.UNIQUE_AT)[0])

    def _group(self, pid: int, info) -> int | None:
        if (
            self.pidinfo(pid, self.PROC_PIDTBSDINFO, 0, info, self.BSDINFO_SIZE)
            != self.BSDINFO_SIZE
        ):
            return None
        return struct.unpack_from("=I", info.raw, self.PGID_AT)[0]

    def _holds_file(self, pid: int, anchor, info) -> bool | None:
        """Whether ``pid`` holds the anchor; None while that cannot be read yet."""
        number, device, inode, offset = anchor
        got = self.pidfdinfo(pid, number, self.PROC_PIDFDVNODEINFO, info, self.VNODE_FDINFO_SIZE)
        if got != self.VNODE_FDINFO_SIZE:
            # No such descriptor, or a process that ended, holds nothing.
            return None if self._in_exec(pid) else False
        held = (
            struct.unpack_from("=I", info.raw, self.DEV_AT)[0],
            struct.unpack_from("=Q", info.raw, self.INO_AT)[0],
            struct.unpack_from("=q", info.raw, self.OFFSET_AT)[0],
        )
        return held == (device & 0xFFFFFFFF, inode, offset)

    def survey(self, entry: bytes, anchor, window=None) -> dict[int, tuple[int, str, bool]]:
        """For each of this user's processes: its group, its start and whether it
        carries the marker variable or holds the anchor file at its number. One that
        cannot be read yet, as in the middle of exec, is read again (see _read)."""
        ctypes = self.ctypes
        arguments = ctypes.create_string_buffer(self.argmax)
        bsd = ctypes.create_string_buffer(self.BSDINFO_SIZE)
        vnode = ctypes.create_string_buffer(self.VNODE_FDINFO_SIZE)

        def read(pid):
            group = self._group(pid, bsd)
            start = self.started(pid) if group is not None else None
            if group is None or start is None:
                return None if self._in_exec(pid) else ()  # () when it ended.
            held = self._holds_file(pid, anchor, vnode) if anchor is not None else False
            if held:
                return (group, start, True)
            strings = self._environment(pid, arguments)
            if strings is None:
                return None
            if carries(strings, entry):
                return (group, start, True)
            return None if held is None else (group, start, False)

        found = _read(self.processes(), read, window)
        return {pid: value for pid, value in found.items() if value}

    def _running(self, pid: int) -> bool:
        """Whether ``pid`` is a process that has not ended."""
        info = self.ctypes.create_string_buffer(self.BSDINFO_SIZE)
        got = self.pidinfo(pid, self.PROC_PIDTBSDINFO, 0, info, self.BSDINFO_SIZE)
        if got == self.BSDINFO_SIZE:
            return struct.unpack_from("=I", info.raw, self.STATUS_AT)[0] != self.SZOMB
        # libproc refuses a zombie, and for a moment a process in the middle of exec;
        # the process table tells them apart.
        ctypes = self.ctypes
        record = ctypes.create_string_buffer(self.KINFO_PROC_SIZE)
        size = ctypes.c_size_t(self.KINFO_PROC_SIZE)
        mib = (ctypes.c_int * 4)(self.CTL_KERN, self.KERN_PROC, self.KERN_PROC_PID, pid)
        if self.sysctl(mib, 4, record, ctypes.byref(size), None, 0) != 0 or not size.value:
            return False
        return record.raw[self.P_STAT_AT] != self.SZOMB

    def _in_exec(self, pid: int) -> bool:
        """After a libproc call failed: whether ``pid`` is in the middle of exec. The
        call then fails with ESRCH for a moment; EBADF (no such descriptor), EPERM
        (one this user may not look at) and an ended process are lasting answers."""
        return self.ctypes.get_errno() == errno.ESRCH and self._running(pid)


_scanner = None
_scanner_ready = False
_scanner_lock = threading.Lock()


def default_scanner():
    """The scanner for this platform, or None where processes cannot be inspected."""
    global _scanner, _scanner_ready
    with _scanner_lock:
        if not _scanner_ready:
            _scanner_ready = True
            try:
                if sys.platform == "darwin":
                    _scanner = DarwinScanner()
                elif Path("/proc/self/fd").is_dir():
                    _scanner = ProcScanner()
            except (OSError, AttributeError):
                _scanner = None
        return _scanner


def find(marker: Marker, scanner=None) -> set[int]:
    """This user's processes, other than Gear Fifth itself, that carry the marker."""
    scanner = scanner if scanner is not None else default_scanner()
    if scanner is None:
        return set()
    pipe = marker.pipe if marker.held() else None
    try:
        found = scanner.marked(marker.entry, pipe)
    except Exception:
        # Other processes change while they are read; a failed look stops nothing.
        return set()
    found.discard(os.getpid())
    return found


# A background job's processes, after its supervisor is gone
#
# The supervisor records an Owner as the job starts. Without the supervisor, a
# process is taken for the job's only on proof:
#
# - it is the job's command: the same process ID and start (the never reused
#   unique ID on macOS, the start time on Linux), since the same system start;
# - it carries the run's marker variable (where its environment can be read);
# - it holds the job's anchor: the open file that the job's processes inherit at
#   the recorded number, of a file in the job's folder, which no other file shares
#   a device and inode with while it exists, at a random offset that only that
#   open file has: a process that opens the file by name gets its own, at 0; or
# - it is in the job's process group, which the command leads, while one of those
#   above is in that group: a group ID is not given to another group while any
#   process is in it.
#
# Nothing else is ever signalled. A process that left the group and both closed
# the anchor and dropped or hides the variable is not found, as with the marker.


@dataclass(frozen=True)
class Owner:
    token: str
    anchor: tuple[int, int, int, int] | None = None
    pid: int | None = None
    start: str | None = None
    boot: str | None = None

    def as_dict(self) -> dict:
        return {
            "token": self.token,
            "anchor": list(self.anchor) if self.anchor else None,
            "pid": self.pid,
            "start": self.start,
            "boot": self.boot,
        }

    @classmethod
    def from_dict(cls, value: dict) -> Owner:
        anchor = value.get("anchor")
        if not TOKEN.fullmatch(str(value.get("token", ""))):
            raise ValueError("A job's owner record has no marker")
        if anchor is not None and not (
            isinstance(anchor, list) and len(anchor) == 4 and all(type(n) is int for n in anchor)
        ):
            raise ValueError("A job's anchor record is damaged")
        pid = value.get("pid")
        if pid is not None and (type(pid) is not int or pid <= 1):
            raise ValueError("A job's process record is damaged")
        return cls(
            token=value["token"],
            anchor=tuple(anchor) if anchor else None,
            pid=pid,
            start=None if value.get("start") is None else str(value["start"]),
            boot=None if value.get("boot") is None else str(value["boot"]),
        )

    @property
    def entry(self) -> bytes:
        return f"{VARIABLE}={self.token}".encode()


def owned(owner: Owner, scanner=None, window: Window | None = None) -> set[int]:
    """This user's processes, other than Gear Fifth itself, proven to be the job's."""
    scanner = scanner if scanner is not None else default_scanner()
    if scanner is None:
        return set()
    try:
        if owner.boot is not None and scanner.boot() != owner.boot:
            return set()  # Everything the job ran ended with the system.
        survey = scanner.survey(owner.entry, owner.anchor, window)
    except Exception:
        return set()
    proven = {
        pid
        for pid, (_group, start, marked) in survey.items()
        if marked or (pid == owner.pid and owner.start is not None and start == owner.start)
    }
    if owner.pid is not None and any(survey[pid][0] == owner.pid for pid in proven):
        proven |= {pid for pid, (group, *_) in survey.items() if group == owner.pid}
    proven.discard(os.getpid())
    return proven


def stop_owned(
    owner: Owner, *, timeout: float = 1.0, scanner=None, kill=os.kill, window=None
) -> list[int]:
    """Stop every process proven to be the job's; return those still running.
    ``window`` is the look's, if one stops it (see Window)."""
    refused: set[int] = set()
    until = time.monotonic() + timeout
    window = window if window is not None else Window()
    found = owned(owner, scanner, window)
    while found - refused:
        for pid in sorted(found - refused):
            try:
                kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                refused.add(pid)
        time.sleep(0.02)
        found = owned(owner, scanner, window)
        if time.monotonic() >= until:
            break
    return sorted(found)


@dataclass
class Leftovers:
    """Processes a command left running: those stopped and those still running."""

    stopped: list[int] = field(default_factory=list)
    running: list[int] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.stopped or self.running)

    def as_dict(self) -> dict:
        return {"stopped": list(self.stopped), "running": list(self.running)}

    def note(self) -> str:
        """The line the command's result carries; empty when nothing was left."""
        lines = []
        if self.stopped:
            lines.append(
                f"[{_count(self.stopped)} this command left running "
                f"{'was' if len(self.stopped) == 1 else 'were'} stopped "
                f"({_ids(self.stopped)}). Use the background tool for work that must keep "
                "running after a command.]"
            )
        if self.running:
            lines.append(f"[{self.warning()}]")
        return "\n".join(lines)

    def warning(self) -> str:
        """One plain line for the user about what could not be stopped."""
        one = len(self.running) == 1
        return (
            f"Gear Fifth could not stop {_count(self.running)} this command started; "
            f"{'it is' if one else 'they are'} still running ({_ids(self.running)})"
        )


# The process IDs in the lines Leftovers.note writes, which differ on every run.
NOTE_IDS = re.compile(
    r"^(\[(?:\d+ process(?:es)? this command left running (?:was|were) stopped|Gear Fifth "
    r"could not stop \d+ process(?:es)? this command started; (?:it is|they are) still "
    r"running)) \(PIDs? \d+(?:, \d+)*\)",
    re.MULTILINE,
)


def without_ids(text: str) -> str:
    """A command's output without the process IDs of Gear Fifth's notes, so that two
    runs that did the same compare equal."""
    return NOTE_IDS.sub(r"\1", text)


def _count(pids) -> str:
    return "1 process" if len(pids) == 1 else f"{len(pids)} processes"


def _ids(pids) -> str:
    return ("PID " if len(pids) == 1 else "PIDs ") + ", ".join(str(pid) for pid in pids)


def stop(
    marker: Marker, group: int | None = None, *, timeout: float = 1.0, scanner=None, kill=os.kill
) -> Leftovers:
    """Stop every process that carries the marker; report those outside ``group``.

    Members of the command's own process group are stopped with the group, so
    they are not reported. Selection is by the marker alone.
    """
    seen: dict[int, int | None] = {}
    refused: set[int] = set()
    deadline = time.monotonic() + timeout

    def note_group(pids):
        for pid in pids:
            if pid not in seen:
                try:
                    seen[pid] = os.getpgid(pid)
                except ProcessLookupError:
                    # It ended by itself before Gear Fifth stopped it, as a member
                    # of the command's group still exiting does: not reported.
                    pass
                except OSError:
                    seen[pid] = None

    found = find(marker, scanner)
    while found:
        note_group(found)
        for pid in sorted(found - refused):
            try:
                kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:
                refused.add(pid)
        if found <= refused:
            break
        time.sleep(0.02)
        found = find(marker, scanner)
        if time.monotonic() >= deadline:
            break
    note_group(found)
    outside = {pid for pid, pgid in seen.items() if group is None or pgid != group}
    return Leftovers(stopped=sorted(outside - found), running=sorted(outside & found))
