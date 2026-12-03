"""The reader process: documents are parsed outside Gear Fifth's own process, with limits.

The indexer reads each file's bytes itself (without following links) and sends
them to a reader process, which parses them and sends back passages. The
reader is a long-lived child (``python -m gearfifth.docstore.reader``), so a
folder of small files does not pay for a new process per file, and it is
replaced whenever it fails. A damaged or enormous file can therefore cost only
its own time limit, and it is listed as left out with a plain reason.

Limits on the reader process, set once its modules are loaded:

- **Time:** READ_SECONDS per file; then the process group is killed.
- **Memory:** on Linux, an address-space limit (RLIMIT_AS) of twice
  READER_MEMORY; where the system does not enforce one (macOS), the process
  ends itself once its peak resident size or, on macOS, its peak physical
  footprint (which counts memory the system compressed or swapped out)
  passes READER_MEMORY.
- **Output:** a reply larger than MAX_REPLY_BYTES is refused; extracted text is
  capped at MAX_TEXT_BYTES per file.
- **No files and no network:** the reader may hold only its three standard
  streams (RLIMIT_NOFILE of 3, also as the hard limit), so it cannot open a
  file or a socket, nor can any program it might start; it cannot write a file
  (RLIMIT_FSIZE of 0). It needs neither: it gets the bytes on standard input.

Frames: a request is a big-endian u32 header length and u64 data length, the
JSON header ({"kind", "name"}), then the data; a reply is a u64 length and the
JSON reply. A new reader first sends the reply {"ready": true}; one that does not
is an error for the whole refresh, not a reason to leave files out.
"""

from __future__ import annotations

import functools
import io
import json
import os
import selectors
import signal
import struct
import subprocess
import sys
import threading
import time
import zipfile
from pathlib import Path

from ..protocol import GearFifthError
from . import kinds
from .formats import (
    Unreadable,
    read_csv,
    read_email,
    read_html,
    read_markdown,
    read_mbox,
    read_text,
)
from .office import read_docx, read_epub, read_opendocument, read_pptx, read_xlsx
from .passages import split
from .pdf import prepare as prepare_pdf
from .pdf import read_pdf

MAX_REPLY_BYTES = 4 * kinds.MAX_TEXT_BYTES  # JSON escapes, locations and headings included
MEMORY_EXIT = 86  # the exit status of a reader that passed its memory limit
REQUEST = struct.Struct(">IQ")
REPLY = struct.Struct(">Q")
POLL_SECONDS = 0.1  # how often a wait looks at the cancel event
START_SECONDS = 20.0  # for a reader process to load its modules and say it is ready
READY = b'{"ready":true}'

READERS = {
    "text": read_text,
    "code": read_text,
    "markdown": read_markdown,
    "html": read_html,
    "csv": read_csv,
    "email": read_email,
    "mbox": read_mbox,
    "docx": read_docx,
    "xlsx": read_xlsx,
    "pptx": read_pptx,
    "odt": read_opendocument,
    "ods": read_opendocument,
    "odp": read_opendocument,
    "epub": read_epub,
    "pdf": read_pdf,
}

TIMED_OUT = f"took longer than {int(kinds.READ_SECONDS)} s to read"
TOO_MUCH_MEMORY = f"needs more than {kinds.megabytes(kinds.READER_MEMORY)} of memory to read"
STOPPED = "the reader stopped while reading it; the file may be damaged"


def read_document(kind: str, name: str, data: bytes) -> dict:
    """Parse one file's bytes into passages; the reply sent back to the indexer."""
    reader = READERS.get(kind)
    if reader is None:
        return {"ok": False, "reason": "not a kind of document docs mode reads"}
    try:
        document = reader(data, name)
        pieces = split(document.units)
    except Unreadable as error:
        return {"ok": False, "reason": error.reason}
    except MemoryError:
        return {"ok": False, "reason": TOO_MUCH_MEMORY}
    except Exception:
        return {"ok": False, "reason": f"damaged or not a valid {kinds.DISPLAY[kind]} file"}
    return {
        "ok": True,
        "title": document.title,
        "truncated": document.truncated,
        "passages": [[piece.location, piece.head, piece.text] for piece in pieces],
    }


# --- The reader process -----------------------------------------------------------------------

