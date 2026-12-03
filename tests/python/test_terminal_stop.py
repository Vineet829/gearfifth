"""Real PTY keystrokes exercise task/approval ownership without a network fixture."""

import asyncio
import errno
import os
import pty
import subprocess
import termios
import time

import pytest
from test_core import Provider, answer, call, setup

from gearfifth.core.tdd_check import Backups
from gearfifth.execution import Executor, environment
from gearfifth.terminal import ANSWER_AFTER_SECONDS, InputReader, Terminal


class ObservedReader(InputReader):
    def __init__(self, fd):
        super().__init__(fd)
        self.owners = asyncio.Queue()

    async def read(self):
        self.owners.put_nowait(asyncio.current_task())
        return await super().read()


async def owns_input(ui, task):
    async with asyncio.timeout(2):
        while await ui.reader.owners.get() is not task:
            pass


@pytest.fixture
def terminal(tmp_path):
    master, slave = pty.openpty()
    ui = Terminal(tmp_path, "build")
    ui.interactive = True
    ui.rich_input = False
    ui.reader = ObservedReader(slave)
    original = termios.tcgetattr(slave)
    try:
        yield ui, master, slave, original
    finally:
        termios.tcsetattr(slave, termios.TCSANOW, original)
        os.close(master)
        os.close(slave)


def normalized(settings):
    value = list(settings)
    value[3] &= ~getattr(termios, "PENDIN", 0)
    return value


async def settle_input():
    # Let the stop reader register before feeding the PTY; no timing-based sleeps.
    await asyncio.sleep(0)
    await asyncio.sleep(0)


async def test_escape_stops_streaming_then_next_task_still_runs_and_tty_is_restored(
    terminal, tmp_path
):
    ui, master, slave, original = terminal
    started = asyncio.Event()
    acknowledgements = []
    ui.on_stop = lambda: acknowledgements.append("stopped")

    class SlowProvider(Provider):
        async def stream(self, request, cancel=None):
            self.requests.append(request)
            if len(self.requests) == 1:
                yield {"type": "text_delta", "text": "Partial answer"}
                started.set()
                await cancel.wait()
                yield {"type": "usage", "usage": {"input_tokens": 50, "output_tokens": 4}}
            else:
                for event in answer("Next task completed"):
                    yield event

    agent, _, session, _, _ = setup(tmp_path, [])
    agent.provider = SlowProvider([])
    cancel = asyncio.Event()
    try:
        async with ui.running(cancel):
            task = asyncio.create_task(agent.run_task("First task", cancel))
            await asyncio.wait_for(started.wait(), 2)
            os.write(master, b"\x1b")
            report = await asyncio.wait_for(task, 2)
        assert report["stop"] == "cancelled"
        assert report["usage"]["input_tokens"] == 50
        assert acknowledgements == ["stopped"]
        assert normalized(termios.tcgetattr(slave)) == normalized(original)
        assert ui.active_cancel is None and ui._stop_task is None
        async with ui.running(asyncio.Event()):
            following = await agent.run_task("Second task")
        assert following["stop"] == "completed" and following["final_text"] == "Next task completed"
    finally:
        agent.close()
        session.close()


async def test_arrows_and_bracketed_paste_do_not_stop_or_answer_a_later_approval(terminal):
    ui, master, slave, _ = terminal
    cancel = asyncio.Event()
    async with ui.running(cancel):
        await settle_input()
        assert not termios.tcgetattr(slave)[3] & termios.ISIG
        os.write(master, b"\x1b[A\x1b[200~y\x1b\x03\x1b[201~")
        await settle_input()
        assert not cancel.is_set()
        approval = asyncio.create_task(ui.approve({"action": {"summary": "Write exact file"}}))
        await owns_input(ui, approval)
        assert not approval.done()
        await asyncio.sleep(ANSWER_AFTER_SECONDS)  # an answer comes once it is read
        os.write(master, b"n")
        assert (await asyncio.wait_for(approval, 2))["decision"] == "reject"
        await settle_input()
        os.write(master, b"\x1b")
        await asyncio.wait_for(cancel.wait(), 2)


async def test_escape_during_approval_cancels_task_and_restores_terminal(terminal):
    ui, master, slave, original = terminal
    cancel = asyncio.Event()
    async with ui.running(cancel):
        approval = asyncio.create_task(ui.approve({"action": {"summary": "Run command"}}))
        await owns_input(ui, approval)
        os.write(master, b"\x1b")
        result = await asyncio.wait_for(approval, 2)
        assert result["decision"] == "reject" and cancel.is_set()
    assert normalized(termios.tcgetattr(slave)) == normalized(original)


