"""A dedicated terminal screen, composer and cancellable exact-action approvals."""

from __future__ import annotations

import asyncio
import codecs
import errno
import io
import os
import re
import select
import signal
import sys
import termios
import threading
import time
from collections import deque
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

from prompt_toolkit import PromptSession
from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import Completer, Completion
from prompt_toolkit.cursor_shapes import CursorShape
from prompt_toolkit.document import Document
from prompt_toolkit.filters import Condition, is_done
from prompt_toolkit.history import FileHistory
from prompt_toolkit.input.vt100_parser import Vt100Parser
from prompt_toolkit.key_binding import ConditionalKeyBindings, KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout import ConditionalContainer, FloatContainer, HSplit, Window
from prompt_toolkit.layout.controls import FormattedTextControl
from prompt_toolkit.layout.dimension import Dimension
from prompt_toolkit.layout.menus import CompletionsMenu, MultiColumnCompletionsMenu
from prompt_toolkit.layout.processors import Processor, Transformation
from prompt_toolkit.output import ColorDepth
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.styles import Style, merge_styles
from prompt_toolkit.utils import get_cwidth

from gearfifth.approval_review import ApprovalReview
from gearfifth.commands import (
    COMMANDS,
    DURING_TASK,
    MOVED,
    command_text,
    timeline_run_input,
    timeline_text_input,
)
from gearfifth.core.tdd_check import restore_unfinished
from gearfifth.execution import stop_running_commands
from gearfifth.execution.storage import create_private_directories, make_private
from gearfifth.modes import MODES, NAMES
from gearfifth.presentation import Presenter, confirm_answer, context_label
from gearfifth.protocol import GearFifthError
from gearfifth.terminal_approval import AnswerGuard, keys_read, typed_keys
from gearfifth.terminal_screen import SPACED_ROWS, MouseReports, TerminalScreen
from gearfifth.terminal_style import (
    MODE_PLACEHOLDERS,
    align_right,
    color_enabled,
    fit_parts,
    fit_text,
    screen_styles,
    shortcut_hints,
    styled,
    syntax_style,
    terminal_columns,
)

# From this many rows the message box sits between a quiet line above and one below,
# so the conversation, the message line and the status line do not touch; a shorter
# screen keeps only the line above, so its rows hold text.
COMPOSER_FRAME_ROWS = 14

# How long a forced quit waits for files to be put back before it exits anyway.
QUIT_CLEANUP_SECONDS = 2.0
# Ask, Auto and Sandbox switch only between tasks; the footer says so for a few seconds.
BUSY_SWITCH = "Not switched: a task is running. Switch when it ends, or Esc stops it."
# Typed while a question is open, a switch waits until it is answered.
QUESTION_SWITCH = "Not switched: answer the question first."
# Shift-Tab in docs mode: Ask, Auto and Sandbox are about changes and commands.
DOCS_SWITCH = (
    "Docs mode makes no changes and runs no commands; permissions (Ask, Auto, Sandbox) apply in "
    "other modes."
)
# Shift-Tab switches between Ask and Auto, and from Sandbox back to Ask. Sandbox is chosen
# by name (/sandbox, --sandbox): a key that steps through the permissions never reaches it.
NEXT_APPROVAL = {"ask": "auto", "auto": "ask", "sandbox": "ask"}
# The answer when standard input ends at a question: no one could answer it.
INPUT_ENDED = {"decision": "reject", "note": "Input ended"}
NOTICE_SECONDS = 4
# An approval answered by one key may be typed as its whole word, as yes and Enter.
# The rest of that word and its Enter are dropped, so they never reach the draft,
# the model or the next question; each key must follow the last within this time.
ANSWER_WORDS = {"y": "yes", "n": "no", "s": "same"}
ANSWER_REST_SECONDS = 2.0


# A key answers a single-key question only once the question has been on screen this
# long, and not while keys keep coming faster than a person presses them: a key held
# down repeats every 30 to 100 ms, and a quick second press follows within about
# 250 ms. Such a key is ignored, never kept for later; reading a question takes longer.
ANSWER_AFTER_SECONDS = AnswerGuard.SETTLE
REPEAT_SECONDS = AnswerGuard.QUIET
EARLY_KEY = "A key pressed as the question appeared was ignored; press it again to answer."


class AnswerGate:
    """Whether a key may answer the single-key question that is open: the stray-key
    rule of terminal_approval.AnswerGuard, the one implementation that the approval
    box uses too, for b4's other questions (strict's plain second question, ask_key,
    the home-folder question). ``tell`` says once that a key was ignored."""

    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.open()

    def open(self) -> None:
        self.guard, self.told = AnswerGuard(self.clock), False
        self.guard.shown()

    def allows(self) -> bool:
        return self.guard.accept()

    def read(self, keys: int) -> None:
        """``keys`` keys came in one read (AnswerGuard.read)."""
        self.guard.read(keys)

    def done(self) -> None:
        self.guard.done()

    def tell(self) -> bool:
        """True the first time a question ignored a key, to say so once."""
        told, self.told = self.told, True
        return not told


class AnswerRest:
    """The letters of an answer's word still to come, after its first letter answered."""

    def __init__(self):
        self.rest, self.until, self.draft = "", 0.0, None

    def start(self, letter: str) -> None:
        self.rest = ANSWER_WORDS.get(letter.lower(), "")[1:] + "\r"
        self.until = time.monotonic() + ANSWER_REST_SECONDS
        self.draft = None

    def expects(self, text: str) -> bool:
        return (
            bool(self.rest)
            and time.monotonic() <= self.until
            and (text.lower() == self.rest[0] or text in {"\r", "\n"})
        )

    def drop(self, text: str) -> bool:
        """Whether ``text``, one key, continues the answer, and is dropped; any other
        key ends the word."""
        if not self.expects(text):
            self.rest = ""
            return False
        self.rest = "" if text in {"\r", "\n"} else self.rest[1:]
        self.until = time.monotonic() + ANSWER_REST_SECONDS
        return True

    def drop_line(self, line: str | None) -> bool:
        """Whether ``line``, read as a whole line, is the rest of the answer's word."""
        rest, self.rest = self.rest, ""
        word = (line or "").strip().lower()
        return (
            line is not None
            and bool(rest)
            and time.monotonic() <= self.until
            and rest.startswith(word)
        )

    @staticmethod
    def text(key) -> str:
        """What one decoded key types: Enter as a carriage return, else its character."""
        if key.key in {Keys.ControlM, Keys.ControlJ}:
            return "\r"
        return key.key if len(key.key) == 1 else ""


def terminal_closed(error: OSError | termios.error) -> bool:
    """Whether ``error`` says the terminal's other end has closed.

    Linux answers EIO to reads and settings calls on such a terminal, where macOS
    reports the end of input and keeps its settings. Either way no one can type
    there any more: its input has ended.
    """
    return bool(error.args) and error.args[0] == errno.EIO


def flush_typed_input(fd: int) -> None:
    """Discard keys typed but not read yet; a closed terminal has none."""
    try:
        termios.tcflush(fd, termios.TCIFLUSH)
    except termios.error as error:
        if not terminal_closed(error):
            raise


TYPED_BEFORE = "Keys typed before this question were ignored."
# What leaving the screen switches off, and what it shows again, whatever the screen
# drew last: bracketed paste, mouse reporting, the cursor shape, and line wrap and the
# cursor back on. The alternate screen is left by the screen itself, only once.
SCREEN_OFF = "\x1b[?2004l\x1b[?1000l\x1b[?1015l\x1b[?1006l\x1b[?1003l\x1b[0 q\x1b[?7h\x1b[?25h"


class WholeWrites(io.RawIOBase):
    """Unbuffered writes to ``fd`` that always write every byte.

    Python's unbuffered standard output (``python -u`` or ``PYTHONUNBUFFERED``)
    drops the rest of a write that the system cut short, as a signal does while a
    terminal's queue is full; the screen's frame, with its cursor and mode switches,
    would then end early. Here the rest is written too.
    """

    def __init__(self, fd: int):
        super().__init__()
        self._fd = fd

    def writable(self) -> bool:
        return True

    def fileno(self) -> int:
        return self._fd

    def isatty(self) -> bool:
        return os.isatty(self._fd)

    def write(self, data) -> int:
        view = memoryview(data).cast("B")
        while view:
            try:
                written = os.write(self._fd, view)
            except BlockingIOError:
                select.select([], [self._fd], [])
                continue
            view = view[written:]
        return len(data)


def whole_write_streams() -> None:
    """Make an unbuffered standard output and error write every byte (WholeWrites).
    A buffered one already does: it writes the rest of a short write on flush."""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name)
        raw = getattr(stream, "buffer", None)
        if isinstance(raw, io.FileIO) and not raw.closed:
            stream.flush()
            setattr(
                sys,
                name,
                io.TextIOWrapper(
                    WholeWrites(raw.fileno()),
                    encoding=stream.encoding,
                    errors=stream.errors,
                    write_through=True,
                ),
            )


@contextmanager
def interrupt_wakes_the_loop():
    """While a question waits for its line, Ctrl-C stops it whichever thread the
    system hands the signal to.

    A signal sent to the process can reach any of its threads, such as one that
    looked up an address. Python then runs its handler only once the main thread
    wakes, and the event loop wakes for a signal only through the descriptor that a
    loop signal handler sets. So for the wait, Ctrl-C's signal gets a loop handler
    that calls the handler it had, as asyncio.run's own, and the old one is put back.
    """
    loop = asyncio.get_running_loop()
    previous = signal.getsignal(signal.SIGINT)
    noop = getattr(sys.modules.get("asyncio.unix_events"), "_sighandler_noop", None)
    if (
        not callable(previous)
        or previous is noop
        or threading.current_thread() is not threading.main_thread()
    ):
        yield  # Ignored, or already a loop signal: nothing to change.
        return
    try:
        loop.add_signal_handler(signal.SIGINT, previous, signal.SIGINT, None)
    except (NotImplementedError, RuntimeError, ValueError):
        yield
        return
    try:
        yield
    finally:
        loop.remove_signal_handler(signal.SIGINT)
        signal.signal(signal.SIGINT, previous)


def drop_typed_ahead(reader) -> bool:
    """Discard what was typed at a terminal but not answered yet: the lines that
    ``reader`` (an InputReader) holds and the terminal's input queue. A question
    calls it before it is shown and after its answer, so neither keys typed before
    it nor the rest of a pasted answer can answer it or the next one. Answers from
    a pipe or a file are left as they are. True when whole lines were discarded."""
    try:
        if not os.isatty(reader.fd):
            return False
        pending = bool(reader.buffer or reader.unread) or bool(
            select.select([reader.fd], [], [], 0)[0]
        )
    except (OSError, ValueError):
        return False
    reader.buffer.clear()
    reader.unread = b""
    flush_typed_input(reader.fd)
    return pending


class PlainVt100Output(Vt100_Output):
    """Keep cursor editing while honoring NO_COLOR, including reset sequences.

    Reverse video is not a color: it still shows what the mouse selected.
    """

    _reversed = False

    def reset_attributes(self):
        if self._reversed:
            self.write_raw("\x1b[27m")
            self._reversed = False

    def set_attributes(self, attrs, color_depth):
        if bool(attrs.reverse) != self._reversed:
            self._reversed = bool(attrs.reverse)
            self.write_raw("\x1b[7m" if self._reversed else "\x1b[27m")