WARM_UP_MESSAGE = (
    b"From: A <a@example.test>\r\nTo: =?utf-8?q?B=C3=A9?= <b@example.test>\r\n"
    b"Subject: =?iso-8859-1?q?R=E9sum=E9?=\r\nDate: Mon, 2 Mar 2026 10:00:00 +0000\r\n"
    b'MIME-Version: 1.0\r\nContent-Type: multipart/mixed; boundary="b"\r\n\r\n'
    b"--b\r\nContent-Type: text/plain; charset=iso-8859-1\r\n"
    b"Content-Transfer-Encoding: quoted-printable\r\n\r\nCaf=E9\r\n"
    b"--b\r\nContent-Type: text/html; charset=utf-8\r\nContent-Transfer-Encoding: base64\r\n\r\n"
    b"PHA+aGk8L3A+\r\n"
    b"--b\r\nContent-Type: application/octet-stream\r\n"
    b"Content-Disposition: attachment; filename*=utf-8''r%C3%A9.bin\r\n\r\nx\r\n--b--\r\n"
)


WARM_UP_WORD = (
    '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
    "<w:body><w:p><w:r><w:t>x</w:t></w:r></w:p></w:body></w:document>"
)


def _load_everything() -> None:
    """Import every module parsing may load later; afterwards no file can be opened."""
    import encodings
    import importlib
    import pkgutil

    for module in pkgutil.iter_modules(encodings.__path__):
        try:
            importlib.import_module(f"encodings.{module.name}")
        except Exception:  # codecs of other platforms, such as mbcs
            pass
    read_document("email", "warm-up.eml", WARM_UP_MESSAGE)
    read_document("html", "warm-up.html", b"<meta charset='latin-1'><h1>T</h1><p>\xe9</p>")
    read_document("csv", "warm-up.csv", b"a;b\n1;2\n")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as package:
        package.writestr("word/document.xml", WARM_UP_WORD)
    read_document("docx", "warm-up.docx", archive.getvalue())
    prepare_pdf()  # pypdf is imported here, in the reader process only


def _limit_memory() -> bool:
    """Set the address-space limit; False where the system cannot enforce one."""
    import resource

    if not sys.platform.startswith("linux"):
        return False
    limit = 2 * kinds.READER_MEMORY
    try:
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    except (ValueError, OSError):
        return False
    return True


_RUSAGE_INFO_V4 = 4  # struct rusage_info_v4 (<sys/resource.h>): a 16-byte UUID, then
_RUSAGE_COUNTERS = 35  # 35 counters of 64 bits; ri_lifetime_max_phys_footprint
_LIFETIME_MAX_FOOTPRINT = 2 + 28  # is the 29th, after the UUID's two words


def _peak_footprint() -> int:
    """macOS: this process's peak physical footprint in bytes, else 0.

    The footprint counts the pages the system has compressed or swapped out; the
    resident size does not, so on a machine short of memory a reader could pass
    its limit without its resident size ever doing so.
    """
    usage = _proc_pid_rusage()
    if usage is None:
        return 0
    import ctypes

    info = (ctypes.c_uint64 * (2 + _RUSAGE_COUNTERS))()
    if usage(os.getpid(), _RUSAGE_INFO_V4, ctypes.byref(info)) != 0:
        return 0
    return info[_LIFETIME_MAX_FOOTPRINT]


@functools.cache
def _proc_pid_rusage():
    if sys.platform != "darwin":
        return None
    import ctypes

    try:
        usage = ctypes.CDLL(None).proc_pid_rusage
    except (OSError, AttributeError):
        return None
    usage.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_void_p)
    return usage


def _end_if_over_memory() -> None:
    """End this process as over its memory limit when its peak use passed it."""
    import resource

    # ru_maxrss is the peak, in bytes on macOS and in kilobytes elsewhere.
    scale = 1 if sys.platform == "darwin" else 1024
    resident = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * scale
    if max(resident, _peak_footprint()) > kinds.READER_MEMORY:
        os._exit(MEMORY_EXIT)


def _watch_memory() -> None:
    while True:
        _end_if_over_memory()
        time.sleep(0.05)


def _confine() -> None:
    import resource

    signal.signal(signal.SIGXFSZ, signal.SIG_IGN)  # a write fails instead of ending the reader
    for limit, value in (
        (resource.RLIMIT_CORE, 0),
        (resource.RLIMIT_FSIZE, 0),
        (resource.RLIMIT_NOFILE, 3),
    ):
        try:
            resource.setrlimit(limit, (value, value))
        except (ValueError, OSError):
            pass