@pytest.mark.parametrize(
    "key,decision,scope",
    [
        (b"y", "approve", "once"),
        (b"s", "approve", "session"),
        (b"n", "reject", None),
        (b"\x04", "reject", None),
    ],
)
async def test_approval_ignores_arrow_and_paste_before_explicit_choice(
    terminal, key, decision, scope
):
    ui, master, slave, original = terminal
    cancel = asyncio.Event()
    async with ui.running(cancel):
        approval = asyncio.create_task(
            ui.approve({"action": {"summary": "Write file"}, "scopes": ["once", "session"]})
        )
        await owns_input(ui, approval)
        assert not termios.tcgetattr(slave)[3] & termios.ISIG
        # Even pasted stop bytes are data. Neither the arrow's ESC prefix nor
        # pasted y/s/n should decide an exact-action approval.
        os.write(master, b"\x1b[A\x1b[200~ysn\x1b\x03\x1b[201~")
        await owns_input(ui, approval)
        assert not cancel.is_set() and not approval.done()
        await asyncio.sleep(ANSWER_AFTER_SECONDS)  # an answer comes once it is read
        os.write(master, key)
        answer = await asyncio.wait_for(approval, 2)
        assert answer["decision"] == decision and answer.get("scope") == scope
    assert normalized(termios.tcgetattr(slave)) == normalized(original)


async def test_approval_cancellation_restores_input_owner_then_ctrl_c_stops(terminal):
    ui, master, slave, original = terminal
    cancel = asyncio.Event()
    async with ui.running(cancel):
        approval = asyncio.create_task(ui.approve({"action": {"summary": "Write file"}}))
        await owns_input(ui, approval)
        os.write(master, b"\x1b[")  # Incomplete sequence at the moment of cancellation.
        await owns_input(ui, approval)
        approval.cancel()
        with pytest.raises(asyncio.CancelledError):
            await approval
        await owns_input(ui, ui._stop_task)
        os.write(master, b"\x03")
        await asyncio.wait_for(cancel.wait(), 2)
    assert normalized(termios.tcgetattr(slave)) == normalized(original)


async def test_noninteractive_running_does_not_consume_piped_commands(tmp_path):
    read_fd, write_fd = os.pipe()
    ui = Terminal(tmp_path, "plan")
    ui.interactive = False
    ui.reader = InputReader(read_fd)
    try:
        os.write(write_fd, b"/details\n/quit\n")
        async with ui.running(asyncio.Event()):
            assert ui._stop_task is None
        assert await ui.reader.line() == "/details"
        assert await ui.reader.line() == "/quit"
    finally:
        os.close(read_fd)
        os.close(write_fd)


async def test_task_correction_requires_enter_preserves_paste_and_keeps_stop(terminal):
    ui, master, _, _ = terminal
    corrections = asyncio.Queue()
    cancel = asyncio.Event()

    async def steer(text):
        corrections.put_nowait(text)

    async with ui.running(cancel, steer=steer):
        await owns_input(ui, ui._stop_task)
        os.write(master, "\x1b[200~Use blue\n保持\x1b[201~".encode())
        await owns_input(ui, ui._stop_task)
        assert corrections.empty() and not cancel.is_set()
        os.write(master, b"\r")
        assert await asyncio.wait_for(corrections.get(), 2) == "Use blue\n保持"
        await owns_input(ui, ui._stop_task)
        os.write(master, b"\x1b")
        await asyncio.wait_for(cancel.wait(), 2)


async def test_unsent_task_correction_returns_to_the_composer(terminal):
    ui, master, _, _ = terminal
    async with ui.running(asyncio.Event(), steer=lambda text: None):
        await owns_input(ui, ui._stop_task)
        os.write(master, b"Use greenx\x7f")
        await owns_input(ui, ui._stop_task)
    assert ui.draft == "Use green"


async def test_escape_stops_running_command_and_preserves_its_recorded_outcome(terminal, tmp_path):
    ui, master, slave, original = terminal
    agent, _, session, _, emitted = setup(
        tmp_path, [call("shell", {"command": "printf 'COMMAND_RUNNING\\n'; sleep 30"})]
    )
    ready = asyncio.Event()

    def observe(event):
        emitted.append(event)
        if event.get("type") == "tool_output_delta" and "COMMAND_RUNNING" in event.get("chunk", ""):
            ready.set()

    agent.event_sink = observe
    cancel = asyncio.Event()
    task = None
    try:
        async with ui.running(cancel):
            task = asyncio.create_task(agent.run_task("Run slow command", cancel))
            await asyncio.wait_for(ready.wait(), 3)
            os.write(master, b"\x1b")
            report = await asyncio.wait_for(task, 3)
        assert report["stop"] == "cancelled"
        results = [
            event["kind"]["result"]
            for event in session.events
            if event["kind"]["type"] == "tool_finished"
        ]
        assert results and results[-1]["error"]["code"] == "cancelled"
        assert normalized(termios.tcgetattr(slave)) == normalized(original)
    finally:
        cancel.set()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        agent.close()
        session.close()


