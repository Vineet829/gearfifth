"""The approval question of the full-screen terminal: a box with numbered answers.

``ApprovalBox`` holds one question: the kind of action (the box's title), the
action itself (a command, a change as a diff with line numbers, the first lines
of a new file, or the action's own summary), the line of the destructive-action
checks, one plain question and its numbered answers. It does no I/O and knows no
terminal. ``ApprovalControl`` draws it for prompt_toolkit at the screen's size and
gives it its keys; ``Terminal.approve`` opens it in place of the composer.

The keys: Up and Down move between the answers and stop at the ends, Enter
chooses, a number chooses at once, y, s and n choose the answers they always
chose, d shows the exact action (and d again the action), PgUp and PgDn scroll a
long action inside the box. Esc stops the task and Ctrl-C interrupts it, at once.
``AnswerGuard`` decides which presses may answer; see its description. The rest of
an answer typed as its word at the question before, such as the s and Enter of yes,
answers nothing here (``ApprovalBox.drops``).

The plain output keeps its one-line question (presentation.Presenter.approval).
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Callable
from itertools import islice
from pathlib import Path
from typing import NamedTuple

from prompt_toolkit.key_binding import KeyBindings
from prompt_toolkit.keys import Keys
from prompt_toolkit.layout.controls import UIContent, UIControl
from prompt_toolkit.mouse_events import MouseEventType
from prompt_toolkit.utils import get_cwidth

from .approval_review import _json_rows, display_path
from .classifier import U_TOOL
from .presentation import SESSION_SCOPE, confirm_answer, sanitize, session_answer
from .terminal_style import fit_text, wrap_fragments

# Below these sizes the box has no frame and no blank rows.
FRAME_COLUMNS = 60
FRAME_ROWS = 14
# Rows of the screen the box leaves for the activity line and the conversation.
LEFT_ROWS = 4
# Lines of a new file shown in the box.
NEW_FILE_LINES = 12
# The answers, by the key that has always chosen them.
YES, SESSION, NO = "y", "s", "n"
# Ctrl-D: a plain no, without asking what to do instead.
DECLINE = "decline"
IGNORED = "A key pressed as the question appeared was ignored; press it again to answer."
# A line of an action's own text that reads like one of the answers.
_LOOKS_LIKE_ANSWER = re.compile(r"^\s*(?:❯|›|>)?\s*[1-9][.)]\s+(?:yes|no)\b", re.IGNORECASE)


class Read(NamedTuple):
    """The keys of one read, while they are handled: when they were read, and whether
    they continue the presses being ignored (AnswerGuard.read)."""

    at: float
    continues: bool


class AnswerGuard:
    """The stray-key rule: which key presses may answer an open question.

    A press answers only when the question has been on screen for SETTLE seconds
    and no ignored press came in the last QUIET seconds. Every other press is
    ignored and starts the quiet time again, so a key held down (its repeats), a
    burst of typing and keys typed as the question appeared never answer. A paste
    never answers. Esc and Ctrl-C are not guarded: they stop at once.

    Keys that come in while Gear Fifth is busy are read together, and their own
    times are lost: while the keys of one read are handled (``read`` to ``done``),
    each counts as pressed when they were read, and when several continue the
    presses being ignored, as a held key's repeats do, none of them answers. Every
    one-key question of the terminal keeps this rule: the approval box here
    (``keys_read``), and the others through terminal.AnswerGate and read_keys.
    """

    SETTLE = 0.3
    QUIET = 0.15

    def __init__(self, clock: Callable[[], float] = time.monotonic):
        self.clock = clock
        self.shown_at: float | None = None
        self.ignored_at: float | None = None
        self.reading: Read | None = None

    def shown(self) -> None:
        """The question is on screen now; the first call counts."""
        if self.shown_at is None:
            self.shown_at = self.clock()

    def read(self, keys: int) -> None:
        """``keys`` keys a person typed came in one read, now; they are handled until
        ``done``. Several of them continue the presses being ignored when, since the
        last of those, they came less than QUIET apart on average."""
        now = self.clock()
        continues = (
            keys > 1 and self.ignored_at is not None and now - self.ignored_at < self.QUIET * keys
        )
        self.reading = Read(now, continues)

    def done(self) -> None:
        """The keys of the read are handled."""
        self.reading = None

    def accept(self) -> bool:
        """Whether a press of an answering key, now or in the read being handled, may
        answer."""
        reading = self.reading
        now = self.clock() if reading is None else reading.at
        early = self.shown_at is None or now - self.shown_at < self.SETTLE
        quiet = self.ignored_at is not None and now - self.ignored_at < self.QUIET
        if early or quiet or (reading is not None and reading.continues):
            self.ignored_at = now if self.ignored_at is None else max(now, self.ignored_at)
            return False
        return True

    def ignore(self) -> None:
        """A press that answers nothing (another key, a paste): it starts the quiet time."""
        self.ignored_at = self.clock()


def _clean(text) -> str:
    """Text from the action, safe to show: controls as escapes, tabs as spaces."""
    return sanitize(str(text), exact=True).replace("\t", "    ")


def _lines(text: str) -> list[str]:
    lines = text.split("\n")
    return lines[:-1] if len(lines) > 1 and lines[-1] == "" else lines


# What a shortened preview of a change ends with, in the box.
SHORTENED = "… the rest of the change: d shows the whole action"


def _change(lines: list[str]) -> list[tuple] | None:
    """A write's or an edit's change as one body entry, drawn as an edit step and
    /details changes draw it (terminal_diff), every row: the box scrolls; None when
    the summary holds no single file's diff."""
    from .terminal_diff import read_change

    files = read_change("\n".join(lines), limit=1_000_000)
    if len(files) != 1 or not files[0].rows:
        return None
    return [("change", files[0], 0)]


