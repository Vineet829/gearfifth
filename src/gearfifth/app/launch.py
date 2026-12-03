"""``gearfifth-app`` started from a terminal gives the prompt back at once.

The command starts the app as its own process (a new session, input from nothing,
its output to ``~/.gearfifth/logs/app.log``), waits until the app says its window
is up, and returns without printing anything. When the app ends before that, the
terminal gets one plain line and a non-zero exit status. Started any other way (by
the system's app launcher, from a script or a test), the command runs the app as
before. No Qt here: the terminal's side never loads it.
"""

from __future__ import annotations

import os
import select
import subprocess
import sys
import time
from pathlib import Path

from ..execution.storage import open_private, private_directory
from ..protocol import GearFifthError

LOG = Path(".gearfifth") / "logs" / "app.log"
SHOWN_LOG = "~/.gearfifth/logs/app.log"
# The descriptor the started app writes to once its window is shown. Set only by
# the terminal's side for the process it starts; never a setting.
READY = "GEARFIFTH_APP_READY_FD"
WAIT_SECONDS = 15.0  # a window not up by then is still starting: the prompt comes back
LOG_LIMIT = 1_000_000  # a larger log starts again empty

_ready: int | None = None


def from_terminal() -> bool:
    """Typed in an interactive terminal: input and output are both a terminal."""
    try:
        return os.isatty(0) and os.isatty(1)
    except OSError:
        return False


def log_path(home: Path | None = None) -> Path:
    return Path(Path.home() if home is None else home) / LOG


def open_log(home: Path | None = None) -> tuple[int, int]:
    """The log, private (0600 in a 0700 folder), opened for appending; and its size
    before this start, so a failure's own lines can be found."""
    path = log_path(home)
    private_directory(path.parent)
    fd = open_private(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND)
    size = os.fstat(fd).st_size
    if size > LOG_LIMIT:
        os.ftruncate(fd, 0)
        size = 0
    return fd, size


def app_command(argv: list[str]) -> list[str]:
    return [sys.executable, "-m", "gearfifth.app.main", *argv]


def start_detached(argv: list[str], home: Path | None = None) -> int:
    """Start the app on its own and wait until its window is up: 0, and nothing
    printed. A start that fails says so in one line on standard error."""
    try:
        log, offset = open_log(home)
    except (OSError, GearFifthError) as error:
        reason = error.message if isinstance(error, GearFifthError) else error.strerror
        print(
            f"Gear Fifth did not open: its log {SHOWN_LOG} cannot be written ({reason}).",
            file=sys.stderr,
        )
        return 1
    reader, writer = os.pipe()
    try:
        child = subprocess.Popen(
            app_command(argv),
            stdin=subprocess.DEVNULL,
            stdout=log,
            stderr=log,
            start_new_session=True,
            pass_fds=(writer,),
            env={**os.environ, READY: str(writer)},
        )
    except OSError as error:
        os.close(reader)
        print(f"Gear Fifth did not open: {error.strerror or error}.", file=sys.stderr)
        return 1
    finally:
        os.close(writer)
        os.close(log)
    try:
        if _wait_for_window(reader):
            return 0
    finally:
        os.close(reader)
    try:
        status = child.wait(timeout=5)
    except subprocess.TimeoutExpired:
        status = None
    print(_failure(status, log_path(home), offset), file=sys.stderr)
    return status if isinstance(status, int) and status > 0 else 1


def _wait_for_window(reader: int) -> bool:
    """True once the app says its window is up, or while it still runs at the end of
    the wait; False when it ends first (the pipe closes without a word)."""
    deadline = time.monotonic() + WAIT_SECONDS
    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            return True
        ready, _, _ = select.select([reader], [], [], left)
        if ready:
            return bool(os.read(reader, 16))


def _failure(status: int | None, path: Path, offset: int) -> str:
    """One plain line: why the app ended, when it said so, and where its output is."""
    said = ""
    try:
        with open(path, "rb") as stream:
            stream.seek(offset)
            lines = stream.read().decode("utf-8", "replace").splitlines()
        own = [line.strip() for line in lines if line.strip().startswith("Gear Fifth app:")]
        said = own[-1].removeprefix("Gear Fifth app:").strip() if own else ""
    except OSError:
        pass
    if said:
        why = said
    elif status is None:
        why = "it stopped answering before its window opened"
    elif status < 0:
        why = f"it was ended by signal {-status} before its window opened"
    else:
        why = f"it ended with exit status {status} before its window opened"
    return f"Gear Fifth did not open: {why}. Its output is in {SHOWN_LOG}."


def take_ready() -> None:
    """In the started app: keep the descriptor to report on, out of the environment
    its own children get, and not passed on to them."""
    global _ready
    value = os.environ.pop(READY, "")
    if not value.isdigit():
        return
    try:
        os.set_inheritable(int(value), False)
    except OSError:
        return
    _ready = int(value)


def window_is_up() -> None:
    """Tell the terminal's side the window is shown; it then gives the prompt back."""
    global _ready
    if _ready is None:
        return
    try:
        os.write(_ready, b"up")
        os.close(_ready)
    except OSError:
        pass
    _ready = None