def _probe() -> dict:
    """What the reader process can reach; for status and tests."""
    import socket

    def refused(action) -> bool:
        try:
            action()
        except OSError:
            return True
        return False

    def network():
        socket.socket(socket.AF_INET, socket.SOCK_STREAM).close()

    def files():
        os.close(os.open("/dev/null", os.O_RDONLY))

    return {"ok": True, "network_refused": refused(network), "files_refused": refused(files)}


def _read_exactly(fd: int, count: int) -> bytes | None:
    chunks, remaining = [], count
    while remaining:
        chunk = os.read(fd, min(remaining, 1 << 20))
        if not chunk:
            return None
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view[: 1 << 20])
        view = view[written:]


def serve() -> None:
    """The reader process's loop: one request at a time until standard input closes."""
    import socket  # noqa: F401 - loaded now for the probe, before files are refused

    # Replies go to a copy of standard output; standard output itself is pointed at
    # standard error, so a stray print can never corrupt a reply.
    replies = os.dup(1)
    os.dup2(2, 1)
    _load_everything()
    watched = not _limit_memory()  # macOS: no address-space limit, so a watcher
    if watched:
        _end_if_over_memory()  # the first look loads ctypes while files can still be opened
        threading.Thread(target=_watch_memory, name="memory-watch", daemon=True).start()
    _confine()
    _write_all(replies, REPLY.pack(len(READY)) + READY)
    while True:
        head = _read_exactly(0, REQUEST.size)
        if head is None:
            return
        header_size, data_size = REQUEST.unpack(head)
        header = _read_exactly(0, header_size)
        data = _read_exactly(0, data_size) if data_size else b""
        if header is None or data is None:
            return
        # Should the indexer be gone and a parse never end, the alarm ends this process.
        signal.setitimer(signal.ITIMER_REAL, kinds.READ_SECONDS + 5)
        try:
            request = json.loads(header)
            if request.get("kind") == "probe":
                reply = _probe()
            else:
                reply = read_document(str(request.get("kind")), str(request.get("name")), data)
        except MemoryError:
            reply = {"ok": False, "reason": TOO_MUCH_MEMORY}
        except Exception:
            reply = {"ok": False, "reason": STOPPED}
        signal.setitimer(signal.ITIMER_REAL, 0)
        # A read that passed the limit and ended between two looks of the watcher is
        # refused as the watcher refuses it, never answered as if it fitted.
        if watched:
            _end_if_over_memory()
        del data
        try:
            # "replace": a lone surrogate from a damaged name or header becomes "?".
            body = json.dumps(reply, ensure_ascii=False, separators=(",", ":")).encode(
                "utf-8", "replace"
            )
        except MemoryError:
            body = json.dumps({"ok": False, "reason": TOO_MUCH_MEMORY}).encode()
        _write_all(replies, REPLY.pack(len(body)) + body)


# --- The indexer's side -----------------------------------------------------------------------


class Cancelled(Exception):
    """The cancel event was set while a file was being read."""


class _Failed(Exception):
    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


def command() -> list[str]:
    """How the reader process is started. Tests replace it."""
    return [sys.executable, "-B", "-s", "-m", "gearfifth.docstore.reader"]


def _environment() -> dict[str, str]:
    # The reader imports Gear Fifth from the same place as this process, never from
    # the folder it was started in (PYTHONSAFEPATH, and the folder is "/").
    source = str(Path(__file__).resolve().parents[2])
    environment = {
        "PYTHONPATH": source,
        "PYTHONSAFEPATH": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "PYTHONUNBUFFERED": "1",
    }
    if "PYTHONHOME" in os.environ:
        environment["PYTHONHOME"] = os.environ["PYTHONHOME"]
    return environment