def _new_file(content: str) -> list[tuple[str, str, int]]:
    if not content:
        return [("muted", "(an empty file)", 0)]
    lines = _lines(_clean(content))
    shown = lines[:NEW_FILE_LINES]
    digits = len(str(len(shown)))
    rows = [("code", f"{n:>{digits}}   {line}", digits + 3) for n, line in enumerate(shown, 1)]
    if len(lines) > NEW_FILE_LINES:
        more = len(lines) - NEW_FILE_LINES
        rows.append(("muted", f"… {more} more line{'s' if more != 1 else ''}", 0))
    return rows


def describe(request: dict, workspace: Path | None) -> dict:
    """What the box says for this request: title, body rows, question and answer words."""
    action = request.get("action") or {}
    call = action.get("call") or {}
    name = str(call.get("name") or "")
    args = call.get("arguments") or {}
    summary = _lines(_clean(action.get("summary", "")))
    rest = [line for line in summary if not line.startswith(SESSION_SCOPE)]
    session = session_answer("\n".join(summary))
    plain = [("code", line, 2) for line in rest]
    info = {"title": "Approve an action", "body": plain, "question": "Allow this?"}
    # The Yes of strict checks' second question, as the app and the editors say it.
    info.update(session=session, run=confirm_answer(request))
    if name in {"shell", "background"}:
        command = _lines(_clean(args.get("command", "")))
        body = [("code", line, 2) for line in command]
        cwd = action.get("cwd")
        if cwd and display_path(cwd, workspace) != ".":
            body.append(("muted", "in " + _clean(display_path(cwd, workspace)), 2))
        background = name == "background"
        if background:
            body.append(("muted", "It keeps running after this task; /jobs stops it.", 0))
        info.update(
            title="Run a command in the background" if background else "Run a command",
            body=body,
            question="Run this command in the background?" if background else "Run this command?",
        )
    elif name in {"write", "edit"} and action.get("targets"):
        target = action["targets"][0]
        shown = _clean(display_path(target.get("path", ""), workspace))
        change = _change(rest)
        if target.get("access") == "create":
            info.update(
                title="Create a file",
                body=change or _new_file(str(args.get("content", ""))),
                question=f"Create {shown}?",
            )
        else:
            info.update(
                title="Change a file",
                body=change or [("code", line, 2) for line in rest[1:]],
                question=f"Make this change to {shown}?",
            )
    elif name == "web_fetch":
        body = [("code", line.removeprefix("Fetch "), 2) for line in rest[:1]]
        body += [("muted", line, 0) for line in rest[1:]]
        info.update(title="Fetch from the web", body=body, question="Fetch this page?")
    elif name == "mcp":
        server = _clean(args.get("server", "?"))
        operation, tool = args.get("operation"), _clean(args.get("tool") or "")
        if operation == "call":
            title, question = f"Use a tool of {server}", f"Use {tool}?"
        elif operation == "list":
            title, question = f"List the tools of {server}", "List its tools?"
        else:
            title, question = f"Read from {server}", "Read this?"
        info.update(title=title, question=question)
    elif name == "browser":
        info.update(title="Use the browser", question="Do this in the browser?")
    elif name.startswith("hook:"):
        info.update(title="Run a hook", question="Run this hook?")
    elif name == "job_stop":
        info.update(title="Stop a background command", question="Stop it?")
    elif name == "tdd_change_check":
        info.update(title="Run the TDD change check", question="Run this check?")
    elif name == "team":
        info.update(title="Start subagents", question="Start them?")
    elif name == "undo":
        body = [row for row in plain if row[1] != "Restore anyway?"]
        info.update(title="Undo over later changes", body=body, question="Restore anyway?")
    elif name:
        info.update(title=f"Use {_clean(name)}")
    if request.get("timeline_context"):
        info["title"] = f"{_clean(request['timeline_context'])} · {info['title']}"
    return info


