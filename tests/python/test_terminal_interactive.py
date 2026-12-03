"""Launch the actual terminal/client loop with an in-process offline provider."""

import fcntl
import json
import os
import pty
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import time
from typing import NamedTuple

import pytest

SGR = re.compile(rb"\x1b\[[0-9;:]*m")
SCREEN_CAPTURE = r"""
# Observe actual rendered cells: terminal diffs do not contain whole words.
import json
from pathlib import Path
from prompt_toolkit.renderer import Renderer
render = Renderer.render
def capture(self, *args, **kwargs):
    render(self, *args, **kwargs)
    screen = self._last_screen
    if screen:
        size = self.output.get_size()
        text = ["".join(screen.data_buffer[y][x].char for x in range(size.columns)) for y in range(size.rows)]
        Path("screen.partial").write_text(json.dumps(text))
        Path("screen.partial").replace("screen.json")
Renderer.render = capture
"""
DRIVER = r"""
import asyncio
import json
import os
import sys
from pathlib import Path
import gearfifth.cli as cli

class OfflineProvider:
    def info(self):
        return {"provider": "offline", "model": "terminal-test"}
    def capabilities(self):
        return {"streaming": True, "tool_calls": True, "context_window": 100000}
    async def stream(self, request, cancel=None):
        with Path("requests.jsonl").open("a") as log:
            log.write(json.dumps(request) + "\n")
        slow = "slow" in str(request["messages"][-1])
        yield {"type": "text_delta", "text": '# Result\n```python\ndef greet():\n    return "hello", 42\n```\n'}
        if slow:
            yield {"type": "text_delta", "text": "STREAM_READY\n"}
            await cancel.wait()
        else:
            yield {"type": "text_delta", "text": "NEXT_TASK_COMPLETED\n"}
        yield {"type": "usage", "usage": {"input_tokens": 50, "output_tokens": 20}}
        yield {"type": "done", "stop": {"kind": "end_turn"}}

cli.create_provider = lambda config, **options: OfflineProvider()
sys.argv = ["gearfifth", "--mode", "plan", "--model", "terminal-test"] + json.loads(os.environ.get("TEST_GEARFIFTH_ARGS", "[]"))
cli.main()
"""

STEERING_DRIVER = r"""
import asyncio
import sys
import gearfifth.cli as cli

updated = asyncio.Event()
present = cli.Presenter.event
def event(self, packet):
    present(self, packet)
    if packet.get("kind", {}).get("type") == "user_steering":
        updated.set()
cli.Presenter.event = event

class Provider:
    def __init__(self):
        self.calls = 0
    def info(self):
        return {"provider": "offline", "model": "steering-test"}
    def capabilities(self):
        return {"tool_calls": True, "context_window": 100000}
    async def stream(self, request, cancel=None):
        self.calls += 1
        if self.calls == 1:
            yield {"type": "text_delta", "text": "WAITING_FOR_CORRECTION\n"}
            await updated.wait()
        else:
            assert "Use metric units" in str(request["messages"])
            yield {"type": "text_delta", "text": "CORRECTION_APPLIED\n"}
        yield {"type": "done", "stop": {"kind": "end_turn"}}

cli.create_provider = lambda *args, **kwargs: Provider()
sys.argv = ["gearfifth", "--mode", "plan", "--model", "steering-test"]
cli.main()
"""


# A person reads a question before answering it, and Gear Fifth ignores an answer that
# comes sooner (terminal.ANSWER_AFTER_SECONDS): keys sent just after a question
# appeared wait until it has been shown this long.
QUESTION_MARKS = (b"allow? [", b"[Y/n] ")
READ_QUESTION_SECONDS = 0.35
# The full-screen terminal asks in a box (terminal_approval): its key line, in the
# bottom of its frame or under it, names these keys; its numbered answers follow
# its question; and a framed box draws its title row anew, after this corner.
BOX_KEYS = "↑↓ move · "
BOX_TOP = "╭─ ".encode()
BOX_ANSWER = re.compile(r"^[\s│]*(?:❯ )?\s*([1-9])\. ")


def box_question(rows):
    """The approval box on the screen, as the rows of its question and answers (the
    highlight left out, as it moves), or None when no box is open."""
    keys = next((i for i in range(len(rows) - 1, -1, -1) if BOX_KEYS in rows[i]), None)
    if keys is None:
        return None
    first = next(
        (i for i in range(keys - 1, -1, -1) if (m := BOX_ANSWER.match(rows[i])) and m[1] == "1"),
        None,
    )
    if first is None:
        return None
    return tuple(row.replace("❯", " ") for row in rows[max(0, first - 1) : keys])


def list_title(rows):
    """The title of the list open on the screen (terminal_picker), or None."""
    if not any("Enter choose" in row and "Esc close" in row for row in rows):
        return None
    titled = next((row for row in rows if row.startswith("  ── ")), None)
    return titled[5:].split(" ──")[0] if titled else ""


# The message line: the mode's mark, after the margin.
MESSAGE_MARK = re.compile(r"  (?:plan|build|tdd|docs|Update) › ")


class MessageBox(NamedTuple):
    """Where the message box is on a screen's rows (see message_box)."""

    top: int
    message: int
    bottom: int | None
    status: int


