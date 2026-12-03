"""``gearfifth-app`` typed in a terminal: the prompt comes back at once and nothing
is printed, while the app runs on in its own session with its output in its log;
a start that fails says so in one line. Run from a pseudo-terminal on the
offscreen platform, so no window reaches the display.

The app's runtime is pointed at a closed loopback port (9), so nothing is sent to
any model server. Skipped without the app's Qt packages and off POSIX systems.
"""

import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytest.importorskip("PySide6.QtWebEngineWidgets", reason="the app's Qt packages are not installed")
pty = pytest.importorskip("pty", reason="pseudo-terminals are a POSIX feature")

from gearfifth.app import launch  # noqa: E402

CLOSED = "http://127.0.0.1:9/v1"  # nothing listens there


def typed(tmp_path, *, platform="offscreen"):
    """Run ``gearfifth-app`` as typed in a terminal; its status, what it printed,
    the seconds until the prompt came back, and the app's folder and home."""
    home = tmp_path / "home"
    project = tmp_path / "project"
    home.mkdir()
    project.mkdir()
    env = {key: value for key, value in os.environ.items() if key != launch.READY}
    env.update(HOME=str(home), QT_QPA_PLATFORM=platform)
    command = [
        sys.executable,
        "-m",
        "gearfifth.app.main",
        "--workspace",
        str(project),
        "--provider",
        "openai-compatible",
        "--endpoint",
        CLOSED,
        "--model",
        "none",
    ]
    primary, secondary = pty.openpty()
    printed = bytearray()

    def read():
        # Read while the command runs: a terminal's output can be gone once the
        # last process on its side has closed it.
        while True:
            try:
                chunk = os.read(primary, 4096)
            except OSError:  # the other side is closed
                return
            if not chunk:
                return
            printed.extend(chunk)

    reader = threading.Thread(target=read, daemon=True)
    reader.start()
    began = time.monotonic()
    try:
        shell = subprocess.Popen(
            command, stdin=secondary, stdout=secondary, stderr=secondary, env=env, cwd=project
        )
        os.close(secondary)
        status = shell.wait(timeout=60)
        took = time.monotonic() - began
        reader.join(timeout=5)
    finally:
        os.close(primary)
    return status, printed.decode(errors="replace"), took, project, home


def started_app(project):
    """The process id of the app started for ``project``, found by its folder."""
    listing = subprocess.run(
        ["ps", "-axo", "pid=,command="], capture_output=True, text=True, check=True
    ).stdout
    for line in listing.splitlines():
        pid, _, command = line.strip().partition(" ")
        if "gearfifth.app.main" in command and str(project) in command:
            return int(pid)
    return None


def stop(pid):
    """End the app this test started, with its own children (its session)."""
    try:
        os.killpg(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return
        time.sleep(0.05)
    os.killpg(pid, signal.SIGKILL)


def test_typed_in_a_terminal_the_prompt_comes_back_silent_while_the_app_runs_on(tmp_path):
    status, printed, took, project, home = typed(tmp_path)
    app = started_app(project)
    try:
        assert status == 0 and printed == ""
        # The prompt is back once the window is up: about 0.6 s here, 1 s from cold
        # caches; the bound leaves room for a busy machine.
        assert took < 3
        assert app is not None
        # The app is in its own session, not the terminal's, and keeps running.
        assert os.getsid(app) == app
        time.sleep(1)
        os.kill(app, 0)
        # Its output goes to its private log.
        log = launch.log_path(home)
        assert log.is_file() and oct(log.stat().st_mode & 0o777) == oct(0o600)
        assert oct(log.parent.stat().st_mode & 0o777) == oct(0o700)
    finally:
        if app is not None:
            stop(app)


def test_the_prompt_comes_back_as_soon_as_the_window_is_up():
    """The terminal's side returns as soon as the app reports its window: the wait
    is the app's own start, never a fixed delay."""
    reader, writer = os.pipe()
    os.write(writer, b"up")
    began = time.monotonic()
    assert launch._wait_for_window(reader) is True
    assert time.monotonic() - began < 1
    os.close(reader)
    os.close(writer)
    # A start that ends without a word: the pipe closes, the wait ends at once.
    reader, writer = os.pipe()
    os.close(writer)
    began = time.monotonic()
    assert launch._wait_for_window(reader) is False
    assert time.monotonic() - began < 1
    os.close(reader)


def test_a_start_that_fails_says_so_in_one_line_and_a_non_zero_status(tmp_path):
    # A display system Qt does not have: the app ends before its window is up.
    status, printed, took, project, _ = typed(tmp_path, platform="no-such-platform")
    app = started_app(project)
    if app is not None:
        stop(app)
    lines = [line for line in printed.splitlines() if line.strip()]
    assert status != 0
    assert len(lines) == 1 and lines[0].startswith("Gear Fifth did not open: ")
    assert lines[0].endswith("Its output is in ~/.gearfifth/logs/app.log.")


def test_not_typed_in_a_terminal_the_app_runs_as_before(monkeypatch):
    monkeypatch.setattr(os, "isatty", lambda fd: False)
    assert launch.from_terminal() is False
    monkeypatch.setattr(os, "isatty", lambda fd: True)
    assert launch.from_terminal() is True


def test_the_help_says_where_the_output_goes():
    from gearfifth.app.main import app_parser

    assert "~/.gearfifth/logs/app.log" in app_parser().format_help().replace("\n", " ")


def test_the_help_says_the_app_needs_the_app_extra_and_how_to_install_it():
    from gearfifth.app.main import app_parser

    shown = " ".join(app_parser().format_help().split())
    assert "needs the app extra" in shown
    command = (
        'uv tool install --reinstall "gearfifth[app] @ git+https://github.com/Vineet829/gearfifth"'
    )
    assert command in shown
    assert command in Path(__file__).parents[2].joinpath("README.md").read_text()
