"""What the window shows, as plain values. No Qt here.

The controller changes this state; the window listens and draws it. Each change
calls the listeners with a name and, for one conversation item, that item:
``added``, ``changed``, ``removed`` and ``reset`` for the conversation (a tool step
or a question is ``changed`` on its own; both sit in a ``StepGroup``, the turn's
activity timeline), and ``status``, ``controls``, ``sessions``, ``draft``,
``models``, ``work``, ``activity``, ``notice`` and ``quit`` for the rest.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from itertools import count

from ..session_usage import Usage
from .sessions import SessionRow
from .text import step_sentence
from .timelines import empty_timelines

# The window keeps this many conversation items; the saved session keeps all.
MAX_ITEMS = 400
_numbers = count(1)
STEP_KINDS = {
    "read": "read",
    "list": "read",
    "glob": "search",
    "grep": "search",
    "map": "search",
    "write": "edit",
    "edit": "edit",
    "shell": "command",
    "background": "command",
    "jobs": "command",
    "job_stop": "command",
    "output": "command",
    "web_fetch": "web",
    "web_search": "web",
    "browser": "web",
}


@dataclass(eq=False)
class Item:
    kind: str = ""
    id: int = field(default_factory=lambda: next(_numbers))


@dataclass(eq=False)
class UserMessage(Item):
    text: str = ""
    update: bool = False  # a correction sent while a task runs
    time_ms: int | None = None
    kind: str = "user"


@dataclass(eq=False)
class AssistantMessage(Item):
    text: str = ""
    streaming: bool = False
    time_ms: int | None = None
    # In docs mode: the passages the answer cites (n, file, location), numbers that
    # name no passage sent, and one line on what was sent.
    sources: dict | None = None
    kind: str = "assistant"


@dataclass(eq=False)
class ToolStep(Item):
    call_id: str = ""
    tool: str = ""
    line: str = ""  # one line: what it did
    summary: str = ""  # the exact action
    state: str = "running"  # running, done, failed, not run, unknown
    note: str = ""  # why it failed or did not run
    output: str = ""
    # A failed command in the sandbox: what it refused and what to do, a line each,
    # in the terminal's words (presentation.sandbox_lines); kept apart from the output.
    sandbox: list[str] = field(default_factory=list)
    seq: int | None = None  # the saved event, for loading its recorded details
    loading: bool = False
    next_offset: int | None = None
    started_ms: int | None = None
    ended_ms: int | None = None
    group: int | None = None  # the StepGroup it belongs to
    arguments: dict = field(default_factory=dict)  # the call's arguments, when known
    kind: str = "tool"
    capture_truncated: bool = False

    @property
    def icon(self) -> str:
        return STEP_KINDS.get(self.tool, "tool")

    @property
    def sentence(self) -> tuple[str, str, bool, str]:
        """What the step did as a plain sentence: a verb, its object, whether the
        object is code (a command or a pattern) rather than words or a path, and the
        words after it."""
        return step_sentence(self.tool, self.line, self.arguments, self.state)

    @property
    def seconds(self) -> float | None:
        if self.started_ms is None or self.ended_ms is None:
            return None
        return max(0, self.ended_ms - self.started_ms) / 1000


# The counts an edit's line ends with, "(+1 −1)": the file is named without them.
_EDIT_COUNTS = re.compile(r"\s*\(\+\d+ −\d+\)$")


@dataclass(eq=False)
class StepGroup(Item):
    """One stretch of a turn's activity: its tool steps and the questions asked on
    the way, in order, drawn as one timeline. It is open while the turn runs and
    folds into one summary when the turn is over; the person can open it again."""

    entries: list[Item] = field(default_factory=list)  # ToolStep and ApprovalCard
    folded: bool = False
    done: bool = False  # the turn it belongs to is over
    outputs_open: bool = False  # each step shows its output (Ctrl+O, as in the terminal)
    kind: str = "steps"

    @property
    def steps(self) -> list[ToolStep]:
        return [entry for entry in self.entries if isinstance(entry, ToolStep)]

    @property
    def questions(self) -> list[ApprovalCard]:
        return [entry for entry in self.entries if isinstance(entry, ApprovalCard)]

    @property
    def running(self) -> ToolStep | None:
        return next((step for step in reversed(self.steps) if step.state == "running"), None)

    @property
    def waiting(self) -> ApprovalCard | None:
        return next((card for card in self.questions if card.state == "open"), None)

    def state(self) -> str:
        """running, waiting, failed or done: the mark the timeline's summary shows."""
        if self.waiting is not None:
            return "waiting"
        if self.running is not None:
            return "running"
        if any(step.state in {"failed", "unknown"} for step in self.steps):
            return "failed"
        return "done"

    def seconds(self) -> float | None:
        starts = [step.started_ms for step in self.steps if step.started_ms is not None]
        ends = [step.ended_ms for step in self.steps if step.ended_ms is not None]
        if not starts or not ends:
            return None
        return max(0, max(ends) - min(starts)) / 1000

    def files_changed(self) -> bool:
        return any(step.icon == "edit" and step.state == "done" for step in self.steps)

    def summary(self) -> str:
        """The folded timeline in one line, such as "Read 2 files, edited 1 and ran
        1 command"; while a step runs, that step's own line. "Edited" counts the files
        Gear Fifth's edits changed, as the task's outcome does: one file edited twice is
        one, and an edit that failed changed nothing."""
        running = self.running
        if running is not None:
            verb, subject, _code, after = running.sentence
            return f"{verb} {subject}".strip() + after
        counts: dict[str, int] = {}
        edited: set[str] = set()
        for step in self.steps:
            if step.icon == "edit":
                if step.state == "done":
                    edited.add(_EDIT_COUNTS.sub("", step.sentence[1]))
                continue
            counts[step.icon] = counts.get(step.icon, 0) + 1
        counts["edit"] = len(edited)
        parts = []
        for icon, verb, noun in (
            ("read", "read", "file"),
            ("search", "searched", "time"),
            ("edit", "edited", "file"),
            ("command", "ran", "command"),
            ("web", "visited", "page"),
            ("tool", "used", "tool"),
        ):
            number = counts.get(icon, 0)
            if number:
                parts.append(f"{verb} {number} {noun}{'s' if number != 1 else ''}")
        if not parts:
            text = "No steps"
        elif len(parts) == 1:
            text = parts[0]
        else:
            text = ", ".join(parts[:-1]) + " and " + parts[-1]
        return text[:1].upper() + text[1:]

    def details(self) -> str:
        """What the summary leaves out: steps, questions, failures and the time taken."""
        count = len(self.steps)
        parts = [f"{count} step{'s' if count != 1 else ''}"]
        answered = len(self.questions)
        if answered:
            parts.append(f"{answered} question{'s' if answered != 1 else ''}")
        failed = sum(step.state == "failed" for step in self.steps)
        skipped = sum(step.state == "not run" for step in self.steps)
        unknown = sum(step.state == "unknown" for step in self.steps)
        if failed:
            parts.append(f"{failed} failed")
        if skipped:
            parts.append(f"{skipped} not run")
        if unknown:
            parts.append(f"{unknown} unknown")
        seconds = self.seconds()
        if seconds is not None:
            parts.append(duration_text(seconds))
        return " · ".join(parts)