class DraftProcessor(Processor):
    """Repaint changed draft lines completely, preserving visible word spacing."""

    def __init__(self):
        self.revision = 0

    def changed(self, buffer):
        self.revision = 1 - self.revision

    def apply_transformation(self, transformation_input):
        style = f" class:draft-{self.revision}"
        return Transformation(
            [(fragment[0] + style, *fragment[1:]) for fragment in transformation_input.fragments]
        )


# The words after /mcp, for the command menu.
MCP_WORDS = {"login": "Sign in to a server", "prompts": "Run a server's prompt"}


class CommandCompleter(Completer):
    """Slash commands, /mode choices and the model names after /model; a word already
    typed in full is not offered.

    ``models`` returns ``(name, description)`` for each model /model can switch to;
    the names that contain the typed word, ignoring case, are offered.
    """

    def __init__(self, models=None):
        self.models = models

    def get_completions(self, document, complete_event):
        text = document.text_before_cursor
        if text.startswith("/model ") and self.models is not None:
            word = text[7:]
            needle = word.casefold()
            for name, meta in self.models():
                if needle in name.casefold() and name != word:
                    yield Completion(name, start_position=-len(word), display_meta=meta)
        elif text.startswith("/mode "):
            word = text[6:]
            for mode in NAMES:
                if mode.startswith(word) and mode != word:
                    yield Completion(mode, start_position=-len(word), display_meta=f"{mode} mode")
        elif text.startswith("/mcp ") and text.count(" ") == 1:
            word = text[5:]
            for action, meta in MCP_WORDS.items():
                if action.startswith(word) and action != word:
                    yield Completion(action, start_position=-len(word), display_meta=meta)
        elif " " not in text and text.startswith("/"):
            for command, description in COMMANDS.items():
                if command.startswith(text) and command != text:
                    yield Completion(command, start_position=-len(text), display_meta=description)


def switch_command(text: str) -> bool:
    """Whether ``text`` is a command that commands.DURING_TASK marks "switch": it runs
    between tasks only and never while a question is open, and is never a task update."""
    words = text.strip().split(maxsplit=1)
    return bool(words) and "\n" not in text.strip() and DURING_TASK.get(words[0]) == "switch"


def not_now(text: str, line: str) -> str:
    """The line for a switch typed while a task runs or a question is open; /connect,
    /mcp (its list, /mcp prompts and /mcp login) and /docs, which open lists, a sign-in
    or a question of their own, say that they cannot be used now."""
    words = text.split()[:2]
    if words[:1] == ["/mcp"]:
        name = " ".join(words) if words in (["/mcp", "prompts"], ["/mcp", "login"]) else "/mcp"
    elif words[:1] in (["/connect"], ["/docs"]):
        name = words[0]
    else:
        return line
    if line == QUESTION_SWITCH:
        return f"{name} cannot be used now: answer the question first."
    return f"{name} cannot be used now: a task is running; use it when the task ends."


def command_during_task(text: str) -> tuple[str, str]:
    """What a draft sent while a task runs is, and the line that says so.

    The rule: a one-line draft whose first word is a command is never sent to the
    model as a correction. What it does is in commands.DURING_TASK: "now" (/to updates
    its worker), "switch" (nothing switches; the draft stays), "refuse" (press Esc
    first; the draft stays); every other command is "after": it runs when the task
    ends. A first word that looks like a command but names none, such as /qiut, is
    "unknown": it is refused and the draft stays; a removed name, such as /report,
    says where its job is now (commands.MOVED). Text whose first word is a path,
    such as /usr/bin/python or a name that exists here, and text of several lines are
    a "correction", as is every other text.
    """
    first = text.strip().split(maxsplit=1)[:1]
    word = first[0] if first else ""
    if ("\n" in text.strip() and not timeline_text_input(text)) or not word.startswith("/"):
        return "correction", ""
    if word in MOVED:
        return "unknown", MOVED[word]  # a removed name: where its job is now
    if word not in COMMANDS:
        if not re.fullmatch(r"/[A-Za-z]+", word) or os.path.lexists(word):
            return "correction", ""  # a path, such as /usr/bin/python
        return "unknown", f"Unknown command {word}; it was not sent. /help lists the commands."
    # A command's own two words, such as /undo list, decide before its first word.
    pair = " ".join(text.split()[:2])
    decision = DURING_TASK.get(pair, DURING_TASK.get(word, "after"))
    if decision == "now" and word == "/to" and len(text.split()) < 3:
        return "refuse", "Use /to NAME MESSAGE to update one subagent while the team runs."
    if decision == "switch":
        return decision, not_now(text, BUSY_SWITCH)
    if decision == "refuse":
        return decision, f"{word} cannot be used while a task runs: press Esc to stop it first."
    if decision == "after":
        return decision, f"{word} runs when the task ends; Esc stops the task now."
    return decision, ""


def instead_command(text: str) -> str | None:
    """The line for a command typed as the approval box's "what to do instead", or None
    for text to send. commands.DURING_TASK decides, as while a task runs: a switch is
    not made, /undo and an unknown word say what they say then, and every other
    command waits until the question is answered."""
    decision, line = command_during_task(text)
    if decision == "correction":
        return None
    if decision == "switch":
        return not_now(text, QUESTION_SWITCH)
    if decision in {"refuse", "unknown"}:
        return line
    word = text.strip().split(maxsplit=1)[0]
    return f"{word} waits until the question is answered; Enter on an empty line declines."


def command_draft(text: str) -> bool:
    """A one-line draft that is a slash command still being typed: the menu follows it."""
    return (
        text.startswith("/")
        and "\n" not in text
        and (
            " " not in text
            or text.startswith(("/mode ", "/mcp ", "/model "))
            and text.count(" ") == 1
        )
    )


def private_history(home: Path) -> Path:
    """Return the input history file, creating it 0600 in a 0700 folder when missing.

    prompt_toolkit appends with the default mode. An existing file or folder that
    others can read, as earlier versions left them, loses group and other access.
    """
    directory = home / ".gearfifth"
    create_private_directories(directory)
    make_private(directory)
    path = directory / "history"
    os.close(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_CLOEXEC, 0o600))
    make_private(path)
    return path


class _Unsaved(str):
    """A history entry held in memory only."""


class InputHistory(FileHistory):
    """Sent messages are saved to the history file; a draft cleared with Ctrl-C is not.

    Up still offers a cleared draft until the session exits, so text pasted by
    mistake and cleared never reaches the disk.
    """

    def keep_unsaved(self, text: str) -> None:
        if not self._loaded:
            self._loaded_strings = list(self.load_history_strings())
            self._loaded = True
        if self._loaded_strings[:1] != [text]:
            self._loaded_strings.insert(0, _Unsaved(text))

    def append_string(self, string: str) -> None:
        from .connect_command import private_line

        # A /connect line that may hold a key is never kept, on disk or for Up.
        if not private_line(string):
            super().append_string(string)

    def store_string(self, string: str) -> None:
        """Append one entry in one write, under an exclusive lock on the file, so that
        entries that windows save at the same moment never interleave. The history is
        a convenience: an entry that cannot be saved is left out."""
        import datetime
        import fcntl

        stamp = f"\n# {datetime.datetime.now()}\n"
        data = (stamp + "".join(f"+{line}\n" for line in string.split("\n"))).encode(
            "utf-8", errors="replace"
        )
        try:
            fd = os.open(
                self.filename, os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600
            )
        except OSError:
            return
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
        except OSError:
            pass
        finally:
            os.close(fd)

    def load_history_strings(self):
        """The saved entries, newest first, read under a shared lock so that an entry
        being written is never read in part. A damaged file is read as far as it is
        good: an entry cut off before its end (no final newline) is left out, and
        lines that belong to no entry only separate entries."""
        import fcntl

        try:
            fd = os.open(self.filename, os.O_RDONLY | os.O_CLOEXEC)
        except OSError:
            return []
        try:
            with suppress(OSError):
                fcntl.flock(fd, fcntl.LOCK_SH)
            chunks = []
            while chunk := os.read(fd, 1 << 20):
                chunks.append(chunk)
        except OSError:
            return []
        finally:
            os.close(fd)
        data = b"".join(chunks)
        if not data.endswith(b"\n"):
            data = data[: data.rfind(b"\n") + 1]  # an entry cut off in its write
        strings, lines = [], []
        # Lines end only at newlines, as they were written: an entry may hold other
        # line breaks, such as a carriage return.
        for line in data.decode("utf-8", errors="replace").split("\n")[:-1]:
            line += "\n"
            if line.startswith("+"):
                lines.append(line[1:])
            else:
                if lines:
                    strings.append("".join(lines)[:-1])
                lines = []
        if lines:
            strings.append("".join(lines)[:-1])
        return list(reversed(strings))

    async def load(self):
        async for item in super().load():
            yield str(item)

    def get_strings(self) -> list[str]:
        # A sent message is saved unless it repeats the last saved one; an unsaved
        # entry in between must not hide that one.
        return [item for item in super().get_strings() if not isinstance(item, _Unsaved)]


class InputReader:
    """Nonblocking input with one owner, so deadlines never strand a reader thread."""

    def __init__(self, fd: int = 0):
        self.fd = fd
        self.buffer = bytearray()
        # Input read just as a deadline cancelled its read, for the next read.
        self.unread = b""

    async def read(self) -> bytes:
        if self.unread:
            data, self.unread = self.unread, b""
            return data
        loop = asyncio.get_running_loop()
        future = loop.create_future()

        def ready():
            if not future.done():
                try:
                    future.set_result(os.read(self.fd, 65536))
                except OSError as error:
                    if terminal_closed(error):
                        future.set_result(b"")  # as macOS reports it: input has ended
                    else:
                        future.set_exception(error)

        try:
            loop.add_reader(self.fd, ready)
        except (PermissionError, OSError):
            # Regular redirected files are always ready but cannot be registered with kqueue.
            return os.read(self.fd, 65536)
        try:
            return await future
        except asyncio.CancelledError:
            # A deadline, such as read_keys' wait for the rest of a key, can end this
            # wait after the input was read but before it was returned: keep it.
            if future.done() and not future.cancelled() and future.exception() is None:
                self.unread += future.result()
            raise
        finally:
            loop.remove_reader(self.fd)

    async def line(self) -> str | None:
        while b"\n" not in self.buffer:
            chunk = await self.read()
            if not chunk:
                if not self.buffer:
                    return None
                break
            self.buffer.extend(chunk)
        line, _, rest = bytes(self.buffer).partition(b"\n")
        self.buffer[:] = rest
        return line.decode("utf-8", errors="replace").rstrip("\r")


@contextmanager
def key_mode(fd: int, *, bracketed_paste: bool, flush: bool = True):
    """Read the terminal at ``fd`` key by key, without echo; put its settings back after,
    and with ``flush`` discard what was typed and not read meanwhile."""
    try:
        saved = termios.tcgetattr(fd)
    except termios.error as error:
        if not terminal_closed(error):
            raise
        # No settings to change or put back; reading it ends at once.
        yield
        return
    raw = list(saved)
    # Decode Ctrl-C as a key so a bracketed paste containing control bytes
    # cannot generate a kernel signal. External signals still use our handler.
    raw[3] &= ~(termios.ICANON | termios.ECHO | termios.ISIG)
    try:
        termios.tcsetattr(fd, termios.TCSANOW, raw)
        if bracketed_paste:
            sys.stdout.write("\x1b[?2004h")
            sys.stdout.flush()
        yield
    finally:
        try:
            termios.tcsetattr(fd, termios.TCSANOW, saved)
        except termios.error as error:
            if not terminal_closed(error):  # closed meanwhile: nothing to put back
                raise
        if flush:
            flush_typed_input(fd)
        if bracketed_paste:
            sys.stdout.write("\x1b[?2004l")
            sys.stdout.flush()