async def test_second_ctrl_c_while_stopping_quits_now_and_restores_the_terminal(
    terminal, monkeypatch
):
    ui, master, slave, original = terminal
    exits = []
    # os._exit never returns; recording instead keeps this test's event loop alive.
    monkeypatch.setattr(
        "gearfifth.terminal.os._exit",
        lambda code: exits.append((code, normalized(termios.tcgetattr(slave)))),
    )
    ui.install_signals()
    try:
        cancel = asyncio.Event()
        async with ui.running(cancel):
            await owns_input(ui, ui._stop_task)
            os.write(master, b"\x1b")  # Escape stops once; repeating it never quits.
            await asyncio.wait_for(cancel.wait(), 2)
            ui.request_stop()
            assert exits == []
            await owns_input(ui, ui._stop_task)
            os.write(master, b"\x03")
            async with asyncio.timeout(2):
                while not exits:
                    await asyncio.sleep(0.01)
        assert exits == [(130, normalized(original))]
    finally:
        await ui.close()


def still_running(pid):
    state = subprocess.run(
        ["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True
    ).stdout.strip()
    return bool(state) and not state.startswith("Z")


async def test_two_ctrl_c_in_one_read_stop_the_running_command_before_quitting(
    terminal, tmp_path, monkeypatch
):
    ui, master, slave, original = terminal
    marker = tmp_path / "pid"
    exits = []

    def recorded_exit(code):
        # The event loop is blocked here, so only Gear Fifth's quit path can stop the command.
        pid = int(marker.read_text())
        deadline = time.monotonic() + 2
        while still_running(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        exits.append((code, still_running(pid)))

    monkeypatch.setattr("gearfifth.terminal.os._exit", recorded_exit)
    executor = Executor(tmp_path)
    command = {
        "program": "/bin/sh",
        "args": ["-c", f"echo $$ > '{marker}.tmp'; mv '{marker}.tmp' '{marker}'; exec sleep 30"],
        "cwd": str(tmp_path),
        "env": environment(),
    }
    ui.install_signals()
    cancel = asyncio.Event()
    running = None
    try:
        async with ui.running(cancel):
            await owns_input(ui, ui._stop_task)
            limits = {"timeout_ms": 30_000, "max_output_bytes": 4096}
            running = asyncio.create_task(executor.run(command, limits, cancel))
            async with asyncio.timeout(5):
                while not marker.exists():
                    await asyncio.sleep(0.01)
            os.write(master, b"\x03\x03")  # Both presses arrive in one read.
            async with asyncio.timeout(5):
                while not exits:
                    await asyncio.sleep(0.01)
        assert exits == [(130, False)]
    finally:
        cancel.set()
        if running is not None:
            await asyncio.gather(running, return_exceptions=True)
        await ui.close()


async def test_second_ctrl_c_puts_back_a_file_the_tdd_change_check_has_changed(
    terminal, tmp_path, monkeypatch
):
    ui, master, slave, original = terminal
    source = tmp_path / "calc.py"
    before = b"def inc(x):\n    return x + 1\n\n\ndef dec(x):\n    return x - 1\n"
    source.write_bytes(before)
    exits = []
    monkeypatch.setattr(
        "gearfifth.terminal.os._exit", lambda code: exits.append((code, source.read_bytes()))
    )
    backups = Backups(tmp_path / "backups")
    ui.install_signals()
    try:
        cancel = asyncio.Event()
        with backups.reverted(source, before, b"\n\ndef dec(x):\n    return x - 1\n"):
            async with ui.running(cancel):
                await owns_input(ui, ui._stop_task)
                os.write(master, b"\x1b")
                await asyncio.wait_for(cancel.wait(), 2)
                await owns_input(ui, ui._stop_task)
                os.write(master, b"\x03")
                async with asyncio.timeout(5):
                    while not exits:
                        await asyncio.sleep(0.01)
        assert exits == [(130, before)]
        assert source.read_bytes() == before and backups.recover() == []
    finally:
        await ui.close()


async def test_forced_quit_turns_off_mouse_reporting_and_resets_the_cursor_shape(
    terminal, monkeypatch, capsys
):
    ui, master, slave, original = terminal
    ui.rich_input = True
    exits = []
    monkeypatch.setattr("gearfifth.terminal.os._exit", exits.append)
    ui.quit_now()
    written = capsys.readouterr()
    assert exits == [130]
    for sequence in ("?2004l", "?1000l", "?1003l", "?1015l", "?1006l", "0 q", "?1049l", "?25h"):
        assert "\x1b[" + sequence in written.out, sequence
    assert "quit before the stop finished" in written.err


async def test_ask_or_auto_typed_during_a_task_waits_as_the_draft(terminal):
    """Plain view: /auto during a task is not a correction for the model; it stays the draft."""
    ui, master, _, _ = terminal
    corrections = []

    async def steer(text):
        corrections.append(text)

    written = []
    ui.output.write = lambda text, role=None: written.append((text, role))
    async with ui.running(asyncio.Event(), steer=steer):
        await owns_input(ui, ui._stop_task)
        os.write(master, b"/auto\r")
        # Reading goes on after the line: the stop keys still work.
        await owns_input(ui, ui._stop_task)
    assert corrections == []
    assert (
        "Not switched: a task is running. Switch when it ends, or Esc stops it.",
        "warning",
    ) in (written)
    assert ui.draft == "/auto"


@pytest.mark.parametrize("read", [b"", b"\x15/qu"], ids=["waiting", "read"])
async def test_a_line_typed_as_the_task_ends_is_the_next_input(terminal, read):
    """A line typed just as the task ends reaches the next prompt as typed (its Ctrl-U
    applied), whether it still waits in the terminal or was read when the task ended:
    the end of the task neither discards it nor hands it on as raw keys."""
    ui, master, _, _ = terminal
    async with ui.running(asyncio.Event(), steer=lambda text: None):
        await owns_input(ui, ui._stop_task)
        os.write(master, b"yy")  # keys of the task, in its draft
        await owns_input(ui, ui._stop_task)
        # The task's last steps run without giving the reader a turn: what was read
        # just then is the reader's, the rest waits in the terminal.
        ui.reader.unread = read
        os.write(master, b"\x15/quit\r"[len(read) :])
    assert await asyncio.wait_for(ui.prompt(), 2) == "/quit"


def closed_terminal_answers_as_on_linux(monkeypatch, fd):
    """Make ``fd`` answer as Linux does once the terminal's other end has closed.

    Linux answers EIO to reads and to settings calls on that terminal, where macOS
    reports the end of input and keeps the settings. On Linux the kernel already
    answers so; elsewhere these replacements do, for ``fd`` only.
    """

    def failing(call, error):
        def replacement(target, *args):
            if target == fd:
                raise error(errno.EIO, os.strerror(errno.EIO))
            return call(target, *args)

        return replacement

    for name in ("tcgetattr", "tcsetattr", "tcflush"):
        monkeypatch.setattr(termios, name, failing(getattr(termios, name), termios.error))
    monkeypatch.setattr(os, "read", failing(os.read, OSError))


@pytest.mark.parametrize(
    ("ending", "as_on_linux"),
    [
        ("pipe", False),  # the pipe's writer closes before the question
        ("terminal before", False),  # the terminal closes while the task runs
        ("terminal before", True),
        ("terminal waiting", False),  # the terminal closes while the question waits
        ("terminal waiting", True),
    ],
)
async def test_input_that_ends_at_a_question_is_not_a_decline(
    tmp_path, monkeypatch, ending, as_on_linux
):
    """No one answered: the model is told so, and nothing counts toward the three declines."""
    interactive = ending != "pipe"
    master, slave = pty.openpty() if interactive else os.pipe()
    ui = Terminal(tmp_path, "build")
    ui.interactive, ui.rich_input = interactive, False
    ui.reader = InputReader(slave if interactive else master)
    # The end the user had: the terminal's master side, or the pipe's writer.
    other_end, kept = (master, slave) if interactive else (slave, master)
    left_open = [other_end, kept]

    def close_other_end(*_args, **_kwargs):
        os.close(other_end)
        left_open.remove(other_end)
        if as_on_linux:
            closed_terminal_answers_as_on_linux(monkeypatch, kept)

    ui.output.approval = close_other_end if ending == "terminal waiting" else lambda *a, **k: None
    try:
        if ending != "terminal waiting":
            close_other_end()
        request = {"id": "approval-1", "action": {"summary": "Run: touch a"}, "scopes": ["once"]}
        answer = await asyncio.wait_for(ui.approve(request), 3)
        assert answer == {"decision": "reject", "note": "Input ended"}
        assert other_end not in left_open  # it closed before the answer came
    finally:
        monkeypatch.undo()
        for fd in left_open:
            os.close(fd)