@dataclass(eq=False)
class ApprovalCard(Item):
    request_id: str = ""
    call_id: str = ""
    tool: str = ""
    title: str = ""  # what is asked, in one line
    line: str = ""  # the action in one line
    summary: str = ""  # the exact action text
    change: bool = False  # the summary holds a diff
    overview: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    reason: str = ""
    details: str = ""  # the full prepared action, as escaped JSON
    scopes: list[str] = field(default_factory=list)
    grant: bool = False  # the session answer covers more than this action
    session_covers: str = ""  # what "for this session" allows, in one line
    facts: list[tuple[str, str]] = field(default_factory=list)  # what and where, readable
    label: str = ""  # one line from the runtime's checks, such as "Cannot be undone"
    label_tone: str = ""  # ordinary, undo (can be put back) or warning
    strict: bool = False  # the first of strict mode's two questions
    confirm: bool = False  # strict mode's second question
    confirm_yes: str = "Yes, go ahead"  # its Yes, in the terminal's words
    state: str = "open"  # open, sent, answered
    answer: str = ""
    taken: str = ""  # the answer's line once the runtime takes it
    group: int | None = None  # the StepGroup it belongs to
    kind: str = "approval"


@dataclass(eq=False)
class Notice(Item):
    text: str = ""
    tone: str = "muted"  # muted, info, warning, error, outcome, trim
    state: str = ""  # for an outcome: done, stopped or failed
    parts: list[str] = field(default_factory=list)  # for an outcome: its facts
    files: list[str] = field(default_factory=list)  # for an outcome: the files it changed
    kind: str = "notice"


