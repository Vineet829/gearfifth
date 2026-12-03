"""Whether compiling a search pattern stays within a memory and a time bound.

The regex module builds counted repeats out when it compiles a pattern: {m,n}
however it is written (with spaces and comments in verbose mode, nested, behind
fuzzy constraints), in C code that holds the interpreter, so nothing inside Gear
Fifth's own process can stop it once it starts. A pattern is therefore compiled
first in a separate Python process whose resident memory and processor time are
read every POLL_SECONDS and which is stopped at MAX_MEMORY above its starting size or
after MAX_SECONDS of processor time; only a pattern that compiled there within both is
compiled here. The time counts from when the process has the pattern, and only while
it runs: on a busy machine a process waits for the processor, and that wait is no
cost of the pattern.
Matching needs no such trial: every line has its own time limit, and a match stays
in a few megabytes within it. A verdict is remembered for the process.
"""

from __future__ import annotations

import ctypes
import os
import select
import subprocess
import sys
import threading
import time

MAX_MEMORY = 64 << 20  # resident bytes the trial compile may add
MAX_SECONDS = 1.0  # processor time the trial compile may take
START_SECONDS = 30.0  # time the trial interpreter may take to start on a loaded machine
WAIT_SECONDS = 30.0  # time the trial compile may wait for the processor on a loaded machine
POLL_SECONDS = 0.002
MAX_VERDICTS = 512
# The trial: say "ready" once regex is imported, read the pattern, compile it, say how.
TRIAL = (
    "import sys, regex\n"
    "out = sys.stdout\n"
    "out.write('r'); out.flush()\n"
    "pattern = sys.stdin.read()\n"
    "try:\n"
    "    regex.compile(pattern)\n"
    "except RecursionError:\n"
    "    out.write('R')\n"
    "except regex.error:\n"
    "    out.write('e')\n"
    "else:\n"
    "    out.write('c')\n"
    "out.flush()\n"
)
COSTLY = (
    "The regular expression is too costly to compile: a trial compile in a separate "
    "process needed more than {limit}, and was stopped. Its {{m,n}} counts, also nested "
    "or written with spaces in verbose mode, make the regex module build out many copies; "
    "use smaller counts, or * and +. Nothing was searched."
)
INVALID = "Invalid regular expression"
NESTED = "Invalid regular expression: groups nest too deeply"
UNTRIED = "The regular expression could not be tried in a separate process ({reason}); nothing was searched"
BUSY = "the computer was too busy to try it in time"

_verdicts: dict[str, str | None] = {}
_lock = threading.Lock()


class _RUsageInfoV0(ctypes.Structure):
    _fields_ = [("uuid", ctypes.c_uint8 * 16)] + [
        (name, ctypes.c_uint64)
        for name in (
            "user_time",
            "system_time",
            "pkg_idle_wkups",
            "interrupt_wkups",
            "pageins",
            "wired_size",
            "resident_size",
            "phys_footprint",
            "proc_start_abstime",
            "proc_exit_abstime",
        )
    ]


def _libproc():
    if sys.platform != "darwin":
        return None
    try:
        library = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        library.proc_pid_rusage.argtypes = [ctypes.c_int, ctypes.c_int, ctypes.c_void_p]
        library.proc_pid_rusage.restype = ctypes.c_int
        return library
    except (OSError, AttributeError):
        return None


_LIBPROC = _libproc()
_PAGE = os.sysconf("SC_PAGE_SIZE") if hasattr(os, "sysconf") else 4096
_TICKS = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100


class _Timebase(ctypes.Structure):
    _fields_ = [("numer", ctypes.c_uint32), ("denom", ctypes.c_uint32)]


def _mach_seconds() -> float:
    """Seconds per unit of macOS's process times, which count in mach absolute time."""
    timebase = _Timebase()
    try:
        if _LIBPROC is not None and _LIBPROC.mach_timebase_info(ctypes.byref(timebase)) == 0:
            if timebase.denom:
                return timebase.numer / timebase.denom / 1e9
    except AttributeError:
        pass
    return 1e-9


_MACH_SECONDS = _mach_seconds()