async def read_keys(reader: InputReader, handle_key, gate: AnswerGate | None = None) -> bool:
    """Decode terminal keys with one reader; arrows and pasted text are not Escape.

    Calls ``handle_key`` with each key until it returns true; False when the
    input ended first. ``gate``, the open question's, learns which keys came in one
    read (AnswerGate.read).
    """
    decoder = codecs.getincrementaldecoder("utf-8")("replace")
    finished = False
    keys = []

    def handle():
        """Handle the keys of one read."""
        nonlocal finished
        if not keys:
            return
        if gate is not None:
            gate.read(typed_keys(keys))
        try:
            for key in keys:
                if finished:
                    break
                finished = bool(handle_key(key))
        finally:
            keys.clear()
            if gate is not None:
                gate.done()

    # Damaged mouse reports and escape sequences that no key sends are dropped, so
    # they cannot stop a task or answer a question as an Escape would.
    parser = MouseReports(Vt100Parser(keys.append))
    pending = False
    while not finished:
        try:
            # Escape starts arrows/paste sequences too. An idle prefix is
            # flushed after 150 ms; cancellation removes the fd reader immediately.
            async with asyncio.timeout(0.15 if pending else None):
                chunk = await reader.read()
        except TimeoutError:
            parser.flush()
            pending = False
        else:
            if not chunk:
                return False
            parser.feed(decoder.decode(chunk))
            pending = True
        handle()
    return True