@dataclass(eq=False)
class CommandResult(Item):
    command: str = ""
    text: str = ""
    kind: str = "command"


@dataclass(eq=False)
class Problem(Item):
    title: str = ""
    text: str = ""
    details: str = ""  # what the runtime printed, when it stopped
    actions: list[str] = field(default_factory=list)  # restart, choose_folder
    kind: str = "problem"


@dataclass(eq=False)
class DocsOffer(Item):
    """Docs mode's first minute: what an index of the folder would hold and the one
    question that makes it, as the runtime's ``docs`` preview gives it."""

    folder: str = ""
    intro: list[str] = field(default_factory=list)
    facts: list[str] = field(default_factory=list)  # found, left out, how it searches
    question: str = ""
    choices: list[dict] = field(default_factory=list)  # answer, label
    note: str = ""  # experimental
    state: str = "asking"  # asking, building, done, declined, stopped, failed, empty
    progress: str = ""
    result: str = ""
    kind: str = "docs"


@dataclass(eq=False)
class Welcome(Item):
    folder: str = ""
    # What the session opened with, as quiet lines under the start screen's question:
    # {"text", "tone"}, the tone "quiet" for a line that only informs, else "warning".
    notes: list[dict] = field(default_factory=list)
    kind: str = "welcome"


@dataclass
class Status:
    folder: str = ""
    folder_path: str = ""
    model: str = ""
    provider: str = ""
    mode: str = ""
    approval: str = ""  # ask, auto or sandbox; empty before the runtime says
    context: str = ""
    context_tokens: int | None = None
    context_window: int | None = None
    activity: str = "Starting"  # Starting, Ready, Working · 3 s, Waiting for your answer…
    waiting: str = ""  # "Waiting for the model · 4 s" while a task waits for a reply
    waiting_long: bool = False  # 30 s or more without a reply
    strict: bool = False  # asks twice before what cannot be undone


@dataclass
class Controls:
    ready: bool = False
    busy: bool = False
    task_running: bool = False
    question_open: bool = False
    can_send: bool = False
    send_label: str = "Send"
    placeholder: str = "Describe what you want to do in this folder…"
    modes: list[str] = field(default_factory=lambda: ["plan", "build", "tdd"])
    can_switch: bool = False  # mode, Ask, Auto or Sandbox, and model
    starting: bool = False  # the runtime is starting
    queued: bool = False  # the box's text goes once the runtime is ready


@dataclass
class Models:
    """The model chooser: open or not, the runtime's list (``picker.menu_view``),
    whether servers are still being asked, and a failure in plain words."""

    open: bool = False
    loading: bool = False
    menu: dict = field(default_factory=dict)
    message: str = ""
    failed: bool = False


@dataclass
class ChangedFile:
    path: str
    state: str = ""
    diff: str = ""
    truncated: bool = False
    message: str = ""
    added: int = 0
    removed: int = 0
    # A working-tree row (git): staged or unstaged, git's letter, what its contents
    # are (text, binary, large, protected, link, submodule) and whether its diff was
    # left out of the list's reply, to be read alone when it is selected.
    area: str = ""
    letter: str = ""
    kind: str = ""
    omitted: bool = False
    # A single-line label may contain escapes. Keep the original for file requests.
    original_path: str | None = None

    @property
    def source_path(self) -> str:
        return self.path if self.original_path is None else self.original_path

    @property
    def key(self) -> str:
        """What selects it: the path for the session's files, area and path for git's.
        A session file named git:… or session:… takes session: in front, so no file
        has another row's key."""
        if self.area:
            return f"git:{self.area}:{self.path}"
        return f"session:{self.path}" if self.path.startswith(("git:", "session:")) else self.path


@dataclass
class Attention:
    """Something the person should know when the window is not in front: a task
    ended, or a question waits. ``session`` is the session it happened in."""

    text: str
    session: str | None = None


@dataclass
class WorkingTree:
    """The working tree's changes as git reports them, when the folder is in a git
    repository (``repository`` False hides the group)."""

    repository: bool = False
    branch: str = ""
    detached: bool = False
    commit: str = ""
    files: list[ChangedFile] = field(default_factory=list)
    staged: int = 0
    unstaged: int = 0
    total: int = 0
    truncated: bool = False
    failed: str = ""  # git could not be read: why, in plain words