def label_line(request: dict) -> tuple[str, str] | None:
    """The line of the destructive-action checks, as (role, text), or None."""
    verdict = request.get("classification") or {}
    label, effect = verdict.get("label"), _clean(verdict.get("effect") or "")
    part = " ".join(_clean(verdict.get("part") or "").split())
    arguments = ((request.get("action") or {}).get("call") or {}).get("arguments") or {}
    command = " ".join(_clean(arguments.get("command", "")).split())
    named = f": {part}" if part and part != command else ""
    if label == "destructive":
        return "danger", f"✖ Cannot be undone: {effect}{named}"
    if label == "unknown" and effect != U_TOOL:
        return "neutral", f"? Could not be checked: {effect}{named}"
    if label == "change" and " that /undo can put back" in effect:
        return "calm", "↺ Can be put back with /undo: " + effect.split(" that /undo")[0]
    return None


def other_notes(request: dict) -> list[str]:
    """The question's notes, less the line label_line shows."""
    notes = [_clean(note).replace("\n", " ") for note in request.get("notes", [])[:4]]
    marks = ("Cannot be undone: ", "Could not be checked: ", "Deletes files that /undo")
    marks += ("Replaces a file that /undo",)
    return [note for note in notes if not note.startswith(marks)]


def careful(request: dict) -> bool:
    """Whether the highlight starts on No: cannot be undone, or could not be checked."""
    line = label_line(request)
    return line is not None and line[0] in {"danger", "neutral"}