class _Reader:
    """One reader process, started when first needed and replaced after a failure."""

    def __init__(self):
        self.process: subprocess.Popen | None = None

    def _start(self) -> None:
        try:
            self.process = subprocess.Popen(
                command(),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                cwd="/",
                env=_environment(),
                start_new_session=True,
                close_fds=True,
            )
        except OSError as error:
            raise GearFifthError("io", f"Cannot start the document reader: {error}") from error
        os.set_blocking(self.process.stdin.fileno(), False)
        os.set_blocking(self.process.stdout.fileno(), False)

    def _ready(self, cancel) -> None:
        deadline = time.monotonic() + START_SECONDS
        try:
            (size,) = REPLY.unpack(self._receive(REPLY.size, deadline, cancel))
            if size == len(READY) and self._receive(size, deadline, cancel) == READY:
                return
        except _Failed:
            pass
        except Cancelled:
            self.stop()
            raise
        status = self.process.poll()
        self.stop()
        detail = f"it exited with status {status}" if status is not None else "it did not answer"
        raise GearFifthError(
            "io", f"The document reader ({' '.join(command())}) could not start: {detail}"
        )

    def stop(self) -> None:
        process, self.process = self.process, None
        if process is None:
            return
        # Only a process not yet waited for: after a wait its ID may belong to another.
        if process.poll() is None:
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        for stream in (process.stdin, process.stdout):
            try:
                stream.close()
            except OSError:
                pass
        process.wait()

    def end_input(self) -> None:
        """Close the process's input: a reader that is not busy then exits."""
        if self.process is not None:
            try:
                self.process.stdin.close()
            except OSError:
                pass

    def _wait(self, fd: int, event: int, deadline: float, cancel) -> None:
        with selectors.DefaultSelector() as selector:
            selector.register(fd, event)
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise _Failed(TIMED_OUT)
                if selector.select(min(POLL_SECONDS, remaining)):
                    return

    def _send(self, data: bytes, deadline: float, cancel) -> None:
        fd = self.process.stdin.fileno()
        view = memoryview(data)
        while view:
            self._wait(fd, selectors.EVENT_WRITE, deadline, cancel)
            try:
                written = os.write(fd, view[: 1 << 16])
            except BlockingIOError:
                continue
            except (BrokenPipeError, ConnectionResetError):
                raise _Failed(self._gone()) from None
            view = view[written:]

    def _receive(self, count: int, deadline: float, cancel) -> bytes:
        fd = self.process.stdout.fileno()
        chunks, remaining = [], count
        while remaining:
            self._wait(fd, selectors.EVENT_READ, deadline, cancel)
            try:
                chunk = os.read(fd, min(remaining, 1 << 20))
            except BlockingIOError:
                continue
            if not chunk:
                raise _Failed(self._gone())
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _gone(self) -> str:
        """Why the process ended: its memory limit, or a failure."""
        try:
            status = self.process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            return STOPPED
        return TOO_MUCH_MEMORY if status == MEMORY_EXIT else STOPPED

    def request(self, header: dict, data: bytes, cancel=None) -> dict:
        if self.process is None or self.process.poll() is not None:
            self.stop()
            self._start()
            self._ready(cancel)
        deadline = time.monotonic() + kinds.READ_SECONDS
        encoded = json.dumps(header).encode("utf-8")
        try:
            self._send(REQUEST.pack(len(encoded), len(data)) + encoded, deadline, cancel)
            self._send(data, deadline, cancel)
            (size,) = REPLY.unpack(self._receive(REPLY.size, deadline, cancel))
            if size > MAX_REPLY_BYTES:
                raise _Failed("its text is too large to keep")
            reply = json.loads(self._receive(size, deadline, cancel))
        except _Failed as failure:
            self.stop()
            return {"ok": False, "reason": failure.reason}
        except Cancelled:
            self.stop()
            raise
        except (ValueError, UnicodeError):
            self.stop()
            return {"ok": False, "reason": STOPPED}
        if not isinstance(reply, dict):
            return {"ok": False, "reason": STOPPED}
        return reply


class ReaderPool:
    """A few reader processes shared by the threads that read files for one refresh."""

    def __init__(self, size: int):
        self._free = [_Reader() for _ in range(max(1, size))]
        self._all = list(self._free)
        self._lock = threading.Condition()

    def read(self, kind: str, name: str, data: bytes, cancel=None) -> dict:
        with self._lock:
            while not self._free:
                self._lock.wait()
            reader = self._free.pop()
        try:
            return reader.request({"kind": kind, "name": name}, data, cancel)
        finally:
            with self._lock:
                self._free.append(reader)
                self._lock.notify()

    def probe(self) -> dict:
        return self.read("probe", "", b"")

    def close(self) -> None:
        """End every reader process: each gets a second to exit, then it is killed."""
        for reader in self._all:
            reader.end_input()
        deadline = time.monotonic() + 1
        for reader in self._all:
            if reader.process is not None:
                try:
                    reader.process.wait(timeout=max(0, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    pass
            reader.stop()


def pool_size() -> int:
    return max(1, min(4, (os.cpu_count() or 2) // 2))


if __name__ == "__main__":
    serve()