@dataclass
class JobRow:
    """A background command from the runtime's ``jobs``."""

    id: str
    command: str
    state: str  # starting, running, exited, failed, cancelled, timed_out, unknown
    active: bool = False
    exit_code: int | None = None
    created_ms: int | None = None
    started_ms: int | None = None
    ended_ms: int | None = None
    error: str = ""
    has_output: bool = False
    stopping: bool = False  # asked to stop, and not stopped yet
    text: str = ""  # the command with its line breaks

    @property
    def running(self) -> bool:
        return self.state in {"starting", "running"}


COMMAND_KEPT = 512  # what a job's record keeps of its command (execution/jobs.py)


def job_rows(records) -> list[JobRow]:
    """The jobs the runtime listed, as rows; a record that is not one is left out."""
    from .text import exact, one_line

    rows = {}
    for entry in records if isinstance(records, list) else []:
        if not isinstance(entry, dict) or not isinstance(entry.get("id"), str):
            continue
        command = str(entry.get("command") or "")
        times = {
            key: entry[key] if type(entry.get(key)) is int else None
            for key in ("exit_code", "created_ms", "started_ms", "ended_ms")
        }
        row = JobRow(
            id=one_line(entry["id"]),
            command=one_line(command),
            state=one_line(str(entry.get("state") or "unknown")),
            active=entry.get("active") is True,
            error=one_line(str(entry.get("error") or "")),
            has_output=bool(entry.get("log_id")),
            # The record keeps the start of a long command.
            text=exact(command) + ("…" if len(command) >= COMMAND_KEPT else ""),
            **times,
        )
        row.active = row.active and row.running  # not while its supervisor cleans up
        row.stopping = row.running and entry.get("stop_requested") is True
        rows.setdefault(row.id, row)
    return list(rows.values())


@dataclass
class Work:
    """Activity, Changes and Jobs, plus data for the composer's context report."""

    open: bool = False
    view: str = "activity"
    loading: bool = False
    message: str = ""
    # A reading that failed: what could not be read, in plain words, and the
    # runtime's own words, which the panel keeps behind "Details".
    failed: str = ""
    failed_detail: str = ""
    timelines: dict = field(default_factory=empty_timelines)
    plan: list[dict] = field(default_factory=list)  # text, status, owner
    plan_notice: str = ""
    changes: list[ChangedFile] = field(default_factory=list)
    git: WorkingTree = field(default_factory=WorkingTree)
    commands: int = 0
    selected: str = ""  # the changed file whose diff is shown
    job_rows: list[JobRow] | None = None  # background commands; None until they are read
    jobs_truncated: bool = False  # the runtime left older ones out
    jobs_unreadable: int = 0  # records it could not read
    job_output: dict = field(default_factory=dict)  # the opened row's (app/jobs.py)
    job_stops: dict = field(default_factory=dict)  # stops asked for: why one did not work
    context_detail: str = ""
    context_message: str = ""
    usage: Usage = field(default_factory=Usage)

    @property
    def remembered_view(self):
        from ..work_panel import remembered_view

        return remembered_view(self.view)


def duration_text(seconds: float) -> str:
    if seconds < 0.1:
        return "under 0.1 s"
    if seconds < 1:
        return f"{seconds:.1f} s"
    if seconds < 60:
        return f"{round(seconds)} s"
    return f"{int(seconds // 60)} min {int(seconds % 60):02d} s"