class ApprovalBox:
    """One open question; see the module description.

    ``instead``: after No, the terminal asks what to do instead (a running task can
    take a correction); otherwise No only declines. The answers are Yes, Yes for this
    session (presentation.session_answer) and No, as in the app.
    ``on_choose(key)`` receives "y", "s", "n" or "decline"; ``on_stop(interrupt)``
    is called for Esc (False) and Ctrl-C (True).
    """

    def __init__(
        self,
        request: dict,
        workspace: Path | None = None,
        *,
        instead: bool = True,
        on_choose: Callable[[str], None] | None = None,
        on_stop: Callable[[bool], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ):
        self.request = request
        self.action = request.get("action") or {}
        info = describe(request, workspace)
        self.title = info["title"]
        self.confirm = bool(request.get("confirm"))
        self.instead = instead and not self.confirm
        if self.confirm:
            # The second box says why it asks again.
            self.title = f"{self.title} · strict checks"
            self.body = []
            self.question = " ".join(_clean(request.get("reason", "Are you sure?")).split())
            self.answers = [(NO, "No"), (YES, info["run"])]
            self.label, self.notes = None, []
        else:
            self.body = info["body"]
            self.question = info["question"]
            self.answers = [(YES, "Yes")]
            if "session" in request.get("scopes", ["once"]):
                self.answers.append((SESSION, info["session"]))
            # After No, the full-screen terminal asks what to do instead.
            self.answers.append((NO, "No"))
            self.label, self.notes = label_line(request), other_notes(request)
            original = str(self.action.get("summary", ""))
            if sanitize(original, exact=True) != original:
                self.notes.insert(0, "Control characters are shown as escapes.")
            texts = [
                row.text
                for _, item, _ in self.body
                if not isinstance(item, str)
                for row in item.rows
            ] + [item for _, item, _ in self.body if isinstance(item, str)]
            if any(_LOOKS_LIKE_ANSWER.match(text) for text in texts):
                self.notes.insert(
                    0, "This action's text has lines like answers; only the ones below answer."
                )
        self.cursor = len(self.answers) - 1 if careful(request) and not self.confirm else 0
        self.guard = AnswerGuard(clock)
        self.notice = False
        self.details = False
        self.scroll = 0
        self.chosen: str | None = None
        # The key that chose: "enter", a digit, y, s, n or "decline".
        self.pressed: str | None = None
        self.on_choose = on_choose
        self.on_stop = on_stop
        self.on_change: Callable[[], None] | None = None
        # ``drops(key)``: whether a key ("\r" for Enter) is the rest of an answer typed
        # as its word at the question before, such as the s of yes; it answers nothing.
        self.drops: Callable[[str], bool] | None = None
        # From the last drawing: the body's rows in view and in all, for paging, and
        # whether more rows of the exact action follow.
        self.view = (1, 0)
        self.more = False

    # Keys ---------------------------------------------------------------------------

    def _changed(self) -> None:
        if self.on_change is not None:
            self.on_change()

    def move(self, delta: int) -> None:
        self.cursor = min(len(self.answers) - 1, max(0, self.cursor + delta))
        self._changed()

    def press(self, key: str) -> None:
        """An answering key: "enter", a digit, or y, s or n."""
        if self.chosen is not None:
            return
        keys = [answer for answer, _label in self.answers]
        if key == "enter":
            index = self.cursor
        elif key.isdigit():
            index = int(key) - 1
        elif key == DECLINE:
            index = keys.index(NO)
        else:
            index = keys.index(key) if key in keys else -1
        if not 0 <= index < len(keys):
            self.guard.ignore()
            return
        if not self.guard.accept():
            self.notice = True
            self._changed()
            return
        self.cursor = index
        self.pressed = key
        self.chosen = DECLINE if key == DECLINE else keys[index]
        if self.on_choose is not None:
            self.on_choose(self.chosen)

    def page(self, delta: int) -> None:
        shown, total = self.view
        step = max(1, shown - 1)
        # The exact action is laid out as far as it is shown, so more may follow.
        last = self.scroll + step if self.more else max(0, total - shown)
        self.scroll = min(last, max(0, self.scroll + delta * step))
        self._changed()

    def toggle_details(self) -> None:
        if self.confirm:
            self.guard.ignore()
            return
        self.details = not self.details
        self.scroll = 0
        self._changed()

    def dropped(self, key: str) -> bool:
        return self.drops is not None and self.drops(key)

    def stop(self, interrupt: bool) -> None:
        if self.on_stop is not None:
            self.on_stop(interrupt)

    def record(self) -> str:
        """One line for the conversation once the question is answered."""
        if self.confirm:
            return "◆ Are you sure? (strict checks)"
        line = f"◆ {self.title}"
        if self.label is not None and self.label[0] == "danger":
            line += " · cannot be undone"
        return line

    # Drawing ------------------------------------------------------------------------

    def limit(self, rows: int) -> int:
        """The most rows the box may take on a screen of ``rows`` rows."""
        return max(1, rows - 1 if rows < FRAME_ROWS else rows - LEFT_ROWS)

    def _body_rows(self, width: int, height: int) -> tuple[list, bool]:
        """The body's rows at ``width``; with details, enough for ``height`` and whether
        more follow."""
        if self.details:
            wanted = self.scroll + max(1, height) + 1
            rows = list(islice(_json_rows(self.action, max(20, width)), wanted))
            more = len(rows) == wanted
            return [[("class:approval-code", row)] for row, _offset in rows[: wanted - 1]], more
        rows = []
        styles = {
            "code": "class:approval-code",
            "muted": "class:approval-muted",
            "added": "class:approval-added",
            "removed": "class:approval-removed",
        }
        for role, text, hang in self.body:
            if role == "change":
                # The change's header row and rows, as an edit step draws them.
                from prompt_toolkit.formatted_text import ANSI, to_formatted_text

                from .terminal_diff import draw

                color = "NO_COLOR" not in os.environ
                more = SHORTENED if text.shortened else ""
                for line in draw(text, width, color, header=True, more=more):
                    rows.append(
                        to_formatted_text(ANSI(line)) if color else [(styles["code"], line)]
                    )
                continue
            indent = len(text) - len(text.lstrip(" "))
            rows.extend(wrap_fragments([(styles[role], text)], width, hang=max(1, hang - indent)))
        return rows, False

    def _wrap(self, style: str, text: str, width: int, hang: int = 2) -> list:
        return wrap_fragments([(style, text)], width, hang=hang)

    def _key_line(self, width: int, overflow: bool) -> str:
        parts = ["↑↓ move", "Enter choose"]
        if overflow:
            parts.append("PgDn scroll")
        if not self.confirm:
            parts.append("d action" if self.details else "d details")
        # The letters that answer at once, as in the app; the first part to go when
        # the line is too narrow.
        letters = [key for key in (YES, SESSION, NO) if key in dict(self.answers)]
        parts.append(" ".join(letters) + " answer")
        parts.append("Esc stops the task")
        while len(parts) > 2 and get_cwidth(" · ".join(parts)) > width:
            parts.pop(-2)
        return fit_text(" · ".join(parts), width)

    def render(self, columns: int, rows: int) -> list[list[tuple[str, str]]]:
        """The box's rows for a screen of ``columns`` and ``rows``."""
        self.guard.shown()
        limit = self.limit(rows)
        framed = columns >= FRAME_COLUMNS and rows >= FRAME_ROWS
        if framed:
            drawn = self._draw(columns, limit, framed=True)
            if drawn is not None:
                return drawn
        return self._draw(columns, limit, framed=False)

    def height(self, columns: int, rows: int) -> int:
        return len(self.render(columns, rows))

    def _bullet(self) -> list[tuple[str, str]]:
        """The title after its bullet: red for what cannot be undone and for strict
        mode's second question."""
        danger = self.confirm or self.label is not None and self.label[0] == "danger"
        return [("class:approval-danger" if danger else "class:approval-title", "● ")]

    def _draw(self, columns: int, limit: int, *, framed: bool):
        """The rows framed, or None when the frame leaves too little room for the action;
        without the frame, the question and the answers are always drawn, last.

        Framed, the box sits between a quiet line above and one below, as the message
        box does, with no sides: the bulleted title at the margin, the action two
        columns in, the line of the checks, the question and its answers, and the key
        line under the lower line."""
        width = max(8, columns - 4)
        label = []
        if self.label is not None:
            label = self._wrap(f"class:approval-{self.label[0]}", self.label[1], width)
        notes = []
        for note in self.notes:
            notes += self._wrap("class:approval-muted", note, width)
        if self.notice:
            notes += self._wrap("class:approval-notice", IGNORED, width)
        question = self._wrap("class:approval-question", self.question, width)
        answers = []
        for index, (_key, text) in enumerate(self.answers):
            mark = "❯ " if index == self.cursor else "  "
            style = "class:approval-current" if index == self.cursor else "class:approval-answer"
            answers += self._wrap(style, f"{mark}{index + 1}. {text}", width, hang=5)
        has_body = bool(self.body) or self.details
        if framed:
            info = label + notes
            # Top, the title and its blank row, the blank row under the body and under
            # the notes, the bottom and the key line under it.
            fixed = 5 + len(question) + len(answers) + (len(info) + 1 if info else 0)
            room = limit - fixed - (1 if has_body else 0)
            body, more = self._body_rows(width - 2, max(1, room)) if has_body else ([], False)
            if has_body and room < min(3, len(body)) or not has_body and room < 0:
                return None
            shown = min(len(body), room) if has_body else 0
        else:
            room = limit - len(question) - len(answers) - 1  # and the key line
            label = label[: max(0, room)]
            room -= len(label)
            body, more = self._body_rows(width, max(1, room)) if has_body else ([], False)
            title = 1 if room >= 2 or not has_body and room >= 1 else 0
            room -= title
            keep = min(3, len(body)) if has_body else 0
            notes = notes[: max(0, min(len(notes), room - keep))]
            room -= len(notes)
            info = label + notes
            shown = min(len(body), max(0, room)) if has_body else 0
        total = len(body) + (1 if more else 0)
        overflow = has_body and (total > shown or self.scroll > 0)
        if overflow and not framed and shown >= 3:
            shown -= 1  # a row that says how much more there is
        self.scroll = min(self.scroll, max(0, len(body) - shown))
        view = body[self.scroll : self.scroll + shown]
        self.view = (max(1, shown), total)
        self.more = more
        below = total - self.scroll - shown
        plural = "s" if below != 1 else ""
        below_text = f"↓ {below}{'+' if more else ''} more line{plural} · PgDn" if below > 0 else ""
        above = self.scroll
        above_text = f"↑ {above} more line{'s' if above != 1 else ''} · PgUp" if above else ""
        if not framed:
            keys = self._key_line(width, overflow)
            heading = [("", "  "), *self._bullet()]
            heading.append(("class:approval-title", fit_text(self.title, max(1, width - 2))))
            lines = [heading] * title
            lines = list(lines) + [[("", "  "), *row] for row in view]
            if overflow and shown >= 2 and (below_text or above_text):
                lines.append([("", "  "), ("class:approval-muted", below_text or above_text)])
            lines += [[("", "  "), *row] for row in info + question + answers]
            lines.append([("", "  "), ("class:approval-keys", keys)])
            return lines[-limit:]

        def boxed(row=(), indent=""):
            used = get_cwidth(indent) + sum(get_cwidth(text) for _style, text in row)
            return [("", "  "), ("", indent), *row, ("", " " * max(0, width - used))]

        def pad(text="", indent=""):
            room = max(1, width - get_cwidth(indent))
            return boxed([("class:approval-muted", fit_text(text, room))] if text else [], indent)

        title = [*self._bullet(), ("class:approval-title", fit_text(self.title, width - 2))]
        line = [("", "  "), ("class:approval-frame", "─" * width)]
        top, bottom = line, list(line)
        keys = [("", "  "), ("class:approval-keys", self._key_line(width, overflow))]
        lines = [top, boxed(title), pad(above_text if has_body else "", "  ")]
        if has_body:
            lines += [boxed(row, "  ") for row in view]
            lines.append(pad(below_text, "  "))
        if info:
            lines += [boxed(row) for row in info]
            lines.append(pad())
        lines += [boxed(row) for row in question + answers]
        lines += [bottom, keys]
        return lines


class ApprovalControl(UIControl):
    """Draws an ``ApprovalBox`` and owns every key while it has the focus.

    A click never chooses an answer; the wheel scrolls a long action.
    """

    def __init__(self, box: ApprovalBox, size: Callable[[], tuple[int, int]]):
        self.box = box
        self.size = size  # (columns, rows) of the screen
        self.keys = approval_keys(box)

    def is_focusable(self) -> bool:
        return True

    def get_key_bindings(self):
        return self.keys

    def preferred_height(self, width, max_available_height, wrap_lines, get_line_prefix):
        return self.box.height(*self.size())

    def create_content(self, width: int, height: int) -> UIContent:
        columns, rows = self.size()
        lines = self.box.render(width, rows)
        lines = lines[-height:] if len(lines) > height else lines  # the answers stay
        return UIContent(get_line=lambda index: lines[index], line_count=len(lines))

    def mouse_handler(self, mouse_event):
        if mouse_event.event_type == MouseEventType.SCROLL_UP:
            self.box.page(-1)
        elif mouse_event.event_type == MouseEventType.SCROLL_DOWN:
            self.box.page(1)
        return None  # Every other mouse event, a click included, does nothing.


# What the terminal reports by itself, not keys a person pressed.
_REPORTS = {Keys.CPRResponse, Keys.Vt100MouseEvent, Keys.WindowsMouseEvent, Keys.Ignore}


def typed_keys(presses) -> int:
    """How many of ``presses`` (prompt_toolkit key presses) a person typed."""
    return sum(press.key not in _REPORTS for press in presses)


def keys_read(guard: AnswerGuard, event) -> None:
    """Tell ``guard`` the read that a key prompt_toolkit handles came in (AnswerGuard.read):
    at its first key, with the keys still waiting behind it. prompt_toolkit handles all
    the keys of a read before the loop goes on, so the read is done then."""
    if guard.reading is None:
        behind = typed_keys(event.key_processor.input_queue)
        if behind:
            guard.read(1 + behind)
            asyncio.get_running_loop().call_soon(guard.done)


def approval_keys(box: ApprovalBox) -> KeyBindings:
    """The box's keys; every other key is taken and answers nothing."""
    keys = KeyBindings()

    def press(event, key: str) -> None:
        keys_read(box.guard, event)
        box.press(key)

    keys.add("up")(lambda _event: box.move(-1))
    keys.add("down")(lambda _event: box.move(1))
    keys.add("pageup")(lambda _event: box.page(-1))
    keys.add("pagedown")(lambda _event: box.page(1))
    keys.add("c-m")(lambda event: box.dropped("\r") or press(event, "enter"))
    keys.add("escape")(lambda _event: box.stop(False))
    keys.add("c-c")(lambda _event: box.stop(True))
    keys.add("c-d")(lambda event: press(event, DECLINE))
    keys.add(Keys.BracketedPaste)(lambda _event: box.guard.ignore())
    keys.add("c-q")(lambda _event: None)

    @keys.add(Keys.Any)
    def typed(event):
        key = event.key_sequence[0].key
        keys_read(box.guard, event)
        if len(event.key_sequence) != 1 or isinstance(key, Keys) or len(key) != 1:
            box.guard.ignore()
            return
        if box.dropped(key):
            return
        letter = key.lower()
        if letter == "d":
            box.toggle_details()
        elif letter in {YES, SESSION, NO} or letter.isdigit():
            box.press(letter)
        else:
            box.guard.ignore()

    return keys