def resident(pid: int) -> int | None:
    """Bytes of memory that process pid uses now: macOS's resident size or physical
    footprint, whichever is larger; Linux's resident pages; else ps."""
    if _LIBPROC is not None:
        info = _RUsageInfoV0()
        if _LIBPROC.proc_pid_rusage(pid, 0, ctypes.byref(info)) == 0:
            return max(info.resident_size, info.phys_footprint)
    try:
        with open(f"/proc/{pid}/statm", "rb") as stream:
            return int(stream.read().split()[1]) * _PAGE
    except (OSError, ValueError, IndexError):
        pass
    try:
        shown = subprocess.run(
            ["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True, timeout=5
        ).stdout.strip()
        return int(shown) * 1024 if shown else None
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def processor_seconds(pid: int) -> float | None:
    """Seconds of processor time, user and system, that process pid has used; None
    where they cannot be read."""
    if _LIBPROC is not None:
        info = _RUsageInfoV0()
        if _LIBPROC.proc_pid_rusage(pid, 0, ctypes.byref(info)) == 0:
            return (info.user_time + info.system_time) * _MACH_SECONDS
    try:
        with open(f"/proc/{pid}/stat", "rb") as stream:
            # The fields after the program's name, which may hold spaces: utime, stime.
            fields = stream.read().rpartition(b")")[2].split()
        return (int(fields[11]) + int(fields[12])) / _TICKS
    except (OSError, ValueError, IndexError):
        return None


def _read_byte(stream, deadline: float) -> bytes:
    remaining = max(0.0, deadline - time.monotonic())
    ready, _, _ = select.select([stream], [], [], remaining)
    return os.read(stream.fileno(), 1) if ready else b""


def trial(pattern: str, stats: dict | None = None) -> str | None:
    """Compile pattern in a separate process within the bounds; None when it compiled,
    else the line that says why it is refused. Not remembered; see check. ``stats``,
    when given, receives the most memory the compile added and its processor seconds
    (seconds of the clock where those cannot be read)."""
    stats = {} if stats is None else stats
    stats.update(peak=0, seconds=0.0)
    try:
        child = subprocess.Popen(
            [sys.executable, "-I", "-c", TRIAL],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
    except OSError as error:
        return UNTRIED.format(reason=error.strerror or type(error).__name__)
    try:
        if _read_byte(child.stdout, time.monotonic() + START_SECONDS) != b"r":
            return UNTRIED.format(reason="its interpreter did not start")
        start = resident(child.pid) or 0
        ran = processor_seconds(child.pid)
        child.stdin.write(pattern.encode("utf-8", "surrogatepass"))
        child.stdin.close()
        began = time.monotonic()
        while True:
            ready, _, _ = select.select([child.stdout], [], [], POLL_SECONDS)
            waited = time.monotonic() - began
            now = processor_seconds(child.pid) if ran is not None else None
            stats["seconds"] = waited if now is None else max(0.0, now - ran)
            if ready:
                outcome = os.read(child.stdout.fileno(), 1)
                return {b"c": None, b"e": INVALID, b"R": NESTED}.get(
                    outcome, UNTRIED.format(reason="it ended without an answer")
                )
            used = (resident(child.pid) or start) - start
            stats["peak"] = max(stats["peak"], used)
            if used > MAX_MEMORY:
                return COSTLY.format(limit=f"{MAX_MEMORY >> 20} MB of memory")
            if stats["seconds"] > MAX_SECONDS:
                return COSTLY.format(limit=f"{MAX_SECONDS:g} second")
            if waited > WAIT_SECONDS:
                return UNTRIED.format(reason=BUSY)
    finally:
        if child.poll() is None:
            child.kill()
        child.wait()
        for stream in (child.stdin, child.stdout):
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def check(pattern: str) -> str | None:
    """trial(pattern), remembered for the process: None when the pattern may be
    compiled here, else the line that refuses it. A failure to start the trial is
    not remembered, so a later call tries again."""
    with _lock:
        if pattern in _verdicts:
            return _verdicts[pattern]
    verdict = trial(pattern)
    if verdict is not None and verdict.startswith(UNTRIED.split("{")[0]):
        return verdict
    with _lock:
        if len(_verdicts) >= MAX_VERDICTS:
            _verdicts.pop(next(iter(_verdicts)))
        _verdicts[pattern] = verdict
    return verdict