class ViewModel:
    def __init__(self):
        self.items: list[Item] = []
        self.status = Status()
        self.controls = Controls()
        self.sessions: list[SessionRow] = []
        self.sessions_message = ""
        self.sessions_loading = False  # the first list is on its way
        self.current_session: str | None = None
        self.draft = ""
        self.models = Models()
        self.work = Work()
        # The open session's state for its mark in the sidebar: running, waiting,
        # done, stopped, failed or empty before its first task.
        self.session_state = ""
        # Ctrl+O, as the terminal's: every task's steps with their output, the
        # tasks to come too, until it is pressed again.
        self.steps_open = False
        self.listeners: list[Callable[[str, Item | None], None]] = []

    def listen(self, listener: Callable[[str, Item | None], None]) -> None:
        self.listeners.append(listener)

    def emit(self, name: str, item: Item | None = None) -> None:
        for listener in list(self.listeners):
            listener(name, item)

    # The conversation.
    def add(self, item: Item) -> Item:
        if isinstance(item, (ToolStep, ApprovalCard)):
            last = self.items[-1] if self.items else None
            if isinstance(last, StepGroup) and not last.done:
                item.group = last.id
                last.entries.append(item)
                self.emit("changed", last)
                return item
            # Quiet by default: one line that opens; an open question shows anyway.
            group = StepGroup(
                entries=[item], folded=not self.steps_open, outputs_open=self.steps_open
            )
            item.group = group.id
            self._append(group)
            return item
        return self._append(item)

    def _append(self, item: Item) -> Item:
        self.items.append(item)
        self.emit("added", item)
        if len(self.items) > MAX_ITEMS:
            for old in self.items[: len(self.items) - MAX_ITEMS]:
                self.items.remove(old)
                self.emit("removed", old)
            if not (self.items and self.items[0].kind == "notice" and self.items[0].tone == "trim"):
                trimmed = Notice(
                    text="Earlier messages are not shown here; the saved session keeps them.",
                    tone="trim",
                )
                self.items.insert(0, trimmed)
                self.emit("added", trimmed)
        return item

    def steps(self) -> list[ToolStep]:
        return [step for item in self.items if isinstance(item, StepGroup) for step in item.steps]

    def group_of(self, step: Item) -> StepGroup | None:
        return next(
            (
                item
                for item in self.items
                if isinstance(item, StepGroup) and item.id == getattr(step, "group", None)
            ),
            None,
        )

    def changed(self, item: Item) -> None:
        if isinstance(item, (ToolStep, ApprovalCard)) and item.group is not None:
            if self.group_of(item) is not None:
                self.emit("changed", item)
        elif item in self.items:
            self.emit("changed", item)

    def finish_turn(self) -> None:
        """The turn is over: its timelines fold into their summaries, unless Ctrl+O
        shows every task's steps."""
        for item in self.items:
            if isinstance(item, StepGroup) and not item.done:
                item.done = True
                item.folded = item.folded or not self.steps_open
                self.emit("changed", item)

    def toggle_steps(self) -> bool:
        """Ctrl+O: show each task's steps with their output, or fold them again to
        one line each. Returns whether they are shown now."""
        self.steps_open = not self.steps_open
        for item in self.items:
            if isinstance(item, StepGroup):
                item.folded = not self.steps_open
                item.outputs_open = self.steps_open
                self.emit("changed", item)
        return self.steps_open

    def toggle_fold(self, group: StepGroup) -> None:
        if group in self.items:
            group.folded = not group.folded
            self.emit("changed", group)

    def set_session_state(self, state: str) -> None:
        if state != self.session_state:
            self.session_state = state
            self.emit("sessions")

    def remove(self, item: Item) -> None:
        if item in self.items:
            self.items.remove(item)
            self.emit("removed", item)

    def clear(self) -> None:
        self.items.clear()
        self.emit("reset")

    def find(self, kind: str, **fields) -> Item | None:
        for item in reversed(self.items):
            if item.kind == kind and all(getattr(item, k) == v for k, v in fields.items()):
                return item
        return None

    # The rest of the window.
    def set_status(self, **fields) -> None:
        for name, value in fields.items():
            setattr(self.status, name, value)
        self.emit("status")

    def set_controls(self, **fields) -> None:
        for name, value in fields.items():
            setattr(self.controls, name, value)
        self.emit("controls")

    def set_sessions(self, rows: list[SessionRow], message: str = "") -> None:
        self.sessions, self.sessions_message = rows, message
        self.sessions_loading = False
        self.emit("sessions")

    def set_draft(self, text: str) -> None:
        """Replace the message box's text; the box tells the model each edit."""
        self.draft = text
        self.emit("draft")

    def set_models(self, **fields) -> None:
        for name, value in fields.items():
            setattr(self.models, name, value)
        self.emit("models")

    def set_work(self, **fields) -> None:
        for name, value in fields.items():
            setattr(self.work, name, value)
        self.emit("work")

    def call_attention(self, text: str, session: str | None = None) -> None:
        """A task ended or a question waits; the window says so when it is not in front."""
        self.emit("attention", Attention(text=text, session=session))  # type: ignore[arg-type]

    def say(self, text: str, tone: str = "muted") -> None:
        """A short message that passes, such as why a key did nothing."""
        self.emit("notice", Notice(text=text, tone=tone))