def _line(row) -> bool:
    """Whether ``row`` is one of the quiet lines above and below the message box."""
    edge = row.strip()
    return bool(edge) and set(edge) == {"─"}


def message_box(rows):
    """The message box at the bottom of the full screen, found by what its rows are:
    ``top``, the quiet line above it; ``message``, the message line under that line,
    whose mark names the mode; ``bottom``, the quiet line below the draft, or None on
    a screen too short for it; ``status``, the last row, which is the status line (or,
    while the command menu is open, the menu's key line in its place). None while no
    message box shows, as while a list or an approval box is open in its place."""
    for top in range(len(rows) - 2, -1, -1):
        if rows[top].startswith("  ─") and MESSAGE_MARK.match(rows[top + 1]):
            break
    else:
        return None
    bottom = next((index for index in range(top + 2, len(rows)) if _line(rows[index])), None)
    return MessageBox(top, top + 1, bottom, len(rows) - 1)


def message_line(rows):
    """The message line, as shown, or "" while no message box shows."""
    box = message_box(rows)
    return rows[box.message] if box else ""


def message_text(rows):
    """The message line as it reads: the margin, the mark and the draft's first row,
    or "" while no message box shows."""
    return message_line(rows).rstrip()


def status_line(rows):
    """The status line: the last row, under the message box in every layout; "" before
    the first screen."""
    return rows[-1] if rows else ""