async def yes_or_no(prompt: str, fd: int = 0) -> bool:
    """Ask one question in the terminal and read the answer as one line.

    Enter on its own, or y or yes and Enter, answer yes; n or no and Enter
    answer no, and so do Esc, Ctrl-C, Ctrl-D and the end of the input, at once.
    Other words ask again. The whole answer is read up to its Enter, so no letter
    of a word such as ``yes`` reaches what comes after the question, and what is
    typed after it is discarded. Pasted text and other keys are ignored. Keys
    typed before the question is shown are discarded, so they cannot answer it.
    The answer is written after the question, which ends the line.
    """
    answer, typed = None, ""
    gate = AnswerGate()

    def show(text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()

    def keypress(key) -> bool:
        nonlocal answer, typed
        if key.key in {Keys.Escape, Keys.ControlC, Keys.ControlD}:
            answer = False
        elif key.key in {Keys.ControlM, Keys.ControlJ}:
            if not gate.allows():
                return False  # An Enter held or pressed again as the question appeared.
            word = typed.strip().lower()
            if word in {"", "y", "yes"}:
                answer = True
            elif word in {"n", "no"}:
                answer = False
            else:
                typed = ""
                show(f"\nType y or n, then press Enter.\n{prompt}")
        elif key.key == Keys.ControlH:
            if typed:
                width = get_cwidth(typed[-1])
                typed = typed[:-1]
                show("\b" * width + " " * width + "\b" * width)
        elif len(key.key) == 1 and key.key.isprintable() and len(typed) < 16:
            typed += key.key
            show(key.key)
        if answer is not None:
            # The question again, with the answer in place of what was typed.
            word = "yes" if answer else "no"
            rest = max(0, get_cwidth(typed) - len(word))
            show(("\r" + prompt if typed else "") + word + " " * rest + "\n")
        return answer is not None

    with key_mode(fd, bracketed_paste=os.environ.get("TERM") != "dumb"):
        flush_typed_input(fd)
        show(prompt)
        gate.open()
        if not await read_keys(InputReader(fd), keypress, gate):
            show("no\n")
    return bool(answer)


@dataclass(frozen=True)
class _TimelineAssignment:
    source: str
    target: str
    action: str
    draft: Document
    prompt: asyncio.Future | None
    turn: asyncio.Event | None
    main_buffer: Buffer
    context: str = ""
    branch_origin: tuple[str, str, str] | None = None


class _TimelineTaskCommand(str):
    """Internal dispatch for a task entered in the selected branch's own editor."""


class Terminal:
    # A one-key question (ask_key) open in the full-screen view: its future, the
    # answers by key and the keys shown in the footer.
    _screen_question = None
    # Whether the workspace has a docs index.
    docs_ready = False
    # The mode Tab returns to from docs mode: the one docs mode was entered from.
    docs_return = "build"
    # The style of the footer's notice: quiet for a confirmation such as a copy.
    _footer_style = "class:notice"
    _timeline_assignment: _TimelineAssignment | None = None
    _composer_control = None

    def __init__(
        self, home: Path, mode: str, *, json_mode: bool = False, output: Presenter | None = None
    ):
        self.mode = mode
        # The session's approval mode (ask, auto or sandbox), for the footer; the
        # session loop keeps it current.
        self.approval = "ask"
        # Strict mode, for the footer's sign; the session commands keep it current.
        self.strict = False
        # "ask", "auto" or "sandbox" after Shift-Tab, until the session loop switches.
        self.approval_wanted: str | None = None
        self._footer_notice: str | None = None
        self.draft = ""
        self._draft_processor = DraftProcessor()
        self.json_mode = json_mode
        self.output = output or Presenter(json_mode)
        self.interactive = not json_mode and sys.stdin.isatty() and sys.stdout.isatty()
        self.rich_input = self.interactive and os.environ.get("TERM") != "dumb"
        self.reader = InputReader()
        self.active_cancel: asyncio.Event | None = None
        self.input_task: asyncio.Future | None = None
        # Entries submitted before the session took the previous one, oldest first.
        self._typed_ahead: deque[str] = deque()
        self.input_interrupted = False
        self.exit_signal: int | None = None
        self._tty_settings = None
        self.session = None
        self._old_handlers = {}
        self.on_stop = None
        self._stop_task = None
        self._watching = False
        self._typed_during_task = False
        # Set as the task ends, for the stop reader's last keys (_typed_at_end).
        self._task_ended = False
        self._steer = None
        self._live_draft = ""
        self.context_report = {}
        # True until a task ends in a session that started new; cli.py sets it. A
        # resumed or forked session has context that no report has measured.
        self.new_session = False
        self._screen_active = False
        self._waiting_for_prompt = False
        self.screen = None
        # The Activity panel's model (activity.ActivityModel), kept while the screen is
        # left and opened again; and the job store's rows, which cli.py gives.
        self._activity = None
        self.job_rows = None
        self._screen_approval = None
        self._answer_rest = AnswerRest()
        self._answer_gate = AnswerGate()
        self._approval_draft = None
        self._approval_review = None
        self._approval_request = None
        # The open approval box (terminal_approval.ApprovalBox), or None; and True while
        # its last answer waits in the composer for what to do instead.
        self._box = None
        self._instead = False
        # The list open in place of the composer (terminal_picker.Picker), or None.
        self._picker = None
        # (name, description) of each model /model offers while it is typed; the
        # session's commands fill it when wants_model_names is called.
        self.model_names: list[tuple[str, str]] = []
        self.wants_model_names = None
        self.completer = CommandCompleter(self._model_names)
        # The rows of the command menu (terminal_picker.Picker), made when first shown.
        self._menu = None
        # From the Enter that sends /connect until the next message is awaited: the
        # composer takes no text, so a key pasted between its lists never lands there.
        self._connecting = False
        if self.rich_input:
            # The screen is never drawn through a stream that can drop part of a frame.
            whole_write_streams()
            output_type = PlainVt100Output if "NO_COLOR" in os.environ else Vt100_Output
            output = output_type.from_pty(
                sys.stdout, term=os.environ.get("TERM"), enable_bell=False
            )
            output.enable_cpr = False
            # The terminal's own colours, for a dark or a light background.
            style = Style.from_dict(screen_styles())
            lexer = None
            if color_enabled(sys.stdout):
                from prompt_toolkit.lexers import PygmentsLexer
                from prompt_toolkit.styles.pygments import style_from_pygments_cls
                from pygments.lexers import MarkdownLexer

                lexer = PygmentsLexer(MarkdownLexer)
                style = merge_styles([style_from_pygments_cls(syntax_style()), style])
            self.session = PromptSession(
                history=InputHistory(str(private_history(home))),
                multiline=True,
                # The composer's keys rest while a list is open; it takes every key.
                key_bindings=ConditionalKeyBindings(
                    self._keys(), Condition(lambda: self._picker is None and self._box is None)
                ),
                completer=self.completer,
                # Typing / at the start of a draft opens the command menu as you type.
                complete_while_typing=Condition(
                    lambda: (
                        self.screen is not None
                        and not self._watching
                        and self._timeline_assignment is None
                        and command_draft(self.session.default_buffer.text)
                    )
                ),
                enable_open_in_editor=False,
                color_depth=ColorDepth.DEPTH_1_BIT
                if "NO_COLOR" in os.environ
                # A terminal that says it draws 24-bit colour gets the changes' tints whole.
                else ColorDepth.DEPTH_24_BIT
                if os.environ.get("COLORTERM", "").lower() in {"truecolor", "24bit"}
                else ColorDepth.DEPTH_8_BIT,
                style=style,
                lexer=lexer,
                output=output,
                cursor=CursorShape.BEAM,
                input_processors=[self._draft_processor],
            )
            self.session.default_buffer.on_text_changed += self._draft_processor.changed
            input_window = self.session.layout.current_window
            self._composer_control = input_window.content
            input_window.style = lambda: "" if self.session.app.is_done else "class:composer"
            # A long draft grows to a quarter of the rows, so the conversation stays in view.
            input_window.height = lambda: Dimension(
                min=1, max=max(1, self.session.output.get_size().rows // 4)
            )
            input_window.dont_extend_height = Condition(lambda: self.screen is not None)
            # The message box between two quiet lines across the window, inside the
            # two-cell margins, with no sides: the message line and the draft start at
            # the margin, where the lines start. On a short screen, only the line above.
            framed = Condition(self._framed)
            composer = self.session.layout.container
            box = HSplit(list(composer.children))
            line = Window(
                FormattedTextControl(lambda: self._composer_header(timelines=True)), height=1
            )
            composer.children[:] = [
                ConditionalContainer(line, filter=~is_done),
                box,
                ConditionalContainer(
                    Window(FormattedTextControl(self._composer_header), height=1),
                    filter=framed,
                ),
            ]
            # The command menu drops down under the message box, in the footer's
            # place, instead of floating over the conversation or the footer.
            for container in self.session.layout.walk():
                if isinstance(container, FloatContainer):
                    container.floats = [
                        item
                        for item in container.floats
                        if not isinstance(
                            item.content, CompletionsMenu | MultiColumnCompletionsMenu
                        )
                    ]
            menu_open = Condition(self._menu_open)
            self.session.layout.container.children.append(
                ConditionalContainer(
                    Window(
                        FormattedTextControl(self._command_menu),
                        height=self._menu_height,
                        dont_extend_height=True,
                    ),
                    filter=~is_done & menu_open,
                )
            )
            # One status line under the message box; the command menu takes its place.
            self.session.layout.container.children.append(
                ConditionalContainer(
                    Window(FormattedTextControl(self._footer), height=1),
                    filter=~is_done & ~menu_open,
                )
            )

    async def enter_screen(self):
        """Hide the shell in the alternate buffer without erasing its scrollback."""
        if not self.rich_input or self._screen_active:
            return
        self._screen_active = True
        self.session.message = self._prompt_label
        self.session.placeholder = self._placeholder
        self.session.prompt_continuation = self._continuation
        self.session.default_buffer.read_only = Condition(
            lambda: (
                self._screen_approval is not None
                and not self._instead
                or self._screen_question is not None
                or self._connecting
            )
        )
        self.screen = TerminalScreen(
            self.session,
            self.request_stop,
            notice=self.notice,
            asking=lambda: self._screen_question is not None or self._screen_approval is not None,
            # The session's Activity panel keeps its model when the screen opens again.
            model=self._activity,
            context_window=lambda: self.context_report.get("context_window"),
            jobs=lambda: self.job_rows() if self.job_rows is not None else None,
        )
        self.output.screen = self.screen
        self.input_task = asyncio.get_running_loop().create_future()
        await self.screen.start()

    async def leave_screen(self):
        if self._screen_active:
            self._screen_active = False
            try:
                self._activity = self.screen.panel.model
                await self.screen.close()
            finally:
                self.output.screen = None
                # Whatever the last frame left, the terminal is put back: prompt_toolkit
                # writes only what it believes is still switched on.
                with suppress(OSError, ValueError):
                    sys.stdout.write(SCREEN_OFF)
                    sys.stdout.flush()
                if self._tty_settings is not None:
                    with suppress(termios.error, OSError):
                        termios.tcsetattr(self.reader.fd, termios.TCSANOW, self._tty_settings)

    def _keys(self):
        keys = KeyBindings()

        @keys.add("c-\\", filter=Condition(self._can_open_timelines))
        @keys.add(
            "f4",
            filter=Condition(lambda: bool(self.screen and self.screen.panel.view.graph_available)),
        )
        def timelines(event):
            if not self._connecting:
                self.screen.panel.click(("graph-show",))

        @keys.add("c-m")
        def submit(event):
            if self._screen_question is not None:
                keys_read(self._answer_gate.guard, event)
                self._answer_question("enter")
                return
            buffer = event.current_buffer
            rest = getattr(self, "_answer_rest", None)
            if rest is not None and rest.expects("\r") and rest.draft in (None, buffer.text):
                rest.drop("\r")  # The Enter of an answer typed as its word, as yes.
                if not self._instead:
                    return
                # The Enter of no, where the box asks what to do instead, is an empty
                # Enter there: it declines.
            if self._timeline_task_input():
                self._screen_submit()
                return
            # Enter runs the row highlighted in the menu, as if it were typed in full.
            if buffer.complete_state and buffer.complete_state.current_completion:
                buffer.apply_completion(buffer.complete_state.current_completion)
            if buffer.complete_state:
                buffer.cancel_completion()
            if self.screen:
                self._screen_submit()
            else:
                buffer.validate_and_handle()

        @keys.add("c-j")
        @keys.add("escape", "enter")
        def newline(event):
            if (not self._screen_approval or self._instead) and self._screen_question is None:
                event.current_buffer.insert_text("\n")

        @keys.add("tab")
        def mode(event):
            if (
                self._timeline_assignment is not None
                or self.active_cancel is not None
                or self._screen_question is not None
            ):
                return
            buffer = event.current_buffer
            # While a slash command is being typed, Tab completes it; everywhere else,
            # and when no command matches, it switches modes.
            if command_draft(buffer.text) and self._complete(buffer):
                return
            modes = self.tab_modes()
            if self.mode == "docs":
                # Tab leaves docs mode, for the mode it was entered from.
                self.mode = self.docs_return
            else:
                self.mode = (
                    modes[(modes.index(self.mode) + 1) % len(modes)]
                    if self.mode in modes
                    else modes[0]
                )
            event.app.invalidate()

        @keys.add("s-tab")
        def approval(event):
            # The session loop switches between prompts, like a Tab mode change; the
            # draft stays in the composer.
            if self._timeline_assignment is not None:
                return
            if self._screen_approval is not None or self._screen_question is not None:
                self.notice(QUESTION_SWITCH)
            elif self.active_cancel is not None:
                self.notice(BUSY_SWITCH)
            elif self.mode == "docs":
                self.notice(DOCS_SWITCH)
            elif (
                self.screen
                and self.approval_wanted is None
                and self.input_task is not None
                and not self.input_task.done()
            ):
                self.approval_wanted = NEXT_APPROVAL.get(self.approval, "auto")
                self.input_task.set_result("")

        @keys.add("c-c")
        def clear(event):
            if self._screen_question is not None:
                self._answer_question(None, cancel=True)
            elif self._timeline_assignment is not None and self._screen_approval is None:
                self._restore_assignment_draft(cancelled=True)
            elif self.active_cancel is not None:
                self.request_stop(interrupt=True)
            else:
                self._clear_draft()

        @keys.add("escape")
        def stop(event):
            if self._screen_question is not None:
                self._answer_question(None, cancel=True)
            elif self._timeline_assignment is not None and self._screen_approval is None:
                self._restore_assignment_draft(cancelled=True)
            elif self.screen and self._menu_open():
                # Returning to a slash draft restores its menu, even over an open panel.
                event.current_buffer.cancel_completion()
            elif self.screen and self.screen.panel.close_overlay(by_escape=True):
                pass  # Esc closes the panel over a narrow terminal, and stops nothing.
            elif self.screen and self.screen.panel.esc_dropped():
                pass  # a second Esc just after one left the panel: a double Esc stops nothing
            elif self.active_cancel is not None:
                self.request_stop()
            elif event.current_buffer.complete_state:
                event.current_buffer.cancel_completion()

        @keys.add("c-d")
        def eof(event):
            if self._screen_question is not None:
                self._answer_question(None, cancel=True)
            elif self._timeline_task_input():
                if event.current_buffer.text:
                    event.current_buffer.delete()
                else:
                    self._restore_assignment_draft(cancelled=True)
            elif self._screen_approval is not None:
                self._screen_decide("n")
            elif self.active_cancel is not None:
                self.request_stop()
            elif self.screen and not event.current_buffer.text:
                if self.input_task and not self.input_task.done():
                    self.input_task.set_result(None)
            elif not event.current_buffer.text:
                event.app.exit(exception=EOFError())
            else:
                event.current_buffer.delete()

        @keys.add("pageup")
        @keys.add("pagedown")
        def scroll(event):
            if self.screen:
                info = self.screen.conversation.window.render_info
                step = max(1, info.window_height - 2) if info else 10
                self.screen.conversation.scroll(
                    -step if event.key_sequence[0].key == Keys.PageUp else step
                )

        @keys.add("c-end")
        def latest(event):
            if self.screen:
                self.screen.conversation.latest()

        @keys.add("c-o")
        def steps(event):
            if self.screen and self.screen.panel.may_browse():
                opened = self.screen.toggle_steps()
                if not self.screen.conversation.has_steps:
                    line = "No steps yet: each task's reads, searches, edits and commands fold here"
                elif opened:
                    line = "Step output shown · Ctrl-O folds it again"
                else:
                    line = "Step output folded · Ctrl-O shows it"
                self.notice(line, quiet=True)

        # The approval box (terminal_approval) owns every key while it is open; while its
        # last answer waits for what to do instead, y, s and n are text in the composer.

        # The rest of an answer typed as its word, such as the e, s and Enter of yes,
        # answers nothing and reaches neither the draft nor the next question (a box
        # drops it with _drops_rest).
        def rest_of_answer(text):
            return Condition(
                lambda: (
                    self._answer_rest.expects(text)
                    and self._answer_rest.draft in (None, self.session.default_buffer.text)
                )
            )

        letters = {letter for word in ANSWER_WORDS.values() for letter in word[1:]}
        for letter in sorted(letters | {letter.upper() for letter in letters}):
            keys.add(letter, filter=rest_of_answer(letter))(
                lambda event: self._answer_rest.drop(event.data)
            )

        # While a one-key question is open, typed text answers it or is ignored;
        # Enter, Esc, Ctrl-C, Ctrl-D, Tab and Shift-Tab are handled above.
        questioning = Condition(lambda: self._screen_question is not None)

        @keys.add(Keys.Any, filter=questioning)
        @keys.add(Keys.BracketedPaste, filter=questioning)
        # prompt_toolkit gives these keys a search of the read-only message box, which
        # would come first; while a question is open, they are the question's.
        @keys.add("n", filter=questioning, eager=True)
        @keys.add("N", filter=questioning, eager=True)
        @keys.add("/", filter=questioning, eager=True)
        @keys.add("?", filter=questioning, eager=True)
        def question_key(event):
            keys_read(self._answer_gate.guard, event)
            # prompt_toolkit hands this binding the key that was typed; a paste answers
            # nothing.
            data = event.data if event.key_sequence[0].key != Keys.BracketedPaste else ""
            if len(data) == 1:
                self._answer_question(data.lower())

        return keys

    def _menu_open(self) -> bool:
        if self._timeline_task_input():
            return False
        state = self.session.default_buffer.complete_state
        return bool(state and state.completions) and not (
            self._picker or (self.screen and self.screen.panel_has_keys())
        )

    def _menu_rows(self) -> int:
        """The menu's rows at most: half the screen, less the composer's own rows."""
        rows = self.session.output.get_size().rows
        return max(1, rows // 2 - 2)

    def _menu_height(self):
        state = self.session.default_buffer.complete_state
        shown = len(state.completions) if state else 0
        return Dimension.exact(min(max(1, shown), self._menu_rows()) + 1)

    def _command_menu(self):
        """The commands or names that match the draft, the highlighted one marked, and
        the keys; the same rows and key line as a list of terminal_picker."""
        from .terminal_picker import Choice, Picker

        state = self.session.default_buffer.complete_state
        if not state or not state.completions:
            return []
        if self._menu is None:
            self._menu = Picker("")
        self._menu.set_choices(
            Choice(str(index), item.display_text, (item.display_meta_text,))
            for index, item in enumerate(state.completions)
        )
        self._menu.cursor = state.complete_index
        keys = [("↑↓", "move"), ("Tab", "complete"), ("Enter", "run"), ("Esc", "close")]
        lines = self._menu.render_menu(terminal_columns(sys.stdout), self._menu_rows(), keys)
        fragments = []
        for line in lines:
            fragments += [*line, ("", "\n")]
        return fragments[:-1]

    def _model_names(self) -> list[tuple[str, str]]:
        if self.wants_model_names is not None:
            self.wants_model_names()
        return self.model_names

    def model_names_changed(self) -> None:
        """Offer the model names again after a server answered, unless one is selected."""
        if self.screen is None or self._picker is not None or self._watching:
            return
        if self._screen_approval is not None:
            return
        buffer = self.session.default_buffer
        state = buffer.complete_state
        if buffer.text.startswith("/model ") and (state is None or state.complete_index is None):
            buffer.cancel_completion()
            buffer.start_completion(select_first=False)

    def _complete(self, buffer) -> bool:
        """Apply the only completion, or select the next one in the menu.

        Choices are computed here, not by the menu's background search, so a key
        pressed while that search runs still selects a completion. Returns False
        when nothing matches.
        """
        state = buffer.complete_state
        if state is not None and state.complete_index is not None and state.completions:
            buffer.complete_next()
            return True
        choices = list(self.completer.get_completions(buffer.document, None))
        if len(choices) == 1:
            buffer.apply_completion(choices[0])
        elif choices:
            buffer.complete_state = CompletionState(buffer.document, completions=choices)
            buffer.go_to_completion(0)
        return bool(choices)

    def _complete_only_match(self, buffer) -> bool:
        """Complete a partly typed command that only one command matches.

        A full command, such as /mode while /model also exists, is left as typed, and
        so is a model name after /model: it may name a model no server lists.
        """
        text = buffer.text
        if not command_draft(text) or text in COMMANDS or not buffer.document.is_cursor_at_the_end:
            return False
        if text.startswith("/model "):
            return False
        choices = list(self.completer.get_completions(buffer.document, None))
        if len(choices) != 1:
            return False
        buffer.apply_completion(choices[0])
        return True

    def _clear_draft(self):
        """Clear the idle draft, keep it in memory for Up, and say how to get it back."""
        buffer = self.session.default_buffer
        if buffer.text.strip():
            buffer.history.keep_unsaved(buffer.text)
            notice = "Draft cleared · Up brings it back · Ctrl-D quits"
        else:
            notice = "Nothing to clear · Ctrl-D or /quit saves and exits"
        buffer.reset()
        if self.screen is None:
            return
        self.screen.set_activity("  " + styled(notice, "muted", color_enabled(sys.stdout)))

        def expire():
            if self.screen is not None and notice in self.screen.activity:
                self.screen.set_activity("")

        asyncio.get_running_loop().call_later(4, expire)

    def notice(self, text: str, *, quiet: bool = False) -> None:
        """Show one line in the footer for a few seconds, without touching the conversation.

        A task may be writing a reply there, which a line in between would split. A
        quiet line, such as a copy's confirmation, is muted.
        """
        if self.screen is None:
            return
        self._footer_notice = text
        self._footer_style = "class:hint" if quiet else "class:notice"
        self.session.app.invalidate()

        def expire():
            if self._footer_notice == text:
                self._footer_notice = None
                self.session.app.invalidate()

        asyncio.get_running_loop().call_later(NOTICE_SECONDS, expire)

    def tab_modes(self) -> tuple[str, ...]:
        """The modes Tab cycles through, in the mode table's order. Docs mode is not
        among them: /docs turns it on, and Tab there leaves it."""
        return tuple(name for name, mode in MODES.items() if mode.tab)

    def _approval_label(self):
        # Only Auto, which asks least on this computer, stands out.
        if self.approval == "auto":
            return ("class:approval-auto", "auto")
        return ("class:approval-ask", "sandbox" if self.approval == "sandbox" else "ask")

    def _strict_label(self):
        return [("class:hint", " · "), ("class:approval-strict", "strict")] if self.strict else []

    # The model the status line names; the session sets it (cli.py).
    model_label = None

    def _framed(self) -> bool:
        """Whether the message box has its line below as well as the one above: while
        it is open, on a screen of COMPOSER_FRAME_ROWS rows or more."""
        return (
            not self.session.app.is_done
            and self.session.output.get_size().rows >= COMPOSER_FRAME_ROWS
        )

    def _can_open_timelines(self) -> bool:
        return bool(
            self.screen
            and self._timeline_assignment is None
            and not self._connecting
            and self.screen.panel.may_browse()
            and self.screen.panel.view.graph_available
            and self.session.app.layout.has_focus(self.session.default_buffer)
        )

    def _click_timelines(self, event):
        if self.screen.selection.clicked_link("timelines", event) and self._can_open_timelines():
            self.screen.panel.click(("graph-show",))

    def _composer_header(self, *, timelines=False):
        """The composer frame. The upper edge also offers the session's Timelines."""
        width = max(1, terminal_columns(sys.stdout) - 4)
        if timelines and self._can_open_timelines():
            label = "[ Timelines · Ctrl-\\ ]" if width >= 28 else "[ Timelines ]"
            if width >= len(label) + 2:
                return [
                    ("class:rule", "  " + "─" * (width - len(label) - 1) + " "),
                    ("class:panel-accent", label, self._click_timelines),
                ]
        return [("class:rule", "  " + "─" * width)]

    def _box_columns(self) -> int:
        """The cells a row of the message box holds, its mark included: from the margin
        up to the right margin."""
        return terminal_columns(sys.stdout) - 2

    def _continuation(self, width, line_number, wrap_count):
        """What starts each further row of a draft: two cells in from the mode's name."""
        return "    "

    def _placeholder(self):
        # A search or the focused Activity window shows its own input and keys.
        if self.session.app.layout.is_searching or (self.screen and self.screen.panel_has_keys()):
            return []
        label = sum(len(text) for _, text in self._prompt_label())
        width = max(1, self._box_columns() - label)
        text = MODE_PLACEHOLDERS[self.mode]
        if self._instead:
            text = "Say what to do instead, or press Enter to just decline."
        elif self._screen_approval and self._confirming():
            does = confirm_answer(self._approval_request or {}).removeprefix("Yes, ")
            text = f"Answer the question above: y, {does}; any other key declines."
        elif self._screen_approval:
            text = "Answer the question above: y allows, n declines."
        elif self._screen_question:
            keys = ", ".join(f"{key} {label}" for key, label in self._screen_question[2])
            text = f"Answer the question above: {keys}."
        elif self._timeline_task_input():
            text = (
                "Describe the task for this agent…"
                if self._timeline_assignment.action == "start"
                else "Describe the task for this branch…"
            )
        elif self._watching:
            if self._steer:
                text = "Add a correction while Gear Fifth works…"
            else:
                text = "Draft your next message…"
        return [("class:placeholder", fit_text(text, width))]

    def _prompt_label(self):
        """The message box's mark: the mode, as in plain output, where Tab changes it;
        Update while a typed line corrects the running task."""
        if self.session.app.is_done:
            return [("class:label", "  › ")]
        if self._timeline_task_input():
            label = "New agent" if self._timeline_assignment.action == "start" else "Assign task"
            return [("class:label", f"  {label} › ")]
        updating = self._watching and self._steer and not self._screen_approval
        mark = "Update" if updating else self.mode
        return [(f"class:mode-{self.mode}", f"  {mark} › ")]

    def _key_hints(self) -> list[tuple[str, str]]:
        """The keys the status line names while the message box is empty, the most
        useful first; a narrow terminal shows fewer. /help lists every key."""
        if self.screen and self.screen.panel_has_keys():
            return [("Ctrl-G", "back to chat")]
        if self._timeline_assignment is not None and not (
            self._screen_approval or self._screen_question or self._picker
        ):
            verb = "start agent" if self._timeline_assignment.action == "start" else "assign task"
            return [("Enter", verb), ("Esc", "cancel")]
        if self.session.default_buffer.text:
            if self._watching and not (
                self._instead or self._screen_approval or self._screen_question
            ):
                escape = self.screen.running_escape_hint() if self.screen else "stop"
                return [("Esc", escape)] if escape else []
            return []
        steps = self.screen is not None and self.screen.conversation.has_steps
        if self._instead:
            return [("Enter", "declines"), ("Esc", "stop")]
        if self._screen_approval and self._confirming():
            does = confirm_answer(self._approval_request or {}).removeprefix("Yes, ")
            return [("y", does), ("any other key", "no"), ("Esc", "stop")]
        if self._screen_approval:
            return [("y", "yes"), ("n", "no"), ("Esc", "stop")]
        if self._screen_question:
            return list(self._screen_question[2])[:3]
        timeline = (
            [("Ctrl-G", "timeline")] if self.screen and not self.screen.panel.visible() else []
        )
        if self._watching:
            escape = self.screen.running_escape_hint() if self.screen else "stop"
            keys = [("Esc", escape)] if escape else []
            if self._steer:
                keys.append(("Enter", "update"))
            return keys + timeline + ([("Ctrl-O", "steps")] if steps else [])
        if self.mode == "docs":
            return [("/docs", "turns it off"), *timeline, ("/", "commands")]
        return [
            ("Tab", "mode"),
            *timeline,
            ("/", "commands"),
            ("Shift-Tab", "permissions"),
            ("Ctrl-O", "steps") if steps else ("Ctrl-J", "new line"),
        ]

    def _status_items(self) -> tuple[list, list, list]:
        """Ask, Auto or Sandbox with the strict sign, the model and the context, as parts;
        docs mode makes no changes and runs no commands, so it has none of them."""
        approval = [] if self.mode == "docs" else [self._approval_label(), *self._strict_label()]
        context, role = context_label(self.context_report, new_session=self.new_session)
        context = [("class:hint" if role == "muted" else "class:context-full", context)]
        model = ""
        if callable(self.model_label):
            with suppress(Exception):
                model = " ".join(str(self.model_label() or "").split())
        return approval, [("class:hint", model)] if model else [], context

    def _footer(self):
        """The one status line under the message box, dim: Ask, Auto or Sandbox and the
        strict sign, the model and the context on the left; while the box is empty, the
        keys on the right. As the terminal narrows, all keys but the first go, from the
        last, then the model, then the first key, then the context; the mode and the strict
        sign stay at every width. A notice, such as how a copy went, takes the whole
        line for a few seconds."""
        width = max(1, terminal_columns(sys.stdout) - 4)
        if self._footer_notice:
            return [("", "  "), (self._footer_style, fit_text(self._footer_notice, width))]
        approval, model, context = self._status_items()
        # While the Activity panel is hidden, what it would show first ("F2 needs you"):
        # after the context, and the first thing to go when the line is short.
        item = self.screen.panel.status_item() if self.screen else []

        def joined(*groups):
            parts = []
            for group in groups:
                if group:
                    parts += ([("class:hint", " · ")] if parts else []) + group
            return parts

        def cells(parts):
            return sum(get_cwidth(text) for _, text in parts)

        def keys(hints):
            return [
                ("class:hint-key" if role == "label" else "class:hint", text)
                for role, text in shortcut_hints(hints)
            ]

        hints = self._key_hints()
        if (
            self._timeline_assignment
            and not self.screen.panel_has_keys()
            and not (self._screen_question or self._screen_approval or self._picker)
        ):
            shortcuts = keys(hints)
            context = self._timeline_assignment.context
            room = width - cells(shortcuts) - 3
            if context and room >= 7:
                if room < 20:
                    context = context.removeprefix("From ")
                return [
                    ("", "  "),
                    ("class:hint", fit_text(context, room)),
                    ("", " · "),
                    *shortcuts,
                ]
            return [("", "  "), *fit_parts(shortcuts, width)]

        def options(context):
            candidates = [
                (joined(approval, model, context), hints[:n]) for n in range(len(hints), 0, -1)
            ]
            if model and hints:
                # The model's start, when the line still has room for it beside one key.
                room = width - cells(joined(approval, context)) - cells(keys(hints[:1])) - 6
                if room >= 12:
                    short = [("class:hint", fit_text(model[0][1], room))]
                    candidates.append((joined(approval, short, context), hints[:1]))
            candidates += [(joined(approval, context), hints[:1])] if hints else []
            if self._watching and hints and hints[0][0] == "Esc":
                # Even beside a draft on a five-row terminal, keep the active key visible.
                candidates.append((approval, hints[:1]))
            return candidates + [
                (joined(approval, model, context), []),
                (joined(approval, context), []),
            ]

        candidates = options(joined(context, item)) + options(context) if item else options(context)
        for left, shown in candidates:
            right = keys(shown)
            # The keys keep a clear gap from the status.
            if cells(left) + (3 + cells(right) if right else 0) <= width:
                return [("", "  "), *(align_right(left, right, width) if right else left)]
        return [("", "  "), *fit_parts(joined(approval) or context, width)]

    def timeline_prompt_ready(self, source_session: str) -> bool:
        """Whether the named session is waiting for an ordinary full-screen prompt."""
        return bool(
            self._waiting_for_prompt
            and self.screen is not None
            and self.screen.panel.session_id == source_session
            and self.input_task is not None
            and not self.input_task.done()
            and self.active_cancel is None
            and not self._watching
            and not self._connecting
            and self._screen_approval is None
            and self._screen_question is None
            and self._picker is None
            and self.approval_wanted is None
            and not self.exit_signal
        )

    def queue_timeline_session(self, source_session: str, target_session: str, *, prompt) -> bool:
        """Wake the original idle prompt without submitting or editing its draft."""
        if (
            self._timeline_assignment is not None
            or self.input_task is not prompt
            or not self.timeline_prompt_ready(source_session)
        ):
            return False
        from .session import validate_session_id

        self.input_task.set_result("/resume " + validate_session_id(target_session))
        return True

    def prepare_timeline_command(self, source, target, action) -> bool:
        """Edit an assignment beside the saved draft, or open a branch approval for review."""
        from .session import validate_session_id

        running = action in ("assign", "start") and self._timeline_running_prompt(source)
        if self._timeline_assignment is not None or not (
            running or self.timeline_prompt_ready(source)
        ):
            return False
        if action == "start":
            session_id, separator, seq = (
                target.partition(":") if isinstance(target, str) else ("", "", "")
            )
            if not separator or re.fullmatch(r"[1-9][0-9]*", seq) is None:
                raise GearFifthError("invalid_arguments", "Invalid checkpoint ID")
            validate_session_id(session_id)
        else:
            validate_session_id(target)
        if action in ("assign", "start"):
            buffer = self.session.default_buffer
            describe = getattr(self.screen.panel, "timeline_task_context", None)
            view = getattr(self.screen.panel, "view", None)
            branch_origin = (
                (target, view.graph_heads, view.chosen)
                if view and view.graph_heads is not None and view.chosen
                else None
            )
            self._timeline_assignment = _TimelineAssignment(
                source,
                target,
                action,
                buffer.document,
                self.input_task,
                self.active_cancel if running else None,
                buffer,
                describe(target, action) if describe else "",
                branch_origin,
            )
            # The task never shares Main's draft, cursor, completion or undo history.
            self._show_timeline_buffer(
                Buffer(
                    name=buffer.name,
                    read_only=buffer.read_only,
                    on_text_changed=self._draft_processor.changed,
                )
            )
        elif action == "review":
            self.input_task.set_result(f"/timelines review {target}")
        else:
            return False
        if not self.screen.panel.close_overlay():
            self.screen.panel.leave()
        self.session.app.invalidate()
        return True

    def _timeline_task_input(self):
        return bool(
            self._timeline_assignment
            and not (self._screen_question or self._screen_approval or self._picker)
        )

    def _show_timeline_buffer(self, buffer):
        self.session.default_buffer = buffer
        if self._composer_control is not None:
            self._composer_control.buffer = buffer

    def _timeline_running_prompt(self, source):
        return bool(
            self.screen
            and self.screen.panel.session_id == source
            and self._watching
            and self._steer
            and self.active_cancel is not None
            and not self.active_cancel.is_set()
            and self._screen_question is None
            and self._screen_approval is None
            and self._picker is None
            and not self._connecting
            and not self._instead
            and not self.exit_signal
        )

    def _restore_assignment_draft(self, *, cancelled=False):
        saved, self._timeline_assignment = self._timeline_assignment, None
        if saved is not None:
            self._show_timeline_buffer(saved.main_buffer)
            self.draft = saved.draft.text
            if self._screen_approval is not None:
                self._approval_draft = saved.draft
            if cancelled and saved.branch_origin and self.screen.panel.session_id == saved.source:
                panel = self.screen.panel
                if (
                    panel.view.page == "timelines"
                    and (panel.view.graph_heads, panel.view.chosen) == saved.branch_origin[1:]
                ):
                    panel.enter()
            self.session.app.invalidate()

    def _submit_assignment(self, text):
        saved = self._timeline_assignment
        ready = (
            self.active_cancel is saved.turn and self._timeline_running_prompt(saved.source)
            if saved.turn is not None
            else self.input_task is saved.prompt and self.timeline_prompt_ready(saved.source)
        )
        if not ready:
            self._restore_assignment_draft()
            self.notice("The active prompt changed before the task could be assigned")
            return
        if not text.strip():
            self._restore_assignment_draft(cancelled=True)
            return
        verb = "start" if saved.action == "start" else "run"
        command = _TimelineTaskCommand(f"/timelines {verb} {saved.target} " + text)
        if not timeline_run_input(command) or (
            saved.turn is not None and command_during_task(command)[0] != "now"
        ):
            self._restore_assignment_draft()
            self.notice("This session cannot dispatch the branch task")
            return
        if (
            saved.action == "start"
            and saved.branch_origin
            and self.screen.panel.session_id == saved.source
        ):
            self.screen.panel.view.graph_start_origin = saved.branch_origin
        self._restore_assignment_draft()
        if saved.turn is None:
            saved.prompt.set_result(command)
        else:
            self.session.app.create_background_task(
                self._dispatch_assignment(saved, command, self._steer)
            )

    async def _dispatch_assignment(self, saved, command, dispatch):
        if self.active_cancel is not saved.turn or not self._timeline_running_prompt(saved.source):
            self.notice("The foreground task changed before the assignment was sent")
            return
        try:
            await dispatch(command)
        except GearFifthError as error:
            self.notice(error.message)

    async def prompt(self) -> str | None:
        try:
            if self.screen:
                if (
                    self._timeline_assignment is None
                    and self.draft
                    and not self.session.default_buffer.text
                ):
                    self.session.default_buffer.reset(Document(self.draft, len(self.draft)))
                if self.input_task is None:
                    self.input_task = asyncio.get_running_loop().create_future()
                    if self._typed_ahead:
                        self.input_task.set_result(self._typed_ahead.popleft())
                if not self.input_task.done():
                    self._connecting = False  # A /connect sent earlier has finished.
                self.session.app.invalidate()
                self._waiting_for_prompt = True
                try:
                    text = await self.screen.wait(self.input_task)
                finally:
                    self._waiting_for_prompt = False
                    if self._timeline_assignment is not None:
                        self._restore_assignment_draft()
                if text and text.strip() and not isinstance(text, _TimelineTaskCommand):
                    from .connect_command import shown_line

                    self.output.user_message(shown_line(text))
                return text
            elif self.session:
                self.input_task = asyncio.create_task(
                    self.session.prompt_async(
                        self._prompt_label,
                        default=self.draft,
                        placeholder=self._placeholder,
                        prompt_continuation=self._continuation,
                        # Gear Fifth owns SIGINT across both prompt and task phases.
                        # The editor otherwise removes our handler on exit.
                        handle_sigint=False,
                    )
                )
            else:
                if self._typed_ahead:
                    # A command typed while the last task ran runs now.
                    text = self._typed_ahead.popleft()
                    if self.interactive:
                        print(f"{self.mode} › {text}", flush=True)
                    return text
                if self.interactive:
                    print(f"{self.mode} › ", end="", flush=True)
                self.input_task = asyncio.create_task(self.reader.line())
                text = await self.input_task
                # The rest of an approval's word, such as es after the y of yes.
                return "" if self.interactive and self._answer_rest.drop_line(text) else text
            return await self.input_task
        except EOFError:
            return None
        except asyncio.CancelledError:
            if self.exit_signal:
                return None
            if self.input_interrupted:
                return ""
            raise
        finally:
            self.input_task = None
            self.draft = ""
            self.input_interrupted = False

    def _screen_submit(self):
        buffer = self.session.default_buffer
        text = buffer.text
        if self._instead:
            # The box's last answer: what is typed reaches the model with the refusal,
            # as a correction during a task does; an empty Enter just declines.
            refused = instead_command(text)
            if refused is not None:
                self.notice(refused)  # a command is never what the model is told
            elif text.strip() and self._steer:
                buffer.append_to_history()
                buffer.reset()
                self._stop_task = asyncio.create_task(self._screen_steer(text))
            else:
                self._screen_decide("n")
            return
        if self._screen_approval:
            if self._confirming():
                if self._key_may_answer():
                    self._screen_decide("n")
            elif switch_command(text):
                self.notice(not_now(text, QUESTION_SWITCH))
            return
        if self._timeline_assignment is not None:
            self._submit_assignment(text)
            return
        if not text.strip():
            # An idle empty Enter still returns, so a Tab mode change applies now.
            if not self._watching and self.input_task is not None and not self.input_task.done():
                self.input_task.set_result(text)
            return
        # A command typed in part that only one command matches runs as that command,
        # not as an unknown one.
        if not self._watching and self._complete_only_match(buffer):
            text = buffer.text
        from .connect_command import session_refusal

        refusal = session_refusal(text)
        if refusal is not None:
            # Words after /connect's service may be a key: never sent, kept or shown again.
            buffer.reset()
            if self._watching:
                self.notice(refusal)
            else:
                self.output.note(refusal, role="warning")
            return
        # Keys that arrive before the flow's lists open never reach the composer.
        self._connecting = self._connecting or (
            not self._watching and text.split()[:1] == ["/connect"]
        )
        if self._watching:
            decision, line = command_during_task(text)
            if decision == "after":
                # A command is not a correction for the model: it runs when the task ends.
                self._typed_ahead.append(command_text(text))
                self.notice(line)
                buffer.append_to_history()
                buffer.reset()
                return
            if decision in {"switch", "refuse", "unknown"}:
                self.notice(line)  # The draft stays for after the task.
                return
            if (
                not self._steer
                or self.active_cancel.is_set()
                or self._stop_task
                and not self._stop_task.done()
            ):
                return
            if len(text.encode()) > 8192 and not timeline_text_input(text):
                self.output.write("Keep a task update within 8 KiB.", role="warning")
                return
            self._stop_task = asyncio.create_task(self._screen_steer(text))
        elif self.input_task is not None and not self.input_task.done():
            self.input_task.set_result(text)
        else:
            self._typed_ahead.append(text)
        self.screen.conversation.latest()
        buffer.append_to_history()
        buffer.reset()

    async def _screen_steer(self, text):
        try:
            await self._steer(text)
        except GearFifthError as error:
            self.output.write(error.message, role="warning")
            self._restore_screen_draft(text)
        except asyncio.CancelledError:
            self._restore_screen_draft(text)
            self.output.write(
                "  Update delivery is unknown; review the conversation before sending it again.",
                role="warning",
            )
            raise

    def _restore_screen_draft(self, text):
        buffer = self.session.default_buffer
        previous = self._approval_draft if self._approval_draft is not None else buffer.document
        restored = text + ("\n\n" + previous.text if previous.text else "")
        document = Document(restored, len(restored))
        if self._screen_approval:
            self._approval_draft = document
        buffer.set_document(document, bypass_readonly=True)

    def _confirming(self) -> bool:
        """Whether the open question is strict mode's second one."""
        return bool((self._approval_request or {}).get("confirm"))

    def _screen_decide(self, answer, *, typed=False):
        if not self._screen_approval:
            return
        if self._confirming() and answer != "y":
            answer = "n"
        future, scopes = self._screen_approval
        if future.done() or answer == "s" and "session" not in scopes:
            return
        if typed:
            self._answer_rest.start(answer)
        self.screen.conversation.latest()
        future.set_result(
            {"decision": "approve", "scope": "session" if answer == "s" else "once"}
            if answer in {"y", "s"}
            else {"decision": "reject", "note": "User declined"}
        )
        # Closed at once: keys typed right after the answer, in the same moment, go
        # to the composer as typed, not to the question that has been answered.
        self._close_screen_approval(future)

    def _close_screen_approval(self, future):
        """Give the composer back its draft and its keys, once the question ends."""
        if not self._screen_approval or self._screen_approval[0] is not future:
            return
        # The box gives the composer the focus back now, not when the task resumes.
        self._close_box()
        self._screen_approval = None
        self.session.default_buffer.set_document(self._approval_draft, bypass_readonly=True)
        self._approval_draft = None
        # Typing anything else into the draft ends the answer's word.
        self._answer_rest.draft = self.session.default_buffer.text
        self.session.app.invalidate()

    async def _approve_screen(self, request):
        """Ask in a box in place of the composer (terminal_approval); the draft stays."""
        from .terminal_approval import ApprovalBox

        future = asyncio.get_running_loop().create_future()
        self._approval_draft = self.session.default_buffer.document
        self._screen_approval = future, request.get("scopes", ["once"])
        self.session.app.key_processor.reset()
        termios.tcflush(self.reader.fd, termios.TCIFLUSH)
        self.screen.conversation.latest()
        self.output.approval_opened()
        box = ApprovalBox(
            request,
            Path(request["timeline_workspace"])
            if "timeline_workspace" in request
            else self.output.workspace,
            instead=bool(self._steer and self._watching),
            on_choose=self._box_chosen,
            on_stop=lambda interrupt: self.request_stop(interrupt=interrupt),
        )
        box.on_change = self.session.app.invalidate
        box.drops = self._drops_rest
        self._box = box
        self.screen.open_approval(box)
        try:
            return await self.screen.wait(future)
        except EOFError:
            self.request_stop()
            return {"decision": "reject", "note": "Terminal closed"}
        finally:
            # The presenter records the answer below the question. An answer has
            # closed it already; the end of the input or the screen has not.
            self._instead = False
            self._close_screen_approval(future)

    def _drops_rest(self, text: str) -> bool:
        """Whether ``text``, one key at the box, is the rest of the answer typed as its
        word at the question before (AnswerRest), such as the s or Enter of yes; it is
        dropped and answers nothing."""
        rest = self._answer_rest
        if rest.expects(text) and rest.draft in (None, self.session.default_buffer.text):
            return rest.drop(text)
        return False

    def _close_box(self) -> None:
        if self._box is not None:
            self._box = None
            self.screen.close_picker()

    def _box_chosen(self, key: str) -> None:
        """An answer chosen in the box: y, s, n or "decline" (Ctrl-D, a plain no)."""
        box = self._box
        if box is None:
            return
        self.output.approval_record(box.record())
        # Chosen by its letter, the answer may be typed as its word: the rest is dropped.
        typed = box.pressed in ANSWER_WORDS
        if key == "n" and box.instead:
            # Wait in the composer for what to do instead; the question stays open.
            self._close_box()
            self._instead = True
            self.session.default_buffer.set_document(Document("", 0), bypass_readonly=True)
            if typed:
                # The o and Enter of no; typing anything else there ends the word.
                self._answer_rest.start(key)
                self._answer_rest.draft = ""
            self.session.app.invalidate()
            return
        self._screen_decide("n" if key == "decline" else key, typed=typed)

    def _key_may_answer(self, write=None) -> bool:
        """Whether a key may answer the single-key question that is open (AnswerGate): an
        approval, strict mode's second question or a question of ask_key. A key that may
        not is ignored, never kept, and the first one is told why."""
        if self._answer_gate.allows():
            return True
        if self._answer_gate.tell():
            (write or self.notice)(EARLY_KEY)
        return False

    def _early_line(self, text: str) -> None:
        self.output.write(f"  {text}", role="warning")

    def _answer_question(self, key: str | None, *, cancel: bool = False) -> None:
        if self._screen_question is None:
            return
        future, answers, _hints = self._screen_question
        if future.done() or not cancel and key not in answers:
            return
        if cancel or self._key_may_answer():
            future.set_result(None if cancel else answers[key])

    async def ask_key(
        self, question: str, answers: dict[str, str], hints: list[tuple[str, str]]
    ) -> str | None:
        """Ask one question and return the answer of the one key pressed.

        ``answers`` maps keys, "enter" or a lowercase letter, to answers; ``hints``
        names the keys after the question and in the footer. Esc, Ctrl-C, Ctrl-D and
        the end of the input answer None, as a JSON run does. Other keys and pasted
        text are ignored, and keys typed before the question are discarded, so they
        cannot answer it. Without a terminal the answer is a line: an empty line is
        Enter, otherwise its first letter.
        """
        if self.json_mode:
            return None
        hint = " · ".join(f"{key} {label}" for key, label in hints)
        if self.screen:
            future = asyncio.get_running_loop().create_future()
            self._screen_question = future, answers, hints
            self.session.app.key_processor.reset()
            flush_typed_input(self.reader.fd)
            self.screen.conversation.latest()
            self.output.row([("", "  "), ("label", question), ("muted", "  " + hint)])
            self._answer_gate.open()
            try:
                return await self.screen.wait(future)
            except EOFError:
                return None
            finally:
                self._screen_question = None
                self.session.app.invalidate()
        if self.interactive:
            answer = None

            def keypress(key) -> bool:
                nonlocal answer
                if key.key in {Keys.Escape, Keys.ControlC, Keys.ControlD}:
                    return True
                name = (
                    "enter"
                    if key.key in {Keys.ControlM, Keys.ControlJ}
                    else key.key.lower()
                    if isinstance(key.key, str) and len(key.key) == 1
                    else None
                )
                if name in answers and self._key_may_answer(self._early_line):
                    answer = answers[name]
                    return True
                return False

            with self._key_mode():
                flush_typed_input(self.reader.fd)
                self.reader.buffer.clear()
                self.output.write(f"{question}  {hint} ", end="")
                self._answer_gate.open()
                await self._read_keys(keypress)
                self.output.write(answer or "no")
            return answer
        self.output.write(f"{question}  {hint} ", end="")
        line = await self.reader.line()
        self.output.write()
        if line is None:
            return None
        word = line.strip().lower()
        return answers.get("enter" if not word else word[:1])

    async def choose(self, picker) -> str | None:
        """Open ``picker`` (a terminal_picker.Picker) in place of the composer and return
        the value chosen, or None after Esc or Ctrl-C or when the screen closes.

        Every key goes to the list while it is open: none reaches the draft, the
        mode tabs or the composer's other keys, and the draft is the same after.
        Only the full-screen terminal has a picker; elsewhere this raises.
        """
        if self.screen is None or self._picker is not None:
            raise GearFifthError("unavailable", "No list can be opened here")
        future = asyncio.get_running_loop().create_future()
        picker.on_close = lambda value: None if future.done() else future.set_result(value)
        picker.on_change = self.session.app.invalidate
        if getattr(picker, "answers_on_key", False):  # a Picker; a Field has none
            # A list that a single key chooses from (the /model menu, a y or n list):
            # keys typed before it opened choose nothing in it, and a key chooses only
            # by the stray-key rule of a question.
            self.session.app.key_processor.reset()
            flush_typed_input(self.reader.fd)
            picker.guard = AnswerGuard()
            picker.guard.shown()
        self._picker = picker
        self.screen.open_picker(picker)
        try:
            return await self.screen.wait(future)
        except EOFError:
            return None
        finally:
            picker.closed = True
            picker.on_change = None
            self._picker = None
            self.screen.close_picker()

    async def approve(self, request: dict) -> dict:
        if self.json_mode:
            return {
                "decision": "reject",
                "note": "Interactive approval is unavailable in JSON mode",
            }
        self._approval_request = request
        width, height = self._review_size(request)
        self._approval_review = ApprovalReview(request["action"], width=width, height=height)
        if self.screen:
            try:
                return await self._approve_screen(request)
            finally:
                self._approval_review = self._approval_request = None
        scopes = request.get("scopes", ["once"])
        fd = self.reader.fd
        try:
            await self._pause_stop_input()
            if self.interactive:
                decision = {"decision": "reject", "note": "User declined"}

                def keypress(key):
                    nonlocal decision
                    # The rest of the word that answered the previous question.
                    if self._answer_rest.drop(AnswerRest.text(key)):
                        return False
                    if key.key in {Keys.Escape, Keys.ControlC}:
                        self.request_stop(interrupt=key.key == Keys.ControlC)
                        decision = {"decision": "reject", "note": "Task stopped by user"}
                        return True
                    answer = key.key.lower() if isinstance(key.key, str) else ""
                    if self._confirming():
                        # Strict mode's second question: anything but y is a no, once a
                        # key may answer it.
                        if not self._key_may_answer(self._early_line):
                            return False
                        if answer == "y":
                            self._answer_rest.start(answer)
                            decision = {"decision": "approve", "scope": "once"}
                        return True
                    if self._review_approval(answer):
                        return False
                    offered = answer in {"y", "n"} or answer == "s" and "session" in scopes
                    if offered and not self._key_may_answer(self._early_line):
                        # A held or doubled key from the question before answers nothing.
                        return False
                    if answer in {"y", "n"} or answer == "s" and "session" in scopes:
                        self._answer_rest.start(answer)
                    if answer == "y":
                        decision = {"decision": "approve", "scope": "once"}
                        return True
                    if answer == "s" and "session" in scopes:
                        decision = {"decision": "approve", "scope": "session"}
                        return True
                    return key.key == Keys.ControlD or answer == "n"

                with self._key_mode():
                    # A key typed while the task ran went to the update draft; it
                    # answers nothing here, so say so, as the full-screen view does.
                    pending = (
                        bool(select.select([fd], [], [], 0)[0])
                        or bool(self.reader.buffer or self.reader.unread)
                        or self._typed_during_task
                        or bool(self._live_draft)
                    )
                    flush_typed_input(fd)
                    self.reader.buffer.clear()
                    self.reader.unread = b""
                    self._typed_during_task = False
                    self.output.approval(request, interactive=True, ignored_keys=pending)
                    self._answer_gate.open()
                    if not await self._read_keys(keypress):
                        decision = dict(INPUT_ENDED)  # no one answered; not a decline
                return decision
            self.output.approval(request, interactive=False)
            while True:
                line = await self.reader.line()
                if line is None:
                    return dict(INPUT_ENDED)
                answer = line.strip().lower()
                if self._confirming():
                    if answer in {"y", "yes"}:
                        return {"decision": "approve", "scope": "once"}
                    return {"decision": "reject", "note": "User declined"}
                if self._review_approval(answer):
                    continue
                if answer in {"y", "yes"}:
                    return {"decision": "approve", "scope": "once"}
                if answer == "s" and "session" in scopes:
                    return {"decision": "approve", "scope": "session"}
                if answer in {"n", "no", ""}:
                    return {"decision": "reject", "note": "User declined"}
        finally:
            self._approval_review = self._approval_request = None
            self._resume_stop_input()

    def _review_size(self, request: dict) -> tuple[int, int]:
        """Columns and rows for the JSON rows of one details page at the terminal's size.

        In the full-screen view the page and the question fit in the conversation,
        above the status row, the composer and the footer, so the question stays in
        view; in plain output they fit in the terminal's rows (24 without a terminal).
        """
        columns = terminal_columns(self.output.output)
        if self.screen:
            rows = self.session.output.get_size().rows
            # The empty row and the activity row, the line above the message box, the
            # message box and the status line, and the line below where it is drawn.
            rows -= (5 if rows >= SPACED_ROWS else 4) + (1 if self._framed() else 0)
        else:
            try:
                rows = os.get_terminal_size(self.output.output.fileno()).lines or 24
            except (OSError, ValueError, AttributeError):
                rows = 24
        chrome = self.output.approval_page_chrome(
            request, interactive=self.interactive, columns=columns
        )
        return columns - 4, rows - chrome

    def _review_approval(self, key: str) -> bool:
        """Detail keys only change presentation, never the pending approval."""
        if key in {"d", "r"} and self._confirming():
            # Strict mode's second question has no details: d and r answer no.
            if self._screen_approval and self._key_may_answer():
                self._screen_decide("n")
            return False
        if key not in {"d", "r"} or self._approval_review is None:
            return False
        if key == "r":
            self._approval_review.restart()
        # Each page follows the terminal's size now, also after a resize.
        self._approval_review.resize(*self._review_size(self._approval_request))
        self.output.approval_page(
            self._approval_request, self._approval_review.advance(), interactive=self.interactive
        )
        if self.screen:
            self.screen.conversation.latest()
            self.session.app.invalidate()
        return True

    def request_stop(self, *, interrupt: bool = False):
        if self.active_cancel is not None and self.active_cancel.is_set():
            # A stop that never finishes must not trap the user: Ctrl-C again quits.
            if interrupt:
                self.quit_now()
        elif self.active_cancel is not None:
            self.active_cancel.set()
            if self.screen:
                self.screen.conversation.latest()
            if self.on_stop is not None:
                self.on_stop()
            if self._screen_approval:
                self._screen_decide("n")

    def quit_now(self):
        """Exit without waiting for the stop; the journal reports unfinished actions
        as outcome unknown.

        The stop's own cleanup never runs, so this kills the running commands, puts
        back files a TDD change check has changed and restores the terminal first.
        Putting back files may wait on the file system, so it gets QUIT_CLEANUP_SECONDS.
        """
        stop_running_commands()
        notes = []
        restoring = threading.Thread(
            target=lambda: notes.extend(restore_unfinished()), name="gearfifth-quit", daemon=True
        )
        restoring.start()
        restoring.join(QUIT_CLEANUP_SECONDS)
        if restoring.is_alive():
            notes = [
                "files changed by the TDD change check are not all put back yet; Gear Fifth "
                "puts them back when it next starts in this workspace"
            ]
        if self.screen is not None:
            # The screen's close never runs: the tab title and progress report it set
            # go back now, before the terminal's reset.
            self.screen.beacon.restore()
        if self._tty_settings is not None:
            with suppress(termios.error, OSError):
                termios.tcsetattr(self.reader.fd, termios.TCSANOW, self._tty_settings)
        with suppress(OSError, ValueError):
            if self.rich_input:
                # Leave bracketed paste, mouse reporting, the cursor shape and the
                # alternate screen, turn line wrap back on, which the screen turns
                # off, and show the cursor.
                sys.stdout.write(
                    "\x1b[?2004l\x1b[?1000l\x1b[?1015l\x1b[?1006l\x1b[?1003l\x1b[0 q"
                    "\x1b[?7h\x1b[?1049l\x1b[?25h"
                )
                sys.stdout.flush()
            sys.stderr.write(
                "Gear Fifth: quit before the stop finished; unfinished actions show as "
                "outcome unknown when you resume this session\n"
                + "".join(f"Gear Fifth: {note}\n" for note in list(notes))
            )
            sys.stderr.flush()
        os._exit(130)

    @asynccontextmanager
    async def running(self, cancel, *, steer=None):
        """Own task-time keys only while the composer and approval input are idle."""
        self.active_cancel = cancel
        self._watching = True
        self._typed_during_task = False
        self._steer = steer
        self._live_draft = ""
        if not self.screen:
            self.output.live_input("" if steer else None)
        else:
            self.session.app.invalidate()
        self._resume_stop_input()
        try:
            yield
        finally:
            self._watching = False
            await self._pause_stop_input(task_ended=True)
            if self._live_draft:
                self.draft = self._live_draft
            if self.screen:
                saved = self._timeline_assignment
                self.draft = saved.draft.text if saved else self.session.default_buffer.text
                self.session.app.invalidate()
            self._steer = None
            self.output.live_input(None)
            self.active_cancel = None

    def _resume_stop_input(self):
        if not self.screen and self._watching and self.interactive and self._stop_task is None:
            self._task_ended = False
            self._stop_task = asyncio.create_task(self._read_stop_keys())

    async def _pause_stop_input(self, *, task_ended: bool = False):
        """Stop reading the keys of the running task: for a question, which reads its
        own keys, or because the task ended (``task_ended``), when the keys typed
        just then are kept for what comes next (_typed_at_end)."""
        if self._stop_task is not None:
            pending, self._stop_task = self._stop_task, None
            self._task_ended = task_ended
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    def _key_mode(self, *, flush: bool = True):
        return key_mode(self.reader.fd, bracketed_paste=self.rich_input, flush=flush)

    def _typed_at_end(self, keypress) -> None:
        """The keys typed as the task ended that the stop reader had not handled: what
        it had read and what still waits in the terminal. The task's last steps can
        run without giving the reader a turn, so a person who types as the answer
        appears, such as /quit and Enter, would otherwise lose those keys, or hand
        them to the next prompt as raw bytes with Ctrl-U and Backspace not applied.
        They are handled as the keys before them were: each line ended with Enter
        is the next input, in order (a command runs, text is the next message), and
        the rest stays the draft. There is no task left to stop, so Esc and Ctrl-C
        stop nothing here."""
        data, self.reader.unread = self.reader.unread, b""
        fd = self.reader.fd
        try:
            while select.select([fd], [], [], 0)[0]:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                data += chunk
        except OSError:
            pass  # a closed terminal has nothing more
        if not data:
            return

        def at_end(key):
            if key.key in {Keys.Escape, Keys.ControlC}:
                return
            if keypress(key):  # Enter after a line
                text, self._live_draft = self._live_draft, ""
                self._typed_ahead.append(
                    command_text(text) if text.strip().startswith("/") else text
                )

        parser = MouseReports(Vt100Parser(at_end))
        parser.feed(codecs.getincrementaldecoder("utf-8")("replace").decode(data, final=True))
        parser.flush()

    async def _read_keys(self, handle_key):
        return await read_keys(self.reader, handle_key, self._answer_gate)

    async def _read_stop_keys(self):
        def keypress(key):
            if self._answer_rest.drop(AnswerRest.text(key)):
                return False  # The rest of the word that answered a question.
            if key.key in {Keys.Escape, Keys.ControlC}:
                self.request_stop(interrupt=key.key == Keys.ControlC)
            elif self._steer is not None and not self.active_cancel.is_set():
                if key.key in {Keys.ControlM, Keys.ControlJ}:
                    return bool(self._live_draft.strip())
                if key.key in {Keys.Backspace, Keys.ControlH}:
                    self._live_draft = self._live_draft[:-1]
                elif key.key == Keys.ControlU:
                    self._live_draft = ""
                elif (
                    key.key == Keys.BracketedPaste or isinstance(key.key, str) and len(key.key) == 1
                ):
                    text = self._live_draft + key.data
                    if len(text.encode()) <= 8192:
                        self._live_draft = text
                self.output.live_input(self._live_draft)
            else:
                self._typed_during_task = True

        # The keys typed at the end are read here (_typed_at_end), not thrown away.
        with self._key_mode(flush=False):
            try:
                await self._stop_keys(keypress)
            except asyncio.CancelledError:
                if self._task_ended:
                    self._typed_at_end(keypress)
                raise
            finally:
                if not self._task_ended:
                    flush_typed_input(self.reader.fd)

    async def _stop_keys(self, keypress) -> None:
        """Read the running task's keys with ``keypress`` until the input ends; each
        line sent with Enter is a correction or a command (command_during_task)."""
        while True:
            if not await self._read_keys(keypress):
                self.request_stop()  # EOF while running.
                return
            text, self._live_draft = self._live_draft, ""
            decision, line = command_during_task(text)
            if decision == "after":
                # A command is not a correction for the model: it runs when the task ends.
                self._typed_ahead.append(command_text(text))
                self.output.write(line, role="warning")
                self.output.live_input("")
                continue
            if decision in {"switch", "refuse", "unknown"}:
                self._live_draft = text  # The draft stays for after the task.
                self.output.write(line, role="warning")
                self.output.live_input(text)
                continue
            self.output.live_input("")
            try:
                await self._steer(text)
            except GearFifthError as error:
                self._live_draft = text
                self.output.write(error.message, role="warning")
                self.output.live_input(text)

    def install_signals(self):
        loop = asyncio.get_running_loop()
        try:
            self._tty_settings = termios.tcgetattr(self.reader.fd)
        except (termios.error, OSError):
            self._tty_settings = None

        def received(number):
            if number != signal.SIGINT:
                self.exit_signal = number
            if self.active_cancel is not None:
                self.request_stop(interrupt=number == signal.SIGINT)
            elif self._screen_question is not None:
                self._answer_question(None, cancel=True)
            elif self._picker is not None and not self.exit_signal:
                self._picker.cancel()  # As Ctrl-C does; the draft stays.
            elif self.screen and self.input_task and not self.input_task.done():
                if self.exit_signal:
                    self.input_task.set_result(None)
                else:
                    self._clear_draft()
            elif self.input_task and not self.rich_input:
                self.input_interrupted = number == signal.SIGINT
                self.reader.buffer.clear()
                self.reader.unread = b""
                self.input_task.cancel()
            elif self.session and self.session.app.is_running:
                if self.exit_signal:
                    self.session.app.exit(exception=EOFError())
                else:
                    self.session.default_buffer.reset()

        for number in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            if signal.getsignal(number) == signal.SIG_IGN:
                # Started with it ignored, as nohup does for SIGHUP: a task given in
                # the background goes on when the terminal closes. (cli.keyboard_stops
                # takes Ctrl-C back for a session at the keyboard.)
                continue
            self._old_handlers[number] = signal.getsignal(number)
            loop.add_signal_handler(number, received, number)

    async def close(self):
        loop = asyncio.get_running_loop()
        try:
            await self.leave_screen()
        finally:
            for number, handler in self._old_handlers.items():
                loop.remove_signal_handler(number)
                signal.signal(number, handler)
            self._old_handlers.clear()