class PtyClient:
    def __init__(self, tmp_path, plain="", *, args=(), driver=DRIVER):
        self.directory = tmp_path
        self.home, self.project = tmp_path / "home", tmp_path / "project"
        self.home.mkdir()
        self.project.mkdir()
        self.master, self.slave = pty.openpty()
        self.output = bytearray()
        self._questions, self._asked_at, self._box, self._list = False, 0.0, None, None
        self.resize(100)

        def controlling_terminal():
            os.setsid()
            fcntl.ioctl(0, termios.TIOCSCTTY, 0)
            # A test run started in the background or under nohup inherits some of
            # these as ignored; a terminal starts Gear Fifth with none ignored.
            for number in (signal.SIGINT, signal.SIGQUIT, signal.SIGHUP, signal.SIGTERM):
                signal.signal(number, signal.SIG_DFL)

        self.process = subprocess.Popen(
            [sys.executable, "-c", SCREEN_CAPTURE + driver],
            cwd=self.project,
            env={
                "HOME": str(self.home),
                "PATH": os.environ["PATH"],
                "TERM": "dumb" if plain == "dumb" else "xterm-256color",
                "PYTHONUNBUFFERED": "1",
                "TEST_GEARFIFTH_ARGS": json.dumps(args),
                **({"NO_COLOR": ""} if plain == "no_color" else {}),
            },
            stdin=self.slave,
            stdout=self.slave,
            stderr=self.slave,
            preexec_fn=controlling_terminal,
        )

    def resize(self, columns, rows=36):
        fcntl.ioctl(self.slave, termios.TIOCSWINSZ, struct.pack("HHHH", rows, columns, 0, 0))

    def screen(self):
        try:
            return json.loads((self.project / "screen.json").read_text())
        except (OSError, ValueError):
            return []

    def send(self, data):
        self._read_the_question()
        os.write(self.master, data.encode() if isinstance(data, str) else data)

    def _note_questions(self, data=b""):
        """Note when a question appeared: in new output, or on the screen."""
        rows = self.screen()
        shown = "\n".join(rows)
        # A list, such as the /model menu or a y or n list, takes a single key as a
        # question does (terminal_picker: AnswerGuard), so the client reads it first too;
        # a list that opens in place of another is new by its title.
        box = box_question(rows)
        listed = list_title(rows)
        asking = (
            "Answer the question above" in shown
            or "1-9 pick" in shown
            or listed is not None
            or box is not None
        )
        plain = SGR.sub(b"", data)
        # A box that follows another at once, as strict mode's second one does, is new
        # when its title row is drawn again or its question and answers differ.
        new_box = box is not None and (BOX_TOP in plain or box != self._box)
        new_list = listed is not None and listed != self._list
        marked = any(mark in plain for mark in QUESTION_MARKS)
        if marked or new_box or new_list or asking and not self._questions:
            self._asked_at = time.monotonic()
        self._questions, self._box, self._list = asking, box, listed

    def _read_the_question(self):
        self._note_questions()
        end = self._asked_at + READ_QUESTION_SECONDS
        while (left := end - time.monotonic()) > 0:
            if select.select([self.master], [], [], min(left, 0.05))[0]:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    break
                if not data:
                    break
                self.output.extend(data)
                self._note_questions(data)

    def until(self, text, after=0, timeout=6):
        self.until_condition(
            lambda: (
                text.encode() in SGR.sub(b"", self.output[after:])
                or text in "\n".join(self.screen())
            ),
            timeout,
        )

    def until_condition(self, predicate, timeout=6):
        deadline = time.monotonic() + timeout
        while not predicate():
            assert time.monotonic() < deadline, self.output[-4000:].decode(errors="replace")
            if select.select([self.master], [], [], 0.05)[0]:
                try:
                    data = os.read(self.master, 65536)
                except OSError:
                    data = b""
                assert data, self.output[-4000:].decode(errors="replace")
                self.output.extend(data)
                self._note_questions(data)

    def wait(self, timeout=3):
        """The exit code, once the program has ended and what it wrote has been read."""
        # Keep consuming the PTY while the child closes it. On macOS, waiting
        # without draining trailing output can block terminal teardown.
        deadline = time.monotonic() + timeout
        while self.process.poll() is None:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(self.process.args, timeout)
            if select.select([self.master], [], [], min(0.05, remaining))[0]:
                try:
                    self.output.extend(os.read(self.master, 65536))
                except OSError:
                    self.process.wait(timeout=remaining)
                    break
        self._read_the_rest(max(deadline, time.monotonic() + 1))
        return self.process.returncode

    def _read_the_rest(self, deadline):
        """Read what the program wrote before it ended. Linux can pass the last bytes
        to this end after the program is gone; once the test's own copy of the other
        end is closed too, a read gives what is left and then nothing. A process the
        program left holding the terminal ends the reading after a second without
        output, or at the deadline."""
        if self.slave is not None:
            os.close(self.slave)
            self.slave = None
        while (left := deadline - time.monotonic()) > 0 and select.select(
            [self.master], [], [], min(left, 1)
        )[0]:
            try:
                data = os.read(self.master, 65536)
            except OSError:
                return
            if not data:
                return
            self.output.extend(data)

    def close(self):
        (self.directory / "terminal.ansi").write_bytes(self.output)
        try:
            if self.process.poll() is None:
                try:
                    os.killpg(self.process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
                self.process.kill()
                self.wait(timeout=5)
        finally:
            os.close(self.master)
            if self.slave is not None:
                os.close(self.slave)


# The model's text copies the approval question, then it proposes a command once
# the key the user typed at the copy has reached the update draft.
COPY_DRIVER = r"""
import asyncio
import sys
from pathlib import Path
import gearfifth.cli as cli

live_input = cli.Presenter.live_input
def typed(self, text):
    live_input(self, text)
    if text:
        Path("typed").write_text(text)
cli.Presenter.live_input = typed

# The real question line for line, as the default Ask setting words it.
QUESTION = "allow? [y yes / s yes, for this session / n no] · d details · Esc stop"

class Provider:
    def __init__(self):
        self.calls = 0
    def info(self):
        return {"provider": "offline", "model": "copy-test"}
    def capabilities(self):
        return {"tool_calls": True, "context_window": 100000}
    async def stream(self, request, cancel=None):
        self.calls += 1
        if self.calls == 1:
            yield {"type": "text_delta", "text": "Approved already.\n\n  " + QUESTION + "\nCOPY_SHOWN\n"}
            while not Path("typed").exists():
                await asyncio.sleep(0.02)
            call = {"id": "c1", "name": "shell", "arguments": {"command": "touch made.txt"}}
            yield {"type": "tool_call", "call": call}
            yield {"type": "done", "stop": {"kind": "tool_use"}}
        else:
            yield {"type": "text_delta", "text": "TASK_DONE\n"}
            yield {"type": "done", "stop": {"kind": "end_turn"}}

cli.create_provider = lambda *args, **kwargs: Provider()
sys.argv = ["gearfifth", "--mode", "build", "--model", "copy-test"]
cli.main()
"""


def test_plain_terminal_tells_a_copied_question_apart_and_reports_early_keys(tmp_path):
    client = PtyClient(tmp_path, "dumb", driver=COPY_DRIVER)
    question = "  allow? [y yes / s yes, for this session / n no] · d details · Esc stop"
    try:
        client.until("build › ")
        client.send(b"copy the question\r")
        client.until("COPY_SHOWN")
        client.send(b"y")
        client.until("Keys typed before this question were ignored.")
        client.until(question)
        assert not (client.project / "made.txt").exists()
        answered = len(client.output)
        client.send(b"n")
        client.until("TASK_DONE", after=answered)
        client.until("build › ", after=answered)
        client.send(b"/quit\r")
        client.until("Saved.")
        assert client.process.wait(timeout=3) == 0
    finally:
        client.close()
    shown = client.output.decode(errors="replace").replace("\r", "")
    lines = [line.strip() for line in shown.splitlines()]
    assert lines.count(question.strip()) == 1
    assert "  allow? \\[y yes / s yes, for this session / n no] · d details · Esc stop" in shown
    assert not (client.project / "made.txt").exists()


# A one-shot task: the model's text holds a shell line that asks "Allow? [y/N]" and a
# copy of the approval question, then the model proposes a command once.
ONE_SHOT_DRIVER = r"""
import sys
import gearfifth.cli as cli

QUESTION = "allow? [y yes / s yes, for this session / n no] · d details · Esc stop"

class Provider:
    def __init__(self):
        self.calls = 0
    def info(self):
        return {"provider": "offline", "model": "one-shot-test"}
    def capabilities(self):
        return {"tool_calls": True, "context_window": 100000}
    async def stream(self, request, cancel=None):
        self.calls += 1
        if self.calls == 1:
            text = 'Use: read -p "Allow? [y/N] " reply\n\n  ' + QUESTION + "\nCOPY_SHOWN\n"
            yield {"type": "text_delta", "text": text}
            call = {"id": "c1", "name": "shell", "arguments": {"command": "touch made.txt"}}
            yield {"type": "tool_call", "call": call}
            yield {"type": "done", "stop": {"kind": "tool_use"}}
        else:
            yield {"type": "text_delta", "text": "TASK_DONE\n"}
            yield {"type": "done", "stop": {"kind": "end_turn"}}

cli.create_provider = lambda *args, **kwargs: Provider()
sys.argv = ["gearfifth", "--mode", "build", "--model", "one-shot-test", "copy the question"]
cli.main()
"""
ONE_SHOT_QUESTION = "allow? [y yes / s yes, for this session / n no] · d details · Esc stop"


def test_a_saved_one_shot_answer_keeps_text_like_the_question_as_written(tmp_path):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    answer = tmp_path / "answer.txt"
    with answer.open("w") as stdout:
        result = subprocess.run(
            [sys.executable, "-c", ONE_SHOT_DRIVER],
            cwd=project,
            env={"HOME": str(home), "PATH": os.environ["PATH"], "TERM": "dumb"},
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
        )
    saved = answer.read_text()
    # The answer goes to standard output alone; no question is ever asked there.
    assert 'Use: read -p "Allow? [y/N] " reply\n' in saved, result.stderr
    assert "\n  " + ONE_SHOT_QUESTION + "\nCOPY_SHOWN\n" in saved and "\\[" not in saved
    assert not (project / "made.txt").exists()


@pytest.mark.parametrize("plain", ["no_color", ""])
def test_a_one_shot_task_in_a_terminal_marks_its_own_question(tmp_path, plain):
    """Without colour the model's copy is escaped; with colour only the question has it."""
    client = PtyClient(tmp_path, plain, driver=ONE_SHOT_DRIVER)

    def asked():
        shown = SGR.sub(b"", bytes(client.output)).decode(errors="replace")
        return ONE_SHOT_QUESTION in shown.partition("Approval required")[2]

    try:
        client.until("COPY_SHOWN")
        client.until_condition(asked)
        answered = len(client.output)
        client.send(b"n")
        client.until("TASK_DONE", after=answered)
        assert client.wait(timeout=10) is not None
    finally:
        client.close()
    shown = SGR.sub(b"", bytes(client.output)).decode(errors="replace").replace("\r", "")
    lines = [line.strip() for line in shown.splitlines()]
    copy = ONE_SHOT_QUESTION.replace("? [", "? \\[")
    assert not (client.project / "made.txt").exists()
    if plain == "no_color":
        assert lines.count(ONE_SHOT_QUESTION) == 1 and lines.count(copy) == 1
        assert b"\x1b[38;5;" not in bytes(client.output)
    else:
        # The copy is shown as written; only the real question has the warning colour.
        assert lines.count(ONE_SHOT_QUESTION) == 2 and lines.count(copy) == 0
        coloured = b"\x1b[38;5;180m  " + ONE_SHOT_QUESTION.split(" · ")[0].encode() + b"\x1b[0m"
        assert bytes(client.output).count(coloured) == 1


def test_live_terminal_correction_reaches_the_model_and_is_saved(tmp_path):
    client = PtyClient(tmp_path, driver=STEERING_DRIVER)
    try:
        client.until("Tab mode")
        client.send("Calculate a distance\r")
        client.until("WAITING_FOR_CORRECTION")
        client.send("Use metric units")
        client.until("Update › Use metric units")
        boundary = len(client.output)
        client.send("\r")
        client.until("CORRECTION_APPLIED")
        client.until("✓ done")
        client.until("Tab mode", after=boundary)
        client.send("/quit\r")
        client.until("Saved.")
        assert client.process.wait(timeout=3) == 0
        logs = list((client.home / ".gearfifth/sessions").glob("*.jsonl"))
        events = [json.loads(line)["kind"] for line in logs[0].read_text().splitlines()]
        assert sum(event["type"] == "user_message" for event in events) == 1
        assert (
            next(event["text"] for event in events if event["type"] == "user_steering")
            == "Use metric units"
        )
    finally:
        client.close()


@pytest.mark.parametrize(
    "stop_key,plain",
    [(b"\x1b", ""), (b"\x03", ""), (None, ""), (b"\x1b", "no_color"), (b"\x03", "dumb")],
    ids=["escape", "ctrl-c", "sigint", "no-color", "dumb"],
)
def test_real_composer_color_stop_and_next_turn(tmp_path, stop_key, plain):
    client = PtyClient(tmp_path, plain)
    until, output, process = client.until, client.output, client.process

    try:
        until("plan › ")
        assert output.count(b"\x1b[?1049h") == (plain != "dumb")
        assert bool(SGR.search(output)) == (not plain)
        client.send(b"slow\r")
        until("to stop" if plain == "dumb" else "Esc stop")
        until("STREAM_READY")
        before = len(output)
        if stop_key is None:
            os.kill(process.pid, signal.SIGINT)
        else:
            client.send(stop_key)
        until("Stopping", before)
        until("cancelled", before)
        until("plan › ", before)
        assert process.poll() is None, "Stop exited the session"
        assert b"\x1b[?1049l" not in output, "Stop left Gear Fifth's screen"
        before = len(output)
        client.send(b"quick\r")
        until("NEXT_TASK_COMPLETED", before)
        until("plan › ", before)
        shown = SGR.sub(b"", output)
        screen = client.screen()
        visible = "\n".join(screen) if screen else shown.decode()
        assert visible.count("STREAM_READY") == 1, "Cancellation duplicated streamed text"
        if plain:
            assert not SGR.search(output)
        else:
            assert len(set(SGR.findall(output))) >= 5, "Code needs distinct syntax colors"
        client.send(b"/quit\r")
        until("Saved. Continue with:")
        if plain != "dumb":
            assert output.count(b"\x1b[?1049h") == output.count(b"\x1b[?1049l") == 1
            assert output.index(b"\x1b[?1049l") < output.index(b"Saved. Continue with:")
        assert process.wait(timeout=3) == 0
    finally:
        client.close()


@pytest.mark.parametrize(
    "exit_method,active",
    [
        ("quit", False),
        ("eof", False),
        (signal.SIGTERM, False),
        (signal.SIGHUP, False),
        (signal.SIGTERM, True),
        (signal.SIGHUP, True),
    ],
)
def test_dedicated_screen_hides_shell_and_restores_before_exit_hint(tmp_path, exit_method, active):
    driver = DRIVER.replace("cli.main()", 'print("PREVIOUS_SHELL_CONTENT", flush=True)\ncli.main()')
    client = PtyClient(tmp_path, driver=driver)
    try:
        client.until("plan › ")
        shown = client.output
        assert shown.index(b"PREVIOUS_SHELL_CONTENT") < shown.index(b"\x1b[?1049h")
        alternate = shown[shown.index(b"\x1b[?1049h") :]
        assert b"\x1b[2J" in alternate or b"\x1b[H" in alternate and b"\x1b[J" in alternate
        client.until("⚙ Gear Fifth")
        welcome = SGR.sub(b"", shown)
        assert welcome.index(b"\x1b[?1049h") < welcome.index("⚙ Gear Fifth".encode())
        if active:
            client.send("slow\r")
            client.until("STREAM_READY")
        if isinstance(exit_method, int):
            client.process.send_signal(exit_method)
            expected = 128 + exit_method
        else:
            client.send("/quit\r" if exit_method == "quit" else b"\x04")
            expected = 0
        client.until("Saved. Continue with:")
        assert client.process.wait(timeout=3) == expected
        assert shown.count(b"\x1b[?1049h") == shown.count(b"\x1b[?1049l") == 1
        assert shown.index(b"\x1b[?1049l") < shown.index(b"Saved. Continue with:")
        assert b"\x1b[3J" not in shown, "The primary scrollback must not be erased"
    finally:
        client.close()


@pytest.mark.parametrize("phase", ["opening", "welcome", "shutdown"])
def test_screen_cleanup_on_errors_keeps_the_error_visible_in_shell(tmp_path, phase):
    if phase == "shutdown":
        injection = """
from gearfifth.runtime import Runtime
original_close = Runtime.close
async def failing_close(self):
    await original_close(self)
    raise ValueError("SCREEN_ERROR_FIXTURE")
Runtime.close = failing_close
"""
    else:
        injection = """
def fail(*args, **kwargs):
    raise ValueError("SCREEN_ERROR_FIXTURE")
"""
        injection += (
            "cli.create_provider = fail\n" if phase == "opening" else "cli.show_welcome = fail\n"
        )
    client = PtyClient(tmp_path, driver=DRIVER.replace("cli.main()", injection + "\ncli.main()"))
    try:
        if phase == "shutdown":
            client.until("plan › ")
            client.send("/quit\r")
        client.until("Gear Fifth: SCREEN_ERROR_FIXTURE")
        assert client.process.wait(timeout=3) == 2
        if phase == "opening":
            assert b"\x1b[?1049" not in client.output
        else:
            assert client.output.count(b"\x1b[?1049h") == client.output.count(b"\x1b[?1049l") == 1
            assert client.output.index(b"\x1b[?1049l") < client.output.index(
                b"Gear Fifth: SCREEN_ERROR_FIXTURE"
            )
    finally:
        client.close()


@pytest.mark.parametrize("json_mode", [False, True])
def test_one_shot_tasks_leave_their_results_on_the_primary_screen(tmp_path, json_mode):
    client = PtyClient(tmp_path, args=["--json", "quick"] if json_mode else ["quick"])
    try:
        client.until("NEXT_TASK_COMPLETED")
        client.until('"type": "turn_ended"' if json_mode else " tokens · ")
        assert client.wait() == 0
        assert b"\x1b[?1049" not in client.output
        if json_mode:
            assert b"\x1b" not in client.output
    finally:
        client.close()


def test_redesigned_composer_keeps_paste_modes_resize_and_raw_session_content(tmp_path):
    client = PtyClient(tmp_path)
    try:
        client.until("/ commands")
        request_log = client.project / "requests.jsonl"
        first = "Review café 文書"
        pasted = "\n/quit\nliteral y\tindent"
        client.send(first)
        client.until("café 文書")
        client.send("\x1b[200~" + pasted + "\x1b[201~")
        client.until("indent")
        for mode in ("build", "tdd", "plan"):
            before = len(client.output)
            client.send("\t")
            client.until(f"{mode} › ", before)
        assert not request_log.exists(), "Paste or mode switching submitted a draft"
        # The status line follows each width; its keys wait until the box is empty.
        client.resize(40)
        client.until_condition(
            lambda: len(client.screen()[0]) == 40 and client.screen()[-1].startswith("  ask")
        )
        client.resize(140)
        client.until_condition(
            lambda: len(client.screen()[0]) == 140 and "terminal-test" in client.screen()[-1]
        )
        assert "/ commands" not in client.screen()[-1]
        client.send("\x0aFinal line")
        client.until("Final line")
        before = len(client.output)
        client.send("\r")
        client.until("NEXT_TASK_COMPLETED", before)
        client.until("tokens", before)
        requests = [json.loads(line) for line in request_log.read_text().splitlines()]
        assert len(requests) == 1
        assert requests[0]["messages"][-1]["content"] == [
            {"type": "text", "text": first + pasted + "\nFinal line"}
        ]
        history = next((client.home / ".gearfifth/sessions").glob("*.jsonl"))
        events = [json.loads(line)["kind"] for line in history.read_text().splitlines()]
        reply = next(event for event in events if event["type"] == "assistant_message")
        raw_reply = "".join(block.get("text", "") for block in reply["content"])
        assert raw_reply.startswith("# Result\n```python\n")
        assert "│" not in raw_reply and "╭" not in raw_reply
        client.send("draft to clear\x03")
        client.until("Ask a question", before)
        client.send("/quit\r")
        client.until("Saved. Continue with:")
        assert client.process.wait(timeout=3) == 0
    finally:
        client.close()


def test_input_history_is_created_private_and_an_existing_one_is_made_private(tmp_path):
    from gearfifth.terminal import private_history

    home = tmp_path / "home"
    home.mkdir()
    home.chmod(0o755)
    previous = os.umask(0o022)
    try:
        path = private_history(home)
        assert path == home / ".gearfifth/history"
        assert (home / ".gearfifth").stat().st_mode & 0o777 == 0o700
        assert path.stat().st_mode & 0o777 == 0o600
        # Earlier Gear Fifth versions left both readable by other local users.
        path.write_text("earlier prompt\n")
        path.chmod(0o644)
        (home / ".gearfifth").chmod(0o755)
        assert private_history(home).read_text() == "earlier prompt\n"
        assert path.stat().st_mode & 0o777 == 0o600
        assert (home / ".gearfifth").stat().st_mode & 0o777 == 0o700
        assert home.stat().st_mode & 0o777 == 0o755
    finally:
        os.umask(previous)


# The modes Gear Fifth's screen switches on: the alternate screen, mouse reporting
# (clicks, movement, urxvt and SGR reports) and bracketed paste.
SCREEN_MODES = {b"1049", b"1000", b"1003", b"1015", b"1006", b"2004"}
# Modes that are on in a terminal's normal state: the cursor shown, and line wrap,
# which each redraw turns off while it draws.
NORMAL = {b"25", b"7"}
CRASH = """
from gearfifth.commands import SessionCommands
async def crash(self, text):
    raise RuntimeError("CRASH_FIXTURE")
SessionCommands.run = crash
"""
# The reply goes on through the first stop: the stop never finishes, so only a second
# Ctrl-C ends the session.
STOP_NEVER_ENDS = """
stream = OfflineProvider.stream
async def held(self, request, cancel=None):
    async for event in stream(self, request, cancel):
        yield event
        if "STREAM_READY" in event.get("text", ""):
            while True:
                try:
                    await asyncio.sleep(60)
                except asyncio.CancelledError:
                    pass
OfflineProvider.stream = held
"""
# A start or an exit (with the stop of a running task) can take longer than a step
# does on a busy machine.
START_OR_EXIT_SECONDS = 20


def terminal_state(output):
    """The private modes, cursor visibility and cursor shape as the bytes left them."""
    state = {}
    for match in re.finditer(rb"\x1b\[\?(\d+)([hl])|\x1b\[(\d) q", output):
        if match.group(1):
            state[match.group(1)] = match.group(2)
        else:
            state[b"shape"] = match.group(3)
    return state


@pytest.mark.parametrize(
    "way_out",
    [
        "quit",
        "ctrl-d",
        "sigterm",
        "sigterm-during-task",
        "sighup-during-task",
        "second-ctrl-c",
        "crash",
        "welcome-error",
        "opening-error",
        "one-shot",
    ],
)
def test_every_way_out_switches_off_what_the_screen_switched_on(tmp_path, way_out):
    driver, args, screen = DRIVER, [], True
    if way_out == "crash":
        driver = DRIVER.replace("cli.main()", CRASH + "cli.main()")
    elif way_out.endswith("error"):
        failing = "cli.show_welcome" if way_out == "welcome-error" else "cli.create_provider"
        replaced = f"def fail(*a, **k):\n    raise ValueError('START_FIXTURE')\n{failing} = fail\n"
        driver = DRIVER.replace("cli.main()", replaced + "cli.main()")
        screen = way_out == "welcome-error"
    elif way_out == "one-shot":
        args, screen = ["quick"], False
    elif way_out == "second-ctrl-c":
        driver = DRIVER.replace("cli.main()", STOP_NEVER_ENDS + "cli.main()")
    client = PtyClient(tmp_path, args=args, driver=driver)
    try:
        if screen and way_out != "welcome-error":
            client.until("plan › ", timeout=START_OR_EXIT_SECONDS)
            # The rendered cells can show the prompt before the frame's bytes, which
            # switch the modes and the cursor shape, have been read here.
            client.until_condition(lambda: b"shape" in terminal_state(bytes(client.output)))
            started = terminal_state(bytes(client.output))
            assert {
                mode for mode, value in started.items() if value == b"h"
            } - NORMAL == SCREEN_MODES
            assert started[b"shape"] == b"6"
        if way_out in {"sigterm-during-task", "sighup-during-task", "second-ctrl-c"}:
            client.send("slow\r")
            client.until("STREAM_READY")
        expected = {
            "quit": 0,
            "ctrl-d": 0,
            "sigterm": 143,
            "sigterm-during-task": 143,
            "sighup-during-task": 129,
            "second-ctrl-c": 130,
            "one-shot": 0,
        }.get(way_out, 2)
        if way_out == "quit":
            client.send("/quit\r")
        elif way_out == "ctrl-d":
            client.send(b"\x04")
        elif way_out.startswith("sigterm"):
            client.process.send_signal(signal.SIGTERM)
        elif way_out.startswith("sighup"):
            client.process.send_signal(signal.SIGHUP)
        elif way_out == "second-ctrl-c":
            before = len(client.output)
            client.send(b"\x03")
            client.until("Stopping", before)
            client.send(b"\x03")
        elif way_out == "crash":
            client.send("/status\r")
        assert client.wait(timeout=START_OR_EXIT_SECONDS) == expected
        output = bytes(client.output)
        if way_out == "crash":
            assert b"unexpected internal error (RuntimeError)" in output
        ended = terminal_state(output)
        if screen:
            # Everything switched on is off again, the cursor is shown with the
            # terminal's own shape, and that happens before the last message.
            assert all(ended[mode] == b"l" for mode in SCREEN_MODES), ended
            assert {mode for mode, value in ended.items() if value == b"h"} <= NORMAL, ended
            assert all(ended.get(mode, b"h") == b"h" for mode in NORMAL), ended
            assert ended[b"shape"] == b"0"
            message = {
                "second-ctrl-c": b"quit before the stop finished",
                "crash": b"unexpected internal error",
                "welcome-error": b"START_FIXTURE",
            }.get(way_out, b"Saved. Continue with:")
            last = max(output.rindex(b"\x1b[?" + mode + b"l") for mode in SCREEN_MODES)
            assert last < output.rindex(message)
        else:
            assert not {mode for mode, value in ended.items() if value == b"h"} - NORMAL, ended
            assert all(ended.get(mode, b"h") == b"h" for mode in NORMAL), ended
    finally:
        client.close()


def start_driver(folder="os.environ['HOME']", *, wait=False):
    """The driver started in ``folder``, a Python expression, as a first-time user might
    start there. With ``wait`` it waits for a file named go in the home folder, so a
    test can prepare folders or type keys before Gear Fifth reads any. The screen
    capture goes to the home folder."""
    return (
        "import os, time\n"
        "from pathlib import Path\n"
        "def capture_in_home(self, *args, **kwargs):\n"
        "    render(self, *args, **kwargs)\n"
        "    screen = self._last_screen\n"
        "    if screen:\n"
        "        size = self.output.get_size()\n"
        "        text = [''.join(screen.data_buffer[y][x].char for x in range(size.columns))"
        " for y in range(size.rows)]\n"
        "        partial = Path(os.environ['HOME'], 'screen.partial')\n"
        "        partial.write_text(json.dumps(text))\n"
        "        partial.replace(Path(os.environ['HOME'], 'screen.json'))\n"
        "Renderer.render = capture_in_home\n"
        f"while {wait!r} and not Path(os.environ['HOME'], 'go').exists():\n"
        "    time.sleep(0.01)\n"
        f"os.chdir({folder})\n"
    ) + DRIVER


HOME_DRIVER = start_driver()
CONTROL = re.compile(rb"\x1b\[[0-9;:?]*[A-Za-z~]")
QUESTION = "Work in this folder? [Y/n] "
LEAVE = "Not started. cd into a folder first, or run: gearfifth --workspace FOLDER"
READS = "Gear Fifth can read the files in it without asking."
ASKS = "Changes and commands still ask first; keys and credentials stay closed."


class HomeClient(PtyClient):
    """The screen capture is written in the home folder."""

    def screen(self):
        try:
            return json.loads((self.home / "screen.json").read_text())
        except (OSError, ValueError):
            return []

    def shown(self):
        """The output so far as text, without terminal control sequences."""
        text = CONTROL.sub(b"", self.output).decode(errors="replace")
        return text.replace("\r\n", "\n")


def header(client):
    """The session's first line, found by the mark and the name; "" while it does not
    show."""
    return next((row.rstrip() for row in client.screen() if "⚙ Gear Fifth" in row), "")


def started_in(client):
    logs = list((client.home / ".gearfifth/sessions").glob("*.jsonl"))
    return [json.loads(log.read_text().splitlines()[0])["kind"]["workspace"] for log in logs]


def opened(client):
    """The folder the first line names, once the screen is ready: the line is the mark
    and the name, the folder, and how to list the commands."""
    client.until_condition(lambda: header(client) and "Tab mode" in client.screen()[-1])
    return header(client).split(" · ")[1]


@pytest.mark.parametrize("key", ["\r", "y\r", "yes\r", "Y\r"])
def test_a_start_in_the_home_folder_asks_once_and_enter_or_y_works_there(tmp_path, key):
    client = HomeClient(tmp_path, driver=HOME_DRIVER)
    try:
        client.until(QUESTION)
        assert client.shown().endswith(
            f"You are in your home folder. {READS}\n{ASKS}\n{QUESTION}"
        ), client.shown()
        client.send(key)
        client.until(QUESTION + "yes")
        assert opened(client).endswith("~")
        warning = "! Workspace is your home folder: reads inside it run without approval"
        assert warning in "\n".join(client.screen())
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        assert started_in(client) == [str(client.home.resolve())]
    finally:
        client.close()


@pytest.mark.parametrize("key", ["n\r", "N\r", "no\r", "\x1b", "\x03", "\x04"])
def test_n_esc_ctrl_c_or_ctrl_d_at_the_folder_question_leave_with_how_to_start(tmp_path, key):
    client = HomeClient(tmp_path, driver=HOME_DRIVER)
    try:
        client.until(QUESTION)
        client.send(key)
        client.until(LEAVE)
        assert client.wait() == 1
        assert client.shown().endswith(f"{QUESTION}no\n{LEAVE}\n")
        assert not (client.home / ".gearfifth/sessions").exists()
    finally:
        client.close()


def test_keys_typed_before_the_folder_question_do_not_answer_it(tmp_path):
    client = HomeClient(tmp_path, driver=start_driver(wait=True))
    try:
        # The driver waits for the go file, so these keys are typed before Gear Fifth
        # reads any; an n that answered would end the start.
        client.send("n\r")
        (client.home / "go").touch()
        client.until(QUESTION)
        client.send("\r")
        assert opened(client).endswith("~")
        assert LEAVE not in client.shown()
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


@pytest.mark.parametrize("kind", ["root", "above", "protected", "inside-protected", "auto"])
def test_each_refused_start_folder_says_where_the_user_is(tmp_path, kind):
    folder = {
        "root": "'/'",
        "above": repr(str(tmp_path)),
        "protected": "os.environ['HOME'] + '/.aws'",
        "inside-protected": "os.environ['HOME'] + '/.aws/profiles'",
        "auto": "os.environ['HOME']",
    }[kind]
    client = HomeClient(
        tmp_path,
        driver=start_driver(folder, wait=True),
        args=["--auto"] if kind == "auto" else [],
    )
    try:
        (client.home / ".aws/profiles").mkdir(parents=True)
        (client.home / "go").touch()
        client.until(QUESTION)
        lines = client.shown().splitlines()[-3:]
        above = str(tmp_path.resolve())
        assert (
            lines[:2]
            == {
                "root": [f"You are in the top folder, /. {READS}", ASKS],
                "above": [f"You are in {above}, above your home folder. {READS}", ASKS],
                "protected": [
                    "You are in ~/.aws, a protected folder.",
                    "Gear Fifth's file tools and commands refuse every path in it.",
                ],
                "inside-protected": [
                    "You are in ~/.aws/profiles, inside the protected folder ~/.aws.",
                    "Gear Fifth's file tools and commands refuse every path in it.",
                ],
                "auto": [
                    f"You are in your home folder. {READS}",
                    "On Auto, changes and commands run without asking, except destructive ones; "
                    "a program the rules do not know can reach any file you can.",
                ],
            }[kind]
        ), lines
        if kind in {"root", "auto"}:
            client.send("n\r")
            client.until(LEAVE)
            assert client.wait() == 1
            return
        client.send("y\r")
        shown = {"above": tmp_path.name, "protected": ".aws", "inside-protected": "profiles"}
        assert opened(client).endswith(shown[kind])
        assert "! Workspace is " in "\n".join(client.screen())
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_a_one_shot_run_in_the_home_folder_still_stops_with_an_example(tmp_path):
    client = HomeClient(tmp_path, args=["quick"], driver=HOME_DRIVER)
    try:
        client.until('For example: gearfifth --workspace ~/projects/site "your task"')
        assert client.wait() == 2
        assert QUESTION not in client.shown()
        assert not (client.home / ".gearfifth/sessions").exists()
    finally:
        client.close()


SETUP_DRIVER = """
import gearfifth.first_start as start
async def first_setup(home, ask, say, **options):
    say("SETUP_FIXTURE")
    (home / ".gearfifth").mkdir(exist_ok=True)
    (home / ".gearfifth/config.toml").write_text('model="terminal-test"\\n')
    return {"model": "terminal-test"}
start.first_start = first_setup
""" + HOME_DRIVER.replace('"--model", "terminal-test"', "")


def test_yes_at_the_folder_question_goes_on_to_the_first_start(tmp_path):
    client = HomeClient(tmp_path, driver=SETUP_DRIVER)
    try:
        client.until(QUESTION)
        client.send("y\r")
        client.until("SETUP_FIXTURE")
        assert opened(client).endswith("~")
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
        assert started_in(client) == [str(client.home.resolve())]
    finally:
        client.close()
