"""The Activity panel's model: what a person needs to keep up with the agent, in words.

``ActivityModel`` is fed the runtime's own event envelopes (``{"seq", "ts_ms", "kind"}``,
as the session records them), the person's key presses and the time; ``snapshot``
returns an ``Activity``: a frozen tree with every word, count and mark already
decided, so the terminal's panel and the desktop app draw the same thing. No Qt, no
prompt_toolkit and no clock in here: time comes in as arguments.

Times: ``task_started_ms``, ``task_ended_ms``, ``Now.since_ms`` and ``Away.since_ms``
are on the clock of the events' ``ts_ms`` (the same clock as ``now_ms``), so a panel
can run a live timer between snapshots. ``TapeCell.start_ms`` and ``StepLine.at_ms``
are milliseconds since the task started (a step line shows it as m:ss).
"""

from __future__ import annotations

import re
from collections import deque
from dataclasses import dataclass, field, replace
from functools import cache
from itertools import groupby
from operator import attrgetter

from . import activity_chapters, signs
from .activity_timeline import TaskTimeline, TimelineStep, _command_part, validation_reason
from .activity_timing import TimeSplit, _union
from .signs import STEP_FLAGS, StepFact
from .signs import TEST_RUNNERS as TEST_RUNNERS
from .signs import is_test_run as is_test_run
from .step_words import (
    SUBAGENT_TOOL,
    quoted,
    step_sentence,
    step_subject,
    step_words,
    subagent_name,
)

# What a tape cell or a step line stands for: the model thinking, reading (read, list,
# glob, grep, map, web fetch, docs search), editing (edit, write), running (shell,
# background, MCP and anything else that executes), you (a question open), none.
KINDS = ("think", "read", "edit", "run", "you", "none")
# The levels of the now block, strongest first.
LEVELS = ("needs_you", "keep_an_eye", "working", "stopped", "done", "idle")


@dataclass(frozen=True)
class TapeCell:
    """One cell of the tape: what took most of it, and a mark that wins the cell."""

    kind: str  # think, read, edit, run, you or none (after the task's end, or not yet)
    mark: str  # "", failed (a command failed in it) or passed (passed after failing)
    start_ms: int  # since the task started
    step_id: str | None  # the step that took most of it (or carries its mark)
    # How much happened in it, 0 to 4: steps started, edits made, questions asked and
    # lines of output, for a pulse drawn with block heights.
    weight: int = 0


@dataclass(frozen=True)
class Now:
    """What happens right now, in words. ``since_ms`` starts the live timer (absolute)."""

    level: str  # working, needs_you, keep_an_eye, done, stopped or idle
    headline: str
    lines: tuple[str, ...]
    since_ms: int | None
    # "failed" when the task is done but its last command failed (not a clean finish);
    # the panel colours the level by it. "" otherwise.
    mark: str = ""
    # A first approval has only its subject in lines. The conversation already shows it.
    approval_subject_only: bool = False


@dataclass(frozen=True)
class Away:
    """Shown when no key was pressed for a while and something happened meanwhile."""

    since_ms: int  # the last key press (absolute)
    summary: str


@dataclass(frozen=True)
class PlanItem:
    text: str
    status: str  # done, in_progress or pending


@dataclass(frozen=True)
class FileRow:
    path: str  # as the conversation shows it, relative to the folder
    added: int
    removed: int
    kind: str  # edited or new; read for a row of Changes.read_only
    active: bool  # a step is touching it right now
    asked: bool  # an open question is about it
    reads: int = 0  # how often the task read it or found it in a search
    edits: int = 0  # how often the task edited it


@dataclass(frozen=True)
class Changes:
    """The session's edited files, newest first, and their totals."""

    files: tuple[FileRow, ...]
    added: int
    removed: int
    can_undo: bool | None  # None: nothing edited yet
    # Files the task read or found in a search but did not change, newest first, at
    # most 12 (path and reads).
    read_only: tuple[FileRow, ...] = ()


@dataclass(frozen=True)
class StepLine:
    """One line of the steps list: a plain sentence with its clock."""

    at_ms: int  # since the task started
    kind: str  # think, read, edit, run or you: the glyph's kind
    text: str
    right: str  # a duration ("8s") or counts ("+14 −9"), drawn at the right edge
    mark: str  # "", failed, passed, refused (you said no), retry (the model tried again)
    new: bool  # new since the person's last key, while away
    step_ids: tuple[str, ...]  # the call ids it stands for (a folded line has several)
    running: bool
    # Peek: a folded run's steps with their times, a command's last output lines, an
    # edit's files with +/−.
    detail: tuple[str, ...] = ()
    duration_ms: int | None = None  # how long it took (so far, while it runs)
    # What the events say about its reach: "outside" (changes outside the folder),
    # "network" (reaches other computers), "unknown" (a command the rules did not know).
    flags: tuple[str, ...] = ()
    # A compact row may identify one observation even when its call ID was reused.
    timeline_key: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class SubagentRow:
    """A subagent the task started; a finished one stays 10 s, then leaves."""

    name: str
    state: str  # running, done or failed
    since_ms: int  # when it started (absolute)
    activity: str  # its latest activity, in its own words
    steps: int


@dataclass(frozen=True)
class JobRow:
    """A background command, from the job store."""

    command: str
    state: str  # running, done, failed or stopped
    since_ms: int | None  # when it started (absolute)
    exit_code: int | None


@dataclass(frozen=True)
class Footer:
    mode: str  # Build, Plan, TDD or Docs
    permissions: str  # Ask, Auto or Sandbox
    context_percent: int | None
    model_calls: int
    model: str = ""  # the model's name
    context_used: int | None = None  # tokens
    context_window: int | None = None  # tokens


@dataclass(frozen=True)
class TaskRow:
    """One of the session's earlier tasks, folded to a row."""

    title: str
    duration_ms: int
    files: int  # files it edited
    added: int
    removed: int
    outcome: str  # done, failed or stopped
    steps: int
    cells: tuple[str, ...] = ()  # its tape, in kinds, for a small strip
    tokens: int = 0
    timeline: tuple[TimelineStep, ...] = field(default=(), compare=False, repr=False)
    followups: tuple[tuple[int, str], ...] = field(default=(), repr=False)


# ------------------------------------------------------------------ SPEC-2 (phase 0)
#
# The second spec's pieces (SPEC-2, section 6), every field with a default: phase 1
# fills them; until then a snapshot carries them at their defaults.


@dataclass(frozen=True)
class Forecast:
    """A step the line ahead expects."""

    kind: str = ""  # think, read, edit, run, you, end
    subject: str = ""
    start_ms: int = 0  # since the task started
    length_ms: int = 0
    sure: str = "guess"
    asks: bool = False
    why: str = ""


@dataclass(frozen=True)
class Usual:
    """The running action's usual time, from earlier runs."""

    what: str = ""
    runs: int = 0
    low_ms: int = 0
    high_ms: int = 0
    median_ms: int = 0


@dataclass(frozen=True)
class You:
    """The You row: when the person is needed next."""

    state: str = "idle"  # look_now, soon, free, held, done, idle
    words: str = ""
    low_ms: int | None = None  # the rounded range until you are needed (Soon, Free)
    high_ms: int | None = None
    since_ms: int | None = None  # absolute: the question, the end, else your last turn
    right: int = 0  # promises kept, of ``checked`` (the whole session)
    checked: int = 0


@dataclass(frozen=True)
class AxisMark:
    cell: int = 0
    mark: str = ""  # stop, watch, note, budget, held, restored, cursor
    rule_id: str = ""


@dataclass(frozen=True)
class Line:
    """The line: the tape and the future ahead of the gear."""

    future: tuple[str, ...] = ()  # think, step, you, end or ""
    future_cell_ms: int = 4000
    marks: tuple[AxisMark, ...] = ()
    forecast: tuple[Forecast, ...] = ()
    if_yes: tuple[Forecast, ...] = ()
    if_no: str = ""
    # The future cell where you are first needed (a step that would ask), or None: the
    # calm line shows one "?" there; the end keeps its ◇.
    next_need: int | None = None


@dataclass(frozen=True)
class Sign:
    kind: str = ""  # slipping or circles
    lines: tuple[str, ...] = ()
    since_ms: int = 0


@dataclass(frozen=True)
class Reach:
    furthest: str = "look"
    fence: str = ""
    past_fence: int = 0
    cannot_undo: int = 0
    unknown: int = 0
    rungs: tuple[tuple[str, int, str], ...] = ()  # (class, count, marks)


@dataclass(frozen=True)
class Chapter:
    title: str = ""
    mark: str = ""
    at_ms: int = 0
    duration_ms: int = 0
    open: bool = False
    lines: tuple[StepLine, ...] = ()
    step_ids: tuple[str, ...] = ()
    source_seqs: tuple[int, ...] = ()

    def expanded_steps(self, timeline: tuple[TimelineStep, ...]) -> tuple[StepLine, ...]:
        """Resolve the chapter's events only when inspected. A tool's start and
        result can share a timeline row, even when a later call reused its ID."""
        sources = set(self.source_seqs)
        if not sources:
            return self.lines
        return (
            tuple(
                StepLine(
                    event.at_ms,
                    event.kind,
                    event.text,
                    event.right,
                    event.mark,
                    False,
                    event.step_ids,
                    event.running,
                    timeline_key=event.key,
                )
                for event in timeline
                if event.seq in sources or any(phase.seq in sources for phase in event.phases)
            )
            or self.lines
        )


@dataclass(frozen=True)
class Board:
    """File names per shelf."""

    looked: tuple[str, ...] = ()
    changed: tuple[str, ...] = ()
    checked: tuple[str, ...] = ()
    settled: tuple[str, ...] = ()
    oldest_change_ms: int | None = None


@dataclass(frozen=True)
class Rule:
    id: str = ""
    kind: str = ""
    subject: str = ""
    action: str = "hold"  # hold, tell, note
    value: int | None = None
    words: str = ""
    on: bool = True
    fired_ms: int | None = None

    @property
    def display(self) -> str:
        """Distinguish same-named files in different workspace folders."""
        if "/" in self.subject and not self.subject.startswith("/"):
            if self.kind == "change_file":
                return "before any change to " + self.subject
            if self.kind == "watch" and self.words.startswith(
                "when " + name_of(self.subject) + " "
            ):
                return self.words.replace(
                    "when " + name_of(self.subject), "when " + self.subject, 1
                )
        return self.words

    def usage(self, budgets) -> str:
        if not self.on or not self.kind.startswith("budget_"):
            return ""
        kind = self.kind.removeprefix("budget_")
        for budget in budgets:
            if (budget.kind, budget.limit, budget.action) != (kind, self.value, self.action):
                continue
            if kind == "time":
                return f"{clock(budget.used)} of {clock(budget.limit)}"
            suffix = "%" if kind == "context" else ""
            return f"{budget.used}{suffix} of {budget.limit}{suffix}"
        return ""

    @property
    def group(self) -> str:
        if self.action == "tell":
            return "Watches"
        if self.action == "note":
            return "Notes"
        return "Limits" if self.kind.startswith("budget_") else "Stop points"


@dataclass(frozen=True)
class Hold:
    state: str = ""  # held, stepping
    by: str = ""
    rule_id: str = ""
    next_step: str = ""
    since_ms: int | None = None
    # Runtime controls verify the receipt separately from the displayed hold's value.
    seq: int | None = field(default=None, compare=False, repr=False)


@dataclass(frozen=True)
class Budget:
    kind: str = ""  # time, steps, calls, context, untested
    used: int = 0
    limit: int = 0
    action: str = "hold"


@dataclass(frozen=True)
class Scores:
    you_right: int = 0
    you_checked: int = 0
    last: str = ""  # "✓✓✗✓…", newest last
    steps_right: int = 0
    steps_checked: int = 0


@dataclass(frozen=True)
class Activity:
    title: str
    task_started_ms: int | None
    task_ended_ms: int | None
    elapsed_ms: int
    tape: tuple[TapeCell, ...]
    cell_ms: int
    head: int | None  # the cell the gear stands on while the task runs
    now: Now
    away: Away | None
    plan: tuple[PlanItem, ...]
    plan_done: int
    changes: Changes
    steps: tuple[StepLine, ...]
    footer: Footer
    time_split: TimeSplit | None  # once the task is done
    unseen: int = 0  # step lines new since the person's last key
    needs_you: bool = False  # a question waits: the status line says so when the panel is hidden
    subagents: tuple[SubagentRow, ...] = ()
    background: tuple[JobRow, ...] = ()
    longest_ms: int = 0  # the longest step line's duration, for duration bars
    earlier: tuple[TaskRow, ...] = ()  # the session's earlier tasks, newest last
    # SPEC-2 (section 6): filled from phase 1 on.
    line: Line = Line()
    you: You = You()
    usual: Usual | None = None
    sign: Sign | None = None
    reach: Reach = Reach()
    chapters: tuple[Chapter, ...] = ()
    still_open: tuple[str, ...] = ()
    board: Board = Board()
    rules: tuple[Rule, ...] = ()
    hold: Hold | None = None
    budgets: tuple[Budget, ...] = ()
    scores: Scores = Scores()
    then_ms: int | None = None  # travel: the moment shown, when not now
    then_now: tuple[str, ...] = ()
    told: str = ""  # a watch that fired in the last 10 s, in words ("pytest -q passed")
    step_count: int = 0  # distinct observed tool calls, including subagent tools
    timeline: tuple[TimelineStep, ...] = ()  # the task's individual actions, oldest first
    followups: tuple[tuple[int, str], ...] = field(default=(), repr=False)


# ------------------------------------------------------------------ the model

CELLS = 36  # the tape's cells; a cell is 2 s until the task no longer fits, then doubles
FIRST_CELL_MS = 2_000
AWAY_MS = 20_000  # no key for this long, and something happened: "While you were away"
LIVE_ROWS = 20_000  # this session's history rows kept, to rebuild the tables with
TOLD_MS = 10_000  # a watch that fired is told this long
# What a watch waits for: None or "read"/"changed" a file; a command "passes", "fails" or
# "ends" (a subagent or a background command "ends" too); a step "past_usual".
WATCH_VALUES = (None, "read", "changed", "passes", "fails", "ends", "past_usual")
LONG_RUN_MS = 120_000  # a command running this long: keep an eye
SILENT_MS = 60_000  # a command printing nothing for this long: keep an eye
CONTEXT_EYE = 85  # percent of the context used: keep an eye
HELPER_STAYS_MS = 10_000  # a finished subagent's row stays this long
DETAIL_LINES = 8  # a command's last output lines, for peek

READ_TOOLS = {
    "read",
    "list",
    "glob",
    "grep",
    "map",
    "web_fetch",
    "web_search",
    "docs",
    "output",
    "jobs",
}
EDIT_TOOLS = {"edit", "write"}
COMMAND_TOOLS = {"shell", "background"}
# The model's own bookkeeping: no step line, its time is the model's.
INTERNAL_TOOLS = {
    "update_plan",
    "session_memory",
    "skill",
    "agents",
    "workflow",
    "tdd_cycle",
    "team",
}


# The done headline's end when the task's last command failed: not a clean finish.
LAST_FAILED = " · last command failed ✗"


def clock(ms: int) -> str:
    """m:ss, as a step line's time says it."""
    seconds = max(0, ms) // 1000
    return f"{seconds // 60}:{seconds % 60:02d}"


def took(ms: int) -> str:
    """A duration: "8s" under a minute, then "m:ss"."""
    seconds = max(0, round(ms / 1000))
    return f"{seconds}s" if seconds < 60 else f"{seconds // 60}:{seconds % 60:02d}"


def counts(added: int, removed: int) -> str:
    """An edit's counts for a step or a file row; a part that is nothing is left out."""
    parts = ([f"+{added}"] if added else []) + ([f"−{removed}"] if removed else [])
    return " ".join(parts)


def plural(count: int, word: str) -> str:
    return f"{count} {word}{'' if count == 1 else 's'}"


def name_of(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1] or path


class _Step:
    """One tool step of a task, as its events tell it."""

    def __init__(self, call_id: str, tool: str, summary: str, effects, started: int, arguments):
        self.id, self.tool, self.summary = call_id, tool, summary
        self.started, self.ended = started, None
        self.position = 0
        self.arguments = arguments if isinstance(arguments, dict) else {}
        self.failed = self.stopped = self.refused = False
        self.flags: set[str] = set()  # outside, network, unknown: as its events say
        self.exit_code = None
        self.output, self.last_output = "", started
        self.added = self.removed = 0
        self.whole = True
        self.path = self.absolute = ""
        self.new_file = False
        # For signs.StepFact: the action's effects, its classification label, the file's
        # content after it (a hash), TDD mode, and the event order.
        self.effects = (
            tuple(str(each) for each in effects) if isinstance(effects, (list, tuple)) else ()
        )
        self.label = self.after = ""
        self.tdd = False
        self.seq = 0
        head = summary.split("\n", 1)[0]
        if tool in EDIT_TOOLS:
            self.kind = "edit"
            self._edit(summary)
        elif tool in COMMAND_TOOLS or tool == SUBAGENT_TOOL:
            self.kind = "run"
        elif tool in READ_TOOLS:
            self.kind = "read"
        else:
            effects = set(effects or ())
            self.kind = (
                "run"
                if "execute" in effects or not effects
                else "edit"
                if "write" in effects
                else "read"
            )
        if not self.path:
            word = tool.title() + " "
            self.path = head[len(word) :] if head.startswith(word) else ""
        command = self.arguments.get("command")
        if isinstance(command, str) and command.strip():
            self.command = command.strip().split("\n", 1)[0]
        else:
            lines = summary.split("\n")
            run = next((line for line in lines if line.startswith("Run: ")), "")
            self.command = command = run[5:] if run else ""
        # Read from the whole command; the panel names its first line.
        self.told = signs.told_by(tool, command) if self.command else None

    def _edit(self, summary: str) -> None:
        from .app.diffs import parse_diff
        from .presentation import edit_counts

        self.added, self.removed, self.whole = edit_counts(self.tool, summary)
        files = parse_diff(summary)
        if files:
            self.path = files[0].path
            self.new_file = files[0].new_file and self.tool == "write"

    @property
    def key(self) -> tuple:
        """What makes two steps the same action: "again" and "passed after failing"."""
        return (self.tool, self.command or self.path or self.summary.split("\n", 1)[0])

    @property
    def tells(self) -> bool:
        """Whether its end tells how the tests it ran went."""
        told = self.told
        return told is not None and (told.failed if self.failed else told.passed)

    def last_lines(self, count: int = DETAIL_LINES) -> tuple[str, ...]:
        rows = [line.rstrip() for line in self.output.replace("\r", "\n").split("\n")]
        return tuple(line for line in rows if line.strip())[-count:]


@dataclass(frozen=True, slots=True)
class _EarlierCommands:
    latest: _Step
    last_recorded_failed: bool
    summary: str


class _Question:
    def __init__(self, request_id: str, action: dict, asked: int):
        call = action.get("call") if isinstance(action.get("call"), dict) else {}
        self.id, self.asked, self.resolved = request_id, asked, None
        self.call_id = str(call.get("id") or "")
        self.answer = ""  # yes, session, no or closed
        self.flags: set[str] = set()
        self.seq = 0
        summary = str(action.get("summary") or call.get("name") or "")
        self.step = _Step(
            self.call_id,
            str(call.get("name") or ""),
            summary,
            action.get("effects"),
            asked,
            call.get("arguments"),
        )

    @property
    def label(self) -> str:
        """What the question is about, after "You said yes to"."""
        step = self.step
        if step.command:
            return step.command
        if step.tool in EDIT_TOOLS:
            return ("editing " if step.tool == "edit" else "writing ") + name_of(step.path)
        return f"using {step.tool.replace('_', ' ')}"

    @property
    def asking(self) -> str:
        """The open question's line: "Asked to run pytest -q"."""
        step = self.step
        if step.command:
            return f"Asked to run {step.command}"
        if step.tool in EDIT_TOOLS:
            return f"Asked to {step.tool} {name_of(step.path)}"
        return f"Asked to use {step.tool.replace('_', ' ')}"

    @property
    def kind(self) -> str:
        """What is asked, in a few words: "A command: pytest", "An edit: parser.py"."""
        step = self.step
        if step.tool in COMMAND_TOOLS and step.command:
            whole = step.arguments.get("command")
            named = _command_part(whole if isinstance(whole, str) else step.command)
            kind = "A background command" if step.tool == "background" else "A command"
            return f"{kind}: {named}" if named else kind
        if step.tool == "edit":
            return f"An edit: {name_of(step.path)}"
        if step.tool == "write":
            return (
                f"A new file: {name_of(step.path)}"
                if step.new_file
                else f"A write: {name_of(step.path)}"
            )
        if step.tool == "web_fetch":
            address = str(step.arguments.get("url") or step.path)
            return f"A web page: {address.split('//', 1)[-1].split('/', 1)[0]}"
        return f"A tool: {step.tool.replace('_', ' ')}"

    @property
    def action(self) -> str:
        """The action in full, as the needs-you block says it."""
        step = self.step
        if step.command:
            return f"Run {step.command}"
        if step.tool in EDIT_TOOLS:
            verb = "Edit" if step.tool == "edit" else "Write"
            return f"{verb} {step.path} {counts(step.added, step.removed)}".rstrip()
        return step.summary.split("\n", 1)[0]


class _Helper:
    def __init__(self, call_id: str, name: str, started: int):
        self.id, self.name, self.started = call_id, name, started
        self.ended = None
        self.failed = False
        self.activity = ""
        self.steps = 0
        # Its name and task in words: an activity that only repeats them is not shown.
        self.task_words: set[str] = set()


class _Watch:
    """A watch the person set (ActivityModel.watch): never holds; tells when it fires."""

    def __init__(self, ident: str, subject: str, value: str | None, on: bool, since: int):
        self.id, self.subject, self.value, self.on = ident, subject, value, on
        self.since = since  # set at this moment: what happened before never fires it
        self.fired_ms: int | None = None
        self.done: set = set()  # what fired it: each step, subagent or job once
        self.spent = False  # a one-time watch (a subagent or background command) that fired


def _same_command(subject: str, step: _Step) -> bool:
    """Whether a watch's subject names the step's command (or its key, "shell pytest -q")."""
    wanted = " ".join(subject.split())
    return bool(step.command) and wanted in {
        " ".join(step.command.split()),
        " ".join(" ".join(step.key).split()),
    }


class _Task:
    def __init__(self, seq, text: str, started: int):
        first = next((line.strip() for line in text.splitlines() if line.strip()), "")
        self.seq, self.title, self.started = seq, first[:120], started
        self.timeline = TaskTimeline(seq, started)
        self.time_split: TimeSplit | None = None
        self.ended = None
        self.stop = None
        self.steps: dict[str, _Step] = {}
        self.running_steps: dict[str, _Step] = {}
        self.questions: dict[str, _Question] = {}
        # Step lines in the order they happened: ("step", id), ("question", id), ("retry", n).
        self.order: list[tuple[str, object]] = []
        self.retries: list[tuple[int, object, object, str]] = []
        self.retrying: int | None = None  # the open retry's index, until the model answers
        self.plan: list[PlanItem] = []
        self.model_calls = 0
        self.idle_since = started  # since the model has had the word
        self.writing_since: int | None = None
        self.helpers: dict[str, _Helper] = {}
        self.outputs: list[tuple[int, int]] = []  # (when, lines) of each output chunk
        # For the line ahead (activity_ahead): the last outcome, tests and edits.
        self.outcome: tuple[str, str] = ("start", "")
        self.last_test, self.last_test_failed = "", False
        self.last_test_told = True  # its exit status said how the tests went
        self.test_passed_after_edit = False
        self.last_edited = ""
        self.edit_count = self.edits_then_test = 0
        self.edit_pending = False  # an edit since the last test run
        self.failing_paths: tuple[str, ...] = ()
        self.plan_edit_since = False
        self.after_no = False
        self.turn_at = started  # your last turn: the request, an answer, going on, a note
        self.promise_after = ""  # the asked step whose start makes the promise after a yes
        self.session_yes_before: frozenset[str] = frozenset()
        # The hold (task_held), why, when it began, and the time held before it.
        self.hold: Hold | None = None
        self.hold_why = ""
        self.held_since: int | None = None
        self.held_ms = 0
        self.calls_run = 0  # tool calls that ran, as the hold gate counts its steps
        self.notified_limits: set[str] = set()
        self.promise: tuple[int, int] | None = None  # (low, high) absolute
        self.expected: Forecast | None = None  # the step the line expects next
        # For signs.StepFact: model turns [start, end, flags, seq], plan updates
        # (when, flags, seq), and what was saved before each call (call id: before hash
        # of its first file, whether the workspace was saved: None when not said).
        self.turns: list[list] = []
        self.others: list[tuple[int, tuple[str, ...], int]] = []
        self.saved: dict[str, tuple[str, bool | None]] = {}
        self.plan_done_seen = 0
        self.reads: dict[str, list[int]] = {}  # path: [times read or found, last]
        self.edits: dict[str, int] = {}  # path: times edited

    def add_step(self, step: _Step, *, order_entry=None) -> None:
        # Keep the original insertion order for equal starts, including reused call IDs.
        previous = self.steps.get(step.id)
        step.position = previous.position if previous is not None else len(self.steps)
        self.steps[step.id] = step
        self.order.append(order_entry or ("step", step.id))
        if step.ended is None:
            self.running_steps[step.id] = step


class ActivityModel:
    """The Activity panel's model. ``feed`` takes every runtime event envelope,
    ``key_pressed`` every key the person presses (Enter on a task too), ``jobs`` the job
    store's rows; ``snapshot`` says it all in words for a moment ``now_ms``."""

    def __init__(self, context_window: int | None = None):
        from .core.checkpoints import Checkpoints

        self.context_window = context_window
        self.context_tokens: int | None = None
        self.mode, self.permissions = "Build", "Ask"
        self.workspace = ""
        self.task: _Task | None = None
        self.last_key: int | None = None
        self.now = 0
        self.checkpoints = Checkpoints()
        self.calls: dict[str, dict] = {}
        # The session's edited files, by absolute path: (path shown, added, removed,
        # kind, last edit).
        self.files: dict[str, list] = {}
        self.restored: set[str] = set()
        # Earlier answers and runs, for the needs-you block: (key, answer, ts, task seq).
        self.answers: list[tuple] = []
        self.runs: list[tuple] = []  # (key, took ms, failed)
        self.job_rows: tuple[JobRow, ...] = ()
        self.model_name = ""
        self.history_rows: tuple = ()
        self.watches: dict[str, _Watch] = {}  # by id, in the order they were set
        self._next_watch = 1
        self.fires: deque = deque(maxlen=200)  # (when, words) of each watch that fired
        from .activity_ahead import Score, Tables
        from .activity_history import RowMaker

        self.tables = Tables()
        # The live session's rows, made as saved sessions' rows are (one source).
        self.row_maker = RowMaker()
        self.live_rows: deque = deque(maxlen=LIVE_ROWS)
        self.permission = "ask"  # ask, auto or sandbox, as the rows say it
        # The session's rules (hold_rules_changed) and when each last held.
        self.rules: list[dict] = []
        self.rule_fired: dict[str, int] = {}
        self.mode_key = ""  # the mode's name (tdd …), for the signs
        self.session_yes: set[tuple[str, str]] = set()
        self.promises = Score()  # the You row's ranges, kept or missed
        self.guesses = Score()  # the first hollow step against the next real one
        self.earlier: list[TaskRow] = []  # the session's tasks before this one
        self._seq = 0
        self._seen: set[int] = set()
        # Keep the compact timeline, not the old task's command output. A later
        # undo, recovery acknowledgement or background exit can belong to it.
        self._timelines: dict[int, TaskTimeline] = {}
        self._earlier_index: dict[int, int] = {}
        self._job_timelines: dict[str, TaskTimeline] = {}
        # Remember launches while watched, including jobs that finish before the first poll.
        self._watched_jobs: dict[str, tuple[str, tuple[str, ...]]] = {}

    # -------------------------------------------------------------- input

    def set_context_window(self, window: int | None) -> None:
        self.context_window = window if type(window) is int and window > 0 else None

    def key_pressed(self, ts_ms: int) -> None:
        if type(ts_ms) is int:
            self.last_key = ts_ms if self.last_key is None else max(self.last_key, ts_ms)

    def tick(self, now_ms: int) -> None:
        if type(now_ms) is int:
            self.now = max(self.now, now_ms)
            self._judge_time(self.now)

    def jobs(self, rows) -> bool:
        """Refresh the job store and report changes to its rows or an owning task's timeline."""
        shown = []
        timeline_changed = False
        running = {(job.command, job.since_ms) for job in self.job_rows if job.state == "running"}
        for row in rows if isinstance(rows, (list, tuple)) else []:
            if not isinstance(row, dict):
                continue
            owner = (
                self._job_timelines.get(row.get("id")) if isinstance(row.get("id"), str) else None
            )
            if owner and owner.update_job(row):
                self._refresh_earlier(owner)
                timeline_changed = True
            if not isinstance(row.get("command"), str):
                continue
            code = row.get("exit_code") if type(row.get("exit_code")) is int else None
            state = str(row.get("state") or "")
            if row.get("active") is True or state in {"starting", "running"}:
                word = "running"
            elif state == "cancelled":
                word = "stopped"
            elif state == "unknown" or state == "exited" and code is None:
                word = "unknown"
            elif code == 0:
                word = "done"
            else:
                word = "failed"
            created = row.get("created_ms") if type(row.get("created_ms")) is int else None
            command = row["command"].strip().split("\n", 1)[0]
            shown.append(JobRow(command, word, created, code))
            if word in {"running", "unknown"}:
                continue
            job_id = row.get("id") if isinstance(row.get("id"), str) else ""
            pending = self._watched_jobs.get(job_id)
            if pending and row.get("call_id") and row["call_id"] != pending[0]:
                continue
            if not pending and (command, created) not in running:
                continue
            self._watched_jobs.pop(job_id, None)
            key = ("job", job_id, command, created)
            ts = row.get("ended_ms") if type(row.get("ended_ms")) is int else self.now
            outcome = {"done": "passes", "failed": "fails"}.get(word)
            for watch in self._watching({"ends", outcome} if outcome else {"ends"}):
                watching_launch = pending and watch.id in pending[1]
                if not watching_launch and (
                    (command, created) not in running
                    or " ".join(watch.subject.split()) != " ".join(command.split())
                ):
                    continue
                if ts < watch.since:
                    continue
                verb = {"ends": "ended", "passes": "passed", "fails": "failed"}[watch.value]
                self._fire(watch, key, ts, f"{command} {verb}", once=watch.value == "ends")
        previous = self.job_rows
        self.job_rows = tuple(shown)
        return timeline_changed or self.job_rows != previous

    def feed(self, envelope: dict) -> None:
        """One runtime event; anything it cannot read is passed over."""
        try:
            self._feed(envelope)
        except (AttributeError, KeyError, TypeError, ValueError, IndexError):
            return

    def _feed(self, envelope: dict) -> None:
        kind = envelope.get("kind") if isinstance(envelope, dict) else None
        if not isinstance(kind, dict):
            return
        name = kind.get("type")
        ts = envelope.get("ts_ms")
        ts = ts if type(ts) is int else self.now
        self.now = max(self.now, ts)
        seq = envelope.get("seq")
        if type(seq) is not int:
            self._seq += 1
            seq = -self._seq
        elif seq > 0:
            if seq in self._seen:
                return
            self._seen.add(seq)
        if name in {
            "user_message",
            "files_restored",
            "checkpoint_saved",
            "tool_started",
            "tool_finished",
        }:
            self.checkpoints.observe({"seq": seq, "ts_ms": ts, "kind": kind})
        active = self._running()
        idle = self.task.idle_since if self.task is not None else None
        self._judge_time(ts)  # a step past its usual, by the usual before this event
        for row in self.row_maker.feed(envelope):
            self.live_rows.append(row)
            self.tables.add(row)
        self.permission = self.row_maker.permission
        handler = getattr(self, "_on_" + str(name), None)
        if handler is not None:
            handler(kind, ts, seq)
        self._learn(name, kind, ts, idle, seq)
        tracked = self.task if name == "user_message" else active
        if name in {"files_restored", "conversation_rewound"} and type(kind.get("task")) is int:
            timeline = self._timelines.get(kind["task"])
            if timeline:
                timeline.record_recovery(name, kind, ts, seq)
                self._refresh_earlier(timeline)
        elif name == "action_outcome_unknown":
            for timeline in reversed(self._timelines.values()):
                if timeline.record_unknown(kind, ts, seq):
                    self._refresh_earlier(timeline)
                    break
        elif tracked is not None:
            job = tracked.timeline.observe(
                name,
                kind,
                ts,
                seq,
                tracked,
                self.calls,
                clock_recorded=type(envelope.get("ts_ms")) is int,
            )
            if tracked.ended is not None:
                tracked.time_split = TimeSplit.recorded(
                    tracked.timeline, tracked.ended - tracked.started
                )
            if job:
                self._job_timelines[job] = tracked.timeline
                call_id = kind.get("result", {}).get("call_id")
                launch = tracked.steps.get(call_id)
                if launch and launch.command:
                    ids = tuple(
                        w.id
                        for w in self._watching({"ends", "passes", "fails"})
                        if _same_command(w.subject, launch)
                    )
                    if ids:
                        self._watched_jobs[job] = (launch.id, ids)
        if name in {"tool_finished", "helper_finished", "turn_ended"}:
            self._judge(ts)
        if self.rules and name in {
            "tool_finished",
            "assistant_message",
            "hold_rules_changed",
            "user_message",
        }:
            self._judge_limits(ts)

    def prompt_text(self, key: str) -> str | None:
        """Read a prompt on demand without putting message bodies into snapshots."""
        match = re.fullmatch(r"task:([0-9]{1,16}):event:[0-9]{1,16}", key)
        timeline = self._timelines.get(int(match[1])) if match else None
        return timeline.prompt_text(key) if timeline else None

    def _refresh_earlier(self, timeline: TaskTimeline) -> None:
        index = self._earlier_index.get(timeline.task_seq)
        if index is not None:
            self.earlier[index] = replace(
                self.earlier[index], timeline=timeline.snapshot(), followups=timeline.followups()
            )

    def _on_session_started(self, kind, ts, seq):
        self.configure(kind)

    def configure(self, settings: dict) -> None:
        """Show the settings in effect when the terminal opens this session."""
        from .modes import MODES

        self.workspace = str(settings.get("workspace") or "")
        self._set_model(settings.get("model"))
        mode = settings.get("mode")
        if mode in MODES:
            self.mode_key, self.mode = mode, MODES[mode].title
        self._permissions(settings)

    def _on_session_resumed(self, kind, ts, seq):
        task = self._running()
        if task is not None and kind.get("stopped_task") == task.seq:
            # No end event survived the interruption. Time spent with the app closed
            # is outside the task; keep its last recorded moment as the endpoint.
            self._on_turn_ended({"stop": "interrupted"}, task.timeline.last_recorded_ms, seq)

    def _on_model_changed(self, kind, ts, seq):
        self._set_model(kind.get("to"))

    def _set_model(self, model):
        if isinstance(model, dict) and isinstance(model.get("model"), str) and model["model"]:
            self.model_name = " ".join(model["model"].split())

    def _on_mode_changed(self, kind, ts, seq):
        from .modes import MODES

        mode = MODES.get(kind.get("to"))
        self.mode = mode.title if mode else self.mode

    def _on_policy_changed(self, kind, ts, seq):
        if "approval" in kind:
            self._permissions(kind)
            self.session_yes.clear()  # a switch drops the session's answers (policy.py)

    def _permissions(self, kind: dict) -> None:
        """Ask, Auto or Sandbox from the event's raw approval ("always", "remember",
        "auto") and enforcement, as the status line says it (policy.approval_mode)."""
        from .policy import MODE_NAMES, approval_mode

        approval, enforcement = kind.get("approval"), kind.get("enforcement")
        if isinstance(approval, str):
            mode = approval_mode(approval, enforcement if isinstance(enforcement, dict) else {})
            self.permissions = MODE_NAMES.get(mode, self.permissions)

    def _on_user_message(self, kind, ts, seq):
        text = kind.get("text")
        if self.task is not None:
            if self.task.ended is None:
                self.task.timeline.close_open()
            self._earlier_index[self.task.seq] = len(self.earlier)
            self.earlier.append(self._row(self.task, self.task.timeline.last_recorded_ms))
        self.task = _Task(seq, text if isinstance(text, str) else "", ts)
        self._timelines[seq] = self.task.timeline
        self.calls.clear()
        # The session's "yes for this session" answers before this task (signs: ◎).
        self.task.session_yes_before = frozenset(" ".join(key) for key in self.session_yes)
        if self.last_key is None or self.last_key < ts - AWAY_MS:
            # The request was the person's last word: nothing since is "while away" yet.
            self.last_key = ts

    def _on_assistant_delta(self, kind, ts, seq):
        task = self._running()
        if task is not None:
            task.retrying = None
            if task.writing_since is None:
                task.writing_since = ts

    def _on_assistant_message(self, kind, ts, seq):
        usage = kind.get("usage") if isinstance(kind.get("usage"), dict) else {}
        if type(usage.get("input_tokens")) is int:
            self.context_tokens = usage["input_tokens"] + (
                usage.get("output_tokens") if type(usage.get("output_tokens")) is int else 0
            )
        task = self._running()
        if task is not None:
            task.model_calls += 1
            task.retrying = None
            task.writing_since = None
            task.idle_since = ts

    def _on_conversation_compacted(self, kind, ts, seq):
        self.context_tokens = None

    def _on_model_retry(self, kind, ts, seq):
        task = self._running()
        if task is not None:
            reason = kind.get("reason") if isinstance(kind.get("reason"), str) else ""
            task.retries.append((ts, kind.get("attempt"), kind.get("of"), " ".join(reason.split())))
            task.retrying = len(task.retries) - 1
            task.order.append(("retry", task.retrying))

    def _on_tool_call_requested(self, kind, ts, seq):
        call = kind.get("call")
        if isinstance(call, dict) and isinstance(call.get("id"), str):
            self.calls[call["id"]] = call

    def _on_plan_updated(self, kind, ts, seq):
        task = self._running()
        steps = kind.get("steps")
        if task is None or not isinstance(steps, list):
            return
        task.plan = [
            PlanItem(
                " ".join(str(step.get("text") or "").split()),
                step.get("status") if step.get("status") in {"done", "in_progress"} else "pending",
            )
            for step in steps
            if isinstance(step, dict)
        ]

    def _on_tool_started(self, kind, ts, seq):
        task = self._running()
        call_id = kind.get("call_id")
        if task is None or not isinstance(call_id, str):
            return
        tool = str(kind.get("tool") or "")
        task.retrying, task.writing_since = None, None
        if tool in INTERNAL_TOOLS:
            return
        call = self.calls.get(call_id) or {}
        step = _Step(
            call_id,
            tool,
            str(kind.get("summary") or tool),
            kind.get("effects"),
            ts,
            call.get("arguments"),
        )
        step.path = self._relative(step.path)
        step.flags = _reach(kind.get("effects"), kind.get("classification"))
        task.add_step(step)
        if tool == SUBAGENT_TOOL:
            arguments = step.arguments
            words = subagent_name(arguments)
            helper = _Helper(call_id, words, ts)
            helper.task_words = {
                " ".join(str(value).split()).casefold()[:80]
                for value in (
                    words,
                    arguments.get("description"),
                    arguments.get("prompt"),
                    arguments.get("profile"),
                )
                if value
            }
            task.helpers[call_id] = helper

    def _on_tool_output_delta(self, kind, ts, seq):
        task = self._running()
        step = task.steps.get(str(kind.get("call_id"))) if task else None
        if step is not None and isinstance(kind.get("chunk"), str):
            chunk = kind["chunk"]
            step.output = (step.output + chunk)[-16_384:]
            step.last_output = ts
            if chunk and len(task.outputs) < 20_000:
                lines = chunk.count("\n") + (0 if chunk.endswith("\n") else 1)
                task.outputs.append((ts, lines))

    def _on_tool_finished(self, kind, ts, seq):
        task = self._running()
        result = kind.get("result") if isinstance(kind.get("result"), dict) else {}
        step = task.steps.get(str(result.get("call_id"))) if task else None
        if task is not None:
            task.idle_since = ts
        if step is None:
            return
        step.ended = ts
        task.running_steps.pop(step.id, None)
        error = result.get("error") if isinstance(result.get("error"), dict) else {}
        step.stopped = error.get("code") == "cancelled"
        code = result.get("exit_code")
        step.exit_code = code if type(code) is int else None
        step.failed = not step.stopped and (
            result.get("status") != "success" or bool(error) or bool(step.exit_code)
        )
        if not step.output and isinstance(result.get("output"), str) and step.kind == "run":
            step.output = result["output"][-16_384:]
        helper = task.helpers.get(step.id)
        if helper is not None:
            helper.ended, helper.failed = ts, step.failed
        if step.command and not step.stopped:
            self.runs.append((step.key, ts - step.started, step.failed))
        if not step.failed and not step.stopped:
            # How often the task touched each file: read, found in a search, edited.
            found = []
            if step.tool == "read" and step.path:
                found = [step.path]
            elif step.tool == "grep" and isinstance(result.get("output"), str):
                found = [self._relative(path) for path in _HITS.findall(result["output"])]
            for path in dict.fromkeys(found):
                count = task.reads.setdefault(path, [0, ts])
                count[0], count[1] = count[0] + 1, ts
            if step.kind == "edit" and step.path:
                task.edits[step.path] = task.edits.get(step.path, 0) + 1
        if step.kind == "edit" and not step.failed and not step.stopped:
            changed = result.get("changed_paths")
            absolute = changed[0] if isinstance(changed, list) and changed else step.path
            row = self.files.get(absolute)
            if row is None:
                self.files[absolute] = [
                    step.path,
                    step.added,
                    step.removed,
                    "new" if step.new_file else "edited",
                    ts,
                ]
            else:
                row[1] += step.added
                row[2] += step.removed
                row[4] = ts
            self.restored.discard(absolute)

    def _on_tool_call_rejected(self, kind, ts, seq):
        task = self._running()
        call_id = str(kind.get("call_id") or "")
        if task is None or not call_id:
            return
        error = kind.get("error") if isinstance(kind.get("error"), dict) else {}
        validation = validation_reason(error.get("code"))
        receipt = ("validation", seq) if validation else None
        asked = any(question.call_id == call_id for question in task.questions.values())
        if call_id in task.steps or asked or error.get("code") == "cancelled":
            if receipt:
                task.order.append(receipt)
            return  # the person's no is the question's line; a stop is the task's
        call = self.calls.get(call_id) or {}
        step = _Step(
            call_id,
            str(call.get("name") or ""),
            str(call.get("name") or ""),
            (),
            ts,
            call.get("arguments"),
        )
        step.ended, step.refused = ts, True
        step.seq = seq
        task.add_step(step, order_entry=receipt)
        task.idle_since = ts

    def _on_approval_requested(self, kind, ts, seq):
        task = self._running()
        request = kind.get("request") if isinstance(kind.get("request"), dict) else {}
        action = request.get("action") if isinstance(request.get("action"), dict) else {}
        if task is None or not isinstance(request.get("id"), str):
            return
        question = _Question(request["id"], action, ts)
        question.step.path = self._relative(question.step.path)
        question.flags = _reach(action.get("effects"), request.get("classification"))
        task.questions[question.id] = question
        task.order.append(("question", question.id))
        task.retrying, task.writing_since = None, None

    def _on_approval_resolved(self, kind, ts, seq):
        task = self._running()
        question = task.questions.get(str(kind.get("request_id"))) if task else None
        if question is None:
            return
        response = kind.get("response") if isinstance(kind.get("response"), dict) else {}
        if response.get("decision") == "approve":
            question.answer = "session" if response.get("scope") == "session" else "yes"
        else:
            question.answer = "no"
        question.resolved = ts
        task.idle_since = ts
        self.answers.append((question.step.key, question.answer, ts, task.seq, task.started))

    def _on_approval_closed(self, kind, ts, seq):
        task = self._running()
        question = task.questions.get(str(kind.get("request_id"))) if task else None
        if question is not None and question.resolved is None:
            question.answer, question.resolved = "closed", ts
            task.idle_since = ts

    def _on_helper_activity(self, kind, ts, seq):
        task = self._running()
        if task is None or not isinstance(kind.get("text"), str) or "request_number" in kind:
            return
        if "parent_call_id" in kind:
            helper = task.helpers.get(str(kind["parent_call_id"]))
        else:
            # Earlier helpers reported activity without their parent call.
            helper = next((h for h in reversed(task.helpers.values()) if h.ended is None), None)
        if helper is None or helper.ended is not None:
            return
        text = " ".join(kind["text"].split())
        said = text.casefold()[:80]
        if said not in helper.task_words and not any(
            said.endswith(": " + words) for words in helper.task_words
        ):
            helper.activity = text[:120]

    def _on_helper_tool_finished(self, kind, ts, seq):
        task = self._running()
        helper = task.helpers.get(str(kind.get("parent_call_id"))) if task else None
        if helper is not None:
            helper.steps += 1

    def _on_helper_finished(self, kind, ts, seq):
        task = self._running()
        helper = task.helpers.get(str(kind.get("call_id"))) if task else None
        if helper is not None:
            steps = kind.get("steps")
            if isinstance(steps, list):
                helper.steps = max(helper.steps, len(steps))
            helper.ended = helper.ended or ts

    def _on_files_restored(self, kind, ts, seq):
        files = kind.get("files")
        for path in files if isinstance(files, list) else []:
            if isinstance(path, str):
                self.restored.add(path)

    def _on_turn_ended(self, kind, ts, seq):
        task = self._running()
        if task is not None:
            self._on_learned_end(task, ts, str(kind.get("stop") or "completed"))
            task.ended, task.stop = ts, str(kind.get("stop") or "completed")
            last_step = max((step.started for step in task.steps.values()), default=None)
            if task.stop == "completed" and task.turns:
                turn = task.turns[-1]
                if last_step is None or turn[0] >= last_step:
                    turn[2] = (*turn[2], "reply")
            for step in task.running_steps.values():
                step.ended, step.stopped = ts, True
            task.running_steps.clear()
            for question in task.questions.values():
                if question.resolved is None:
                    question.answer, question.resolved = "closed", ts
            for helper in task.helpers.values():
                helper.ended = helper.ended or ts

    # -------------------------------------------------------------- the line ahead

    def _learn(self, name, kind: dict, ts: int, idle: int | None, seq: int = 0) -> None:
        """What an event teaches the line ahead: the history tables (from the live
        session, as from saved ones), the task's outcomes, the promises and the scores;
        and what the signs and chapters read beyond the panel's own records."""
        from .activity_ahead import _outcome

        if name in {"session_started", "mode_changed"}:
            mode = kind.get("mode") if name == "session_started" else kind.get("to")
            self.mode_key = mode if isinstance(mode, str) else self.mode_key
        if name == "hold_rules_changed" and isinstance(kind.get("rules"), list):
            self.rules = [rule for rule in kind["rules"] if isinstance(rule, dict)]
            return
        task = self._running()
        if task is None:
            return
        if name == "user_message":
            self._expect(task, ts)
            self._promise(task, ts)
        elif name in {"task_held", "task_resumed", "user_note", "user_steering"}:
            self._hold(task, name, kind, ts, seq)
        elif name == "assistant_message" and idle is not None and ts >= idle:
            retried = any(idle <= retry[0] <= ts for retry in task.retries)
            task.turns.append([idle, ts, ("retry",) if retried else (), seq])
        elif name == "checkpoint_saved" and isinstance(kind.get("call_id"), str):
            files = kind.get("files") if isinstance(kind.get("files"), list) else []
            first = files[0] if files and isinstance(files[0], dict) else {}
            before = first.get("before") if isinstance(first.get("before"), str) else ""
            saved = (kind.get("workspace") is not None) if "workspace" in kind else None
            task.saved[kind["call_id"]] = (before, saved)
        elif name == "plan_updated":
            task.plan_edit_since = False
            done = sum(item.status == "done" for item in task.plan)
            task.others.append((ts, ("plan_done",) if done > task.plan_done_seen else (), seq))
            task.plan_done_seen = max(task.plan_done_seen, done)
        elif name == "tool_started":
            step = task.steps.get(str(kind.get("call_id")))
            if step is None:
                return
            classification = kind.get("classification")
            if isinstance(classification, dict) and isinstance(classification.get("label"), str):
                step.label = classification["label"]
            step.tdd, step.seq = self.mode_key == "tdd", seq
            subject = step.command or step.path
            if task.promise_after and task.promise_after == step.id:
                task.promise_after = ""
                self._promise(task, ts)
            if task.expected is not None:
                expected = task.expected
                self.guesses.check(
                    expected.kind == step.kind
                    and (not expected.subject or expected.subject == subject)
                )
                task.expected = None
            task.after_no = False
            if step.kind == "edit":
                task.plan_edit_since = True
            if step.told is not None and task.edit_pending:
                task.edits_then_test += 1
                task.edit_pending = False
        elif name == "tool_finished":
            task.calls_run += 1  # as the hold gate counts steps
            result = kind.get("result") if isinstance(kind.get("result"), dict) else {}
            step = task.steps.get(str(result.get("call_id")))
            observed = result.get("observed") if isinstance(result.get("observed"), list) else []
            if step is not None:
                hashes = {
                    item.get("path"): item.get("sha256")
                    for item in observed
                    if isinstance(item, dict)
                }
                after = hashes.get(step.absolute) or (
                    next(iter(hashes.values())) if len(hashes) == 1 else ""
                )
                step.after = after if isinstance(after, str) else ""
            if step is None or step.stopped or step.ended is None:
                return
            subject = step.command or step.path
            task.outcome = _outcome(step.kind, subject, step.tells, step.failed)
            if step.kind == "edit" and not step.failed:
                task.edit_count += 1
                task.edit_pending = True
                task.last_edited = step.path
                task.test_passed_after_edit = False
            if step.told is not None:
                task.last_test, task.last_test_told = step.command, step.tells
            if step.tells:
                task.last_test_failed = step.failed
                task.test_passed_after_edit = not step.failed and not task.edit_pending
                touched = set(task.reads) | set(task.edits)
                named = _NAMED.findall(step.output) if step.failed else []
                task.failing_paths = tuple(dict.fromkeys(path for path in named if path in touched))
            self._expect(task, ts)
        elif name == "approval_requested":
            request = kind.get("request") if isinstance(kind.get("request"), dict) else {}
            question = task.questions.get(str(request.get("id")))
            if question is not None:
                question.seq = seq
            self._need(task, ts)
        elif name == "approval_resolved":
            question = task.questions.get(str(kind.get("request_id")))
            if question is None:
                return
            if question.answer == "session":
                self.session_yes.add(question.step.key)
            task.after_no = question.answer == "no"
            if task.after_no:
                # As the rows have it: after a yes, the asked step follows what came
                # before its question; after a no, the answer is the last outcome.
                task.outcome = ("answer", question.step.command or question.step.path)
            task.turn_at = ts
            yes = question.answer in {"yes", "session"}
            # After a yes the promise is made as the step asked about starts (it runs
            # first); after a no, at once.
            task.promise_after = question.call_id if yes else ""
            if not yes:
                self._promise(task, ts)
            # After a yes the step asked about comes next; after a no, nothing is said.
            step = question.step
            task.expected = (
                Forecast(step.kind, step.command or step.path)
                if question.answer in {"yes", "session"}
                else None
            )

    def _on_learned_end(self, task: _Task, ts: int, stop: str) -> None:
        if stop == "cancelled":
            task.promise = None  # stopped by you: your own turn, not a need
            return
        self._need(task, ts)

    def _hold(self, task: _Task, name: str, kind: dict, ts: int, seq: int) -> None:
        """A hold and its end (core/holds.py), and your notes: a hold by a rule, a fence or
        a budget is a need; your own hold is not; going on and a note are your turns."""
        if name == "task_held":
            by = str(kind.get("by") or "you")
            rule = str(kind.get("rule") or "")
            task.hold = Hold(
                "held", by, rule, str(kind.get("next") or ""), ts, seq if seq > 0 else None
            )
            task.hold_why = " ".join(str(kind.get("why") or "").split())
            task.held_since = ts
            if rule:
                self.rule_fired[rule] = ts
            if by == "you":
                task.promise = None
            else:
                self._need(task, ts)
            return
        if name == "task_resumed":
            if task.held_since is not None:
                task.held_ms += ts - task.held_since
                task.held_since = None
            held = task.hold
            task.hold = (
                Hold(
                    "stepping", held.by, held.rule_id, held.next_step, ts, seq if seq > 0 else None
                )
                if kind.get("how") == "one_step" and held is not None
                else None
            )
        elif name == "user_steering" and (kind.get("by") != "user" or "team" in kind):
            return
        task.turn_at = ts
        if task.promise is None:
            self._promise(task, ts)

    def _need(self, task: _Task, ts: int) -> None:
        """Something needs you: the promise made at your last turn is kept when nothing
        needed you before its low end."""
        if task.promise is not None:
            self.promises.check(ts >= task.promise[0])
            task.promise = None

    def _promise(self, task: _Task, ts: int) -> None:
        """The first range shown after your turn is a promise."""
        you = self._ahead(task, ts).you
        task.promise = (
            (ts + you.low_ms, ts + you.high_ms)
            if you.low_ms is not None and you.high_ms is not None
            else None
        )

    def _expect(self, task: _Task, ts: int) -> None:
        """The step the line expects next, scored when the next step starts."""
        task.expected = self._ahead(task, ts).next_step

    def _state(self, task: _Task, now: int, *, keep_an_eye: bool = False):
        from .activity_ahead import Asked, Running, State

        start = task.started
        running = tuple(
            Running(
                step.key,
                step.kind,
                step.command or step.path,
                step.started - start,
                step.told is not None and step.told.passed,
            )
            for step in sorted(task.running_steps.values(), key=lambda s: (s.started, s.position))
            if step.tool != "background"
        )
        waiting = [question for question in task.questions.values() if question.resolved is None]
        asked = None
        if waiting:
            step = waiting[-1].step
            subject = step.command or step.path
            told = step.told is not None and step.told.passed
            asked = Asked(step.key, step.kind, subject, told)
        plan_item = (
            ""
            if task.plan_edit_since
            else next((item.text for item in task.plan if item.status == "in_progress"), "")
        )
        return State(
            now_ms=now - start,
            permission=self.permission,
            model=self.model_name,
            running=running,
            asked=asked,
            last=task.outcome,
            last_test=task.last_test,
            last_test_failed=task.last_test_failed,
            last_test_told=task.last_test_told,
            test_passed_after_edit=task.test_passed_after_edit,
            plan_open=any(item.status != "done" for item in task.plan),
            plan_item=plan_item,
            last_edited=task.last_edited,
            failing_paths=task.failing_paths,
            read_paths=tuple(task.reads) if plan_item else (),
            edits=task.edit_count,
            edits_then_test=task.edits_then_test,
            session_yes=tuple(self.session_yes),
            held=task.hold is not None and task.hold.state == "held",
            held_by=task.hold.by if task.hold is not None else "you",
            after_no=task.after_no,
            guesses_poor=self.guesses.poor,
            keep_an_eye=keep_an_eye,
            since_turn_ms=max(0, now - task.turn_at),
            promise_high_at=task.promise[1] if task.promise else None,
            now_abs=now,
            widen=self.promises.widen,
        )

    def _ahead(self, task: _Task, now: int, *, keep_an_eye: bool = False):
        from .activity_ahead import ahead

        waiting = [question for question in task.questions.values() if question.resolved is None]
        result = ahead(
            self._state(task, now, keep_an_eye=keep_an_eye),
            self.tables,
            self._scores(),
            question=bool(waiting),
            done=task.ended is not None,
        )
        if task.ended is not None:
            since = task.ended
        elif task.hold is not None and task.hold.state == "held":
            since = task.hold.since_ms
        else:
            since = waiting[-1].asked if waiting else task.turn_at
        return replace(result, you=replace(result.you, since_ms=since))

    def _scores(self) -> Scores:
        return Scores(
            self.promises.right,
            self.promises.checked,
            self.promises.marks,
            self.guesses.right,
            self.guesses.checked,
        )

    def step_facts(self, task: _Task, end: int) -> tuple[StepFact, ...]:
        """The task as signs.StepFact records, oldest first, for the signs, the reach,
        the chapters, the board and "Still open": its steps, its model turns (think),
        its questions (you) and its plan updates (other). Times since the task began."""
        start = task.started
        entries: list[tuple[int, int, StepFact]] = []
        for index, (begun, ended, flags, seq) in enumerate(task.turns):
            entries.append(
                (
                    begun,
                    seq,
                    StepFact(
                        f"turn:{index}",
                        "think",
                        source_seq=seq,
                        start_ms=begun - start,
                        end_ms=ended - start,
                        flags=flags,
                    ),
                )
            )
        for question in task.questions.values():
            step = question.step
            entries.append(
                (
                    question.asked,
                    question.seq,
                    StepFact(
                        question.id,
                        "you",
                        source_seq=question.seq,
                        key=" ".join(step.key),
                        # StepFact's contract: no tool for a question (else the rules
                        # would read it as a command that ran).
                        subject=step.command or step.path,
                        start_ms=question.asked - start,
                        end_ms=None if question.resolved is None else question.resolved - start,
                        state="running" if question.resolved is None else "done",
                        effects=step.effects,
                        asked=True,
                        answer=question.answer
                        if question.answer in {"yes", "session", "no"}
                        else "",
                    ),
                )
            )
        for index, (when, flags, seq) in enumerate(task.others):
            entries.append(
                (
                    when,
                    seq,
                    StepFact(
                        f"plan:{index}",
                        "other",
                        source_seq=seq,
                        tool="update_plan",
                        start_ms=when - start,
                        end_ms=when - start,
                        flags=flags,
                    ),
                )
            )
        asked = {question.call_id: question for question in task.questions.values()}
        for step in task.steps.values():
            entries.append((step.started, step.seq, self._fact(task, step, asked.get(step.id))))
        entries.sort(key=lambda entry: (entry[0], entry[1]))
        return tuple(entry[2] for entry in entries)

    def _fact(self, task: _Task, step: _Step, question: _Question | None) -> StepFact:
        subject = step.command or step.path
        told = step.told
        flags = set(step.flags)
        if step.label in {"safe", "unknown"}:
            flags.add(step.label)
        if "background" in step.effects or step.tool == "background":
            flags.add("background")
        if step.tool == SUBAGENT_TOOL:
            flags.add("helper")
        if step.tdd:
            flags.add("tdd")
        if step.kind == "edit" and _test_file(step.path):
            flags.add("test_file")
        if step.command:
            words = step.command.split()
            if words[:1] == ["git"] and len(words) > 1 and words[1] in GIT_HISTORY:
                flags.add("history")
            if step.label != "safe":
                flags.add("runs_code")
        failed_input = step.refused and step.seq in task.timeline.failed_rejections
        state = (
            "running"
            if step.ended is None
            else "refused"
            if step.refused and not failed_input
            else "failed"
            if step.failed or step.stopped or failed_input
            else "done"
        )
        before, saved = task.saved.get(step.id, ("", None))
        if step.kind == "edit" and step.id in task.saved:
            # Saved before; undone only to a known state after.
            can_undo = True if step.ended is None or step.failed else bool(step.after)
        else:
            can_undo = saved
        return StepFact(
            id=step.id,
            source_seq=step.seq,
            kind=step.kind if step.kind in {"read", "edit", "run"} else "other",
            key=" ".join(step.key),
            tool=step.tool,
            subject=subject,
            start_ms=step.started - task.started,
            end_ms=None if step.ended is None else step.ended - task.started,
            state=state,
            exit_code=step.exit_code,
            is_test=told is not None,
            pass_told=told is None or told.passed,
            fail_told=told is None or told.failed,
            added=step.added,
            removed=step.removed,
            new_file=step.new_file,
            effects=step.effects,
            flags=tuple(flag for flag in STEP_FLAGS if flag in flags),
            asked=question is not None,
            answer=question.answer
            if question and question.answer in {"yes", "session", "no"}
            else "",
            before=before,
            after=step.after,
            can_undo=can_undo,
        )

    def _relative(self, path: str) -> str:
        """A path as the conversation shows it: relative to the folder when inside it."""
        if path and self.workspace and path.startswith(self.workspace + "/"):
            return path[len(self.workspace) + 1 :]
        return path

    def _row(self, task: _Task, now: int) -> TaskRow:
        """A task the session has left behind, in one row."""
        end = task.ended if task.ended is not None else now
        edits = [
            step
            for step in task.steps.values()
            if step.kind == "edit"
            and step.ended is not None
            and not step.failed
            and not step.stopped
        ]
        if task.ended is None or task.stop not in {"completed", *FAILED_STOPS}:
            outcome = "stopped"
        elif task.stop in FAILED_STOPS or self._last_command(task) == LAST_FAILED:
            outcome = "failed"
        else:
            outcome = "done"
        return TaskRow(
            task.title,
            end - task.started,
            len({step.path for step in edits}),
            sum(step.added for step in edits),
            sum(step.removed for step in edits),
            outcome,
            len(task.steps),
            timeline=task.timeline.snapshot(),
            followups=task.timeline.followups(),
        )

    def _running(self) -> _Task | None:
        task = self.task
        return task if task is not None and task.ended is None else None

    # -------------------------------------------------------------- SPEC-2 stubs

    def at(self, ts_ms: int) -> Activity:
        """Replay: the snapshot as it was at ``ts_ms``, from the events up to then (phase
        3 keeps keyframes). Phase 0: the snapshot of the present state at ``ts_ms``."""
        return self.snapshot(ts_ms)

    def history(self, rows) -> None:
        """The folder's earlier tasks (activity_history.py's rows: step, model, end and
        stretch dicts, oldest first), for usual times and forecasts."""
        from .activity_ahead import Tables

        self.history_rows = tuple(rows) if isinstance(rows, (list, tuple)) else ()
        self.tables = Tables()  # the saved rows first, then this session's, oldest first
        for row in (*self.history_rows, *self.live_rows):
            self.tables.add(row)

    def watch(self, rule: dict) -> str:
        """Watch for something and tell when it happens; returns the watch's id ("" when
        refused). ``rule``: {id, kind: "watch", subject, action: "tell", value}, the id
        given when none is passed. A watch never holds, so the model judges it from the
        events it receives: a file read or changed (subject a path; value None, "read"
        or "changed"), a command that "passes", "fails" or "ends" (subject the command),
        a subagent or background command that "ends" (its name or command; one time), a
        step "past_usual" (subject a command, "" for any). Watches last for the session
        and fire again for each later event, except the one-time ones."""
        if not isinstance(rule, dict) or rule.get("kind", "watch") != "watch":
            return ""
        subject, value = rule.get("subject", ""), rule.get("value")
        if not isinstance(subject, str) or value not in WATCH_VALUES:
            return ""
        subject = subject.strip()
        if not subject and value != "past_usual":
            return ""
        ident = rule.get("id")
        if ident is None:
            if any(
                w.on and not w.spent and (w.subject, w.value) == (subject, value)
                for w in self.watches.values()
            ):
                return ""
            # Never recycle an ID that a pending removal may still reference.
            taken = set(self.watches) | {
                rule.get("id") for rule in self.rules if isinstance(rule.get("id"), str)
            }
            while f"w{self._next_watch}" in taken:
                self._next_watch += 1
            ident = f"w{self._next_watch}"
            self._next_watch += 1
        if not isinstance(ident, str) or not ident.strip() or len(ident) > 64:
            return ""
        if ident in self.watches:
            return ""
        self.watches[ident] = _Watch(ident, subject, value, rule.get("on") is not False, self.now)
        return ident

    def unwatch(self, watch_id: str) -> bool:
        """Stop a watch; whether there was one."""
        return self.watches.pop(watch_id, None) is not None

    def _judge(self, ts: int) -> None:
        """The watches against what ended at ``ts``: steps (a file read or changed, a
        command's end) and subagents."""
        task = self.task
        if task is None or not self.watches:
            return
        for step in task.steps.values():
            if step.ended != ts or step.refused:
                continue
            subject = step.command or step.path
            if step.kind in {"read", "edit"} and not (step.failed or step.stopped) and step.path:
                value, words = (
                    ("read", f"{name_of(step.path)} was read")
                    if step.kind == "read"
                    else ("changed", f"{name_of(step.path)} changed")
                )
                for watch in self._watching({None, value}):
                    if watch.subject in {step.path, step.absolute}:
                        self._fire(watch, step.id, ts, words)
            # The background tool receipt only says that the job was launched.
            if step.command and step.tool != "background":
                outcome = "ends" if step.stopped else "fails" if step.failed else "passes"
                said = {"ends": "ended", "fails": "failed", "passes": "passed"}
                for watch in self._watching({"ends", outcome}):
                    if _same_command(watch.subject, step):
                        self._fire(watch, step.id, ts, f"{subject} {said[watch.value]}")
        for helper in task.helpers.values():
            if helper.ended == ts:
                self._ended(("helper", helper.id), helper.name, ts, f"{helper.name} finished")

    def _ended(self, key: tuple, name: str, ts: int, words: str = "") -> None:
        """A subagent or background command ended: its "ends" watches tell, one time."""
        for watch in self._watching({"ends"}):
            if " ".join(watch.subject.split()) == " ".join(name.split()):
                self._fire(watch, key, ts, words or f"{name} ended", once=True)

    def _judge_time(self, now: int) -> None:
        """A running command past its usual (the keep-an-eye bound) tells at that moment."""
        task = self.task
        if task is None or task.ended is not None or not self.watches:
            return
        from .activity_ahead import Running, keep_an_eye_after, usual_of

        watches = list(self._watching({"past_usual"}))
        for step in task.steps.values() if watches else ():
            if step.ended is not None or not step.command:
                continue
            usual = usual_of(self.tables, Running(step.key, step.kind, step.command, 0))
            bound = keep_an_eye_after(usual)
            if bound is None or now - step.started < bound:
                continue
            for watch in watches:
                late = step.started + bound >= watch.since
                if late and (not watch.subject or _same_command(watch.subject, step)):
                    words = f"{step.command} runs longer than usual"
                    self._fire(watch, step.id, step.started + bound, words)

    def _watching(self, values: set):
        return (
            watch
            for watch in self.watches.values()
            if watch.on and not watch.spent and watch.value in values
        )

    def _fire(self, watch: _Watch, key, ts: int, words: str, *, once: bool = False) -> None:
        if key in watch.done:
            return
        watch.done.add(key)
        watch.fired_ms, watch.spent = ts, once
        self.fires.append((ts, words))

    def _judge_limits(self, now_ms: int) -> None:
        """A saved notification is evaluated once per task, without holding the gate."""
        task = self._running()
        if task is None:
            return
        for rule in self.rules:
            if rule.get("action") != "tell" or rule.get("on") is False:
                continue
            ident, value = rule.get("id"), rule.get("value")
            kind = BUDGET_KINDS.get(rule.get("kind"))
            if (
                not isinstance(ident, str)
                or ident in task.notified_limits
                or kind not in ("steps", "time", "calls", "context")
                or type(value) is not int
            ):
                continue
            if self._used(task, kind, now_ms) >= value:
                task.notified_limits.add(ident)
                self.rule_fired[ident] = now_ms
                self.fires.append((now_ms, "Reached " + rule_words(rule)))

    def _told(self, now_ms: int) -> str:
        if self.rules:
            self._judge_limits(now_ms)
        return next(
            (words for ts, words in reversed(self.fires) if ts <= now_ms < ts + TOLD_MS), ""
        )

    def _watch_rules(self) -> tuple[Rule, ...]:
        return tuple(
            Rule(
                watch.id,
                "watch",
                watch.subject,
                "tell",
                None,
                rule_words({"kind": "watch", "subject": watch.subject, "value": watch.value}),
                watch.on and not watch.spent,
                watch.fired_ms,
            )
            for watch in self.watches.values()
        )

    # -------------------------------------------------------------- output

    def snapshot(self, now_ms: int) -> Activity:
        """The full public activity, including preceding runs on each folded command row."""
        return self._snapshot(now_ms, command_histories=True)

    def snapshot_for_terminal(self, now_ms: int) -> Activity:
        """The terminal reads each command's history from the chronological timeline."""
        return self._snapshot(now_ms, command_histories=False)

    def _snapshot(self, now_ms: int, *, command_histories: bool) -> Activity:
        now_ms = now_ms if type(now_ms) is int else self.now
        self._judge_time(now_ms)
        task = self.task
        footer = Footer(
            self.mode,
            self.permissions,
            self._percent(),
            task.model_calls if task else 0,
            self.model_name,
            self.context_tokens,
            self.context_window,
        )
        changes = self._changes(task)
        if task is None:
            return Activity(
                title="",
                task_started_ms=None,
                task_ended_ms=None,
                elapsed_ms=0,
                tape=tuple(
                    TapeCell("none", "", index * FIRST_CELL_MS, None) for index in range(CELLS)
                ),
                cell_ms=FIRST_CELL_MS,
                head=None,
                now=Now("idle", "Ready for a task", (), None),
                away=None,
                plan=(),
                plan_done=0,
                changes=changes,
                steps=(),
                footer=footer,
                time_split=None,
                background=self.job_rows,
                earlier=tuple(self.earlier),
                scores=self._scores(),
                rules=self._rules(),
                reach=Reach(fence=self._fence()),
                told=self._told(now_ms),
            )
        end = task.ended if task.ended is not None else max(now_ms, task.started)
        elapsed = end - task.started
        questions_by_call: dict[str, list[_Question]] = {}
        for question in task.questions.values():
            questions_by_call.setdefault(question.call_id, []).append(question)
        previous_runs = self._previous_runs(task, summaries=command_histories)

        # The list, the Now line and the tape all ask for the same display row.
        @cache
        def step_line(step):
            return self._step_line(
                task, step, end, questions_by_call.get(step.id, ()), previous_runs.get(step.id)
            )

        rows = self._lines(task, end, step_line)
        last_key = self.last_key if self.last_key is not None else task.started
        fresh = [last > last_key for _line, last in rows]
        unseen = sum(fresh)
        away = None
        if now_ms - last_key >= AWAY_MS and (unseen or (task.ended or 0) > last_key):
            away = Away(last_key, self._away(task, last_key, unseen, previous_runs))
        steps = tuple(
            replace(line, new=bool(away) and new)
            for (line, _last), new in zip(rows, fresh, strict=True)
        )
        facts = self.step_facts(task, end)
        chapter_facts = facts
        if task.timeline.failed_rejections:
            # A later attempt with the same call ID replaces the step in task.steps.
            # Keep its earlier validation receipts available in their own chapter.
            recorded = {fact.source_seq for fact in facts}
            missing = [
                StepFact(
                    f"validation:{seq}",
                    "other",
                    start_ms=row.at_ms,
                    end_ms=row.at_ms,
                    source_seq=seq,
                )
                for seq, row in task.timeline.failed_rejections.items()
                if seq not in recorded
            ]
            if missing:
                chapter_facts = tuple(
                    sorted((*facts, *missing), key=lambda f: (f.start_ms, f.source_seq or 0))
                )
        sign = signs.sign_of(facts)
        now = self._now(task, end, sign, step_line)
        tape, cell, head = self._tape(task, end, elapsed, step_line)
        ahead = self._ahead(task, end, keep_an_eye=now.level == "keep_an_eye")
        jobs = tuple(job.command for job in self.job_rows if job.state == "running")
        return Activity(
            title=task.title,
            task_started_ms=task.started,
            task_ended_ms=task.ended,
            elapsed_ms=elapsed,
            tape=tape,
            cell_ms=cell,
            head=head,
            now=now,
            away=away,
            plan=tuple(task.plan),
            plan_done=sum(item.status == "done" for item in task.plan),
            changes=changes,
            steps=steps,
            footer=footer,
            time_split=task.time_split,
            # Step lines and fired watches new since your last key.
            unseen=unseen
            + sum(last_key < ts <= now_ms and ts >= task.started for ts, _words in self.fires),
            needs_you=now.level == "needs_you",
            subagents=self._helpers(task, now_ms),
            background=self.job_rows,
            longest_ms=max((line.duration_ms or 0 for line in steps), default=0),
            earlier=tuple(self.earlier),
            line=ahead.line,
            you=ahead.you,
            usual=ahead.usual,
            sign=sign,
            reach=signs.reach_summary(
                facts,
                fence=self._fence(),
                permission=self.permission,
                workspace=self.workspace,
                session_yes=task.session_yes_before,
            ),
            chapters=activity_chapters.chapters(chapter_facts, now_ms=elapsed),
            board=activity_chapters.board(facts, done=task.ended is not None),
            still_open=activity_chapters.still_open(facts, jobs=jobs),
            rules=self._rules(),
            hold=task.hold if task.ended is None else None,
            told=self._told(now_ms),
            budgets=self._budgets(task, end),
            scores=self._scores(),
            step_count=task.timeline.tool_calls,
            timeline=task.timeline.snapshot(),
            followups=task.timeline.followups(),
        )

    def _percent(self) -> int | None:
        if self.context_tokens is None or not self.context_window:
            return None
        return round(100 * self.context_tokens / self.context_window)

    # The step lines: each a sentence with its clock, and the time of its latest event
    # (for "new since your last key").

    def _lines(self, task: _Task, end: int, step_line) -> list[tuple[StepLine, int]]:
        rows: list[tuple[StepLine, int]] = []
        run: list[_Step] = []

        def flush():
            if run:
                rows.append(self._folded(task, list(run), end))
                run.clear()

        for kind, ref in task.order:
            if kind == "step":
                step = task.steps[ref]
                if step.tool in {"read", "grep", "list", "glob"} and not step.failed:
                    if run and run[-1].tool != step.tool:
                        flush()
                    run.append(step)
                    continue
                flush()
                rows.append(step_line(step))
            elif kind == "validation":
                rejected = task.timeline.failed_rejections.get(ref)
                if rejected:
                    flush()
                    rows.append((self._validation_line(rejected), task.started + rejected.at_ms))
            elif kind == "question":
                question = task.questions[ref]
                if question.answer in {"yes", "session"} and question.call_id in task.steps:
                    continue  # a yes is part of its step's line (_answered)
                flush()
                rows.append(self._question_line(task, question, end))
            else:
                flush()
                at, _attempt, _of, reason = task.retries[ref]
                detail = (reason,) if reason else ()
                line = StepLine(
                    at - task.started,
                    "think",
                    "The model tried again",
                    "",
                    "retry",
                    False,
                    (),
                    False,
                    detail,
                )
                rows.append((line, at))
        flush()
        return rows

    def _folded(self, task: _Task, steps: list[_Step], end: int) -> tuple[StepLine, int]:
        first, tool = steps[0], steps[0].tool
        count = len(steps)
        verb = step_words(tool)[0]
        if tool in {"grep", "glob"}:
            names = [quoted(step.arguments.get("pattern") or step.path) for step in steps]
            many = f"{verb} {count} times: " if tool == "grep" else f"{verb} "
        elif tool == "list":
            names = [step.path or "the folder" for step in steps]
            many = f"{verb} {count} folders: "
        else:
            names = [name_of(step.path) for step in steps]
            many = f"{verb} {count} files: "
        text = step_sentence(tool, names[0]) if count == 1 else many + ", ".join(names)
        last = max(max(step.started, step.ended or step.started) for step in steps)
        running = any(step.ended is None for step in steps)
        spent = _union([(step.started, step.ended or end) for step in steps])
        flags = _flags(*(step.flags for step in steps))
        detail = (("Running for " if running else "Took ") + took(spent), *_reach_words(flags))
        line = StepLine(
            first.started - task.started,
            "read",
            text,
            "",
            "",
            False,
            tuple(step.id for step in steps),
            running,
            detail,
            spent,
            flags,
        )
        return line, last

    @staticmethod
    def _previous_runs(task: _Task, *, summaries: bool) -> dict[str, _EarlierCommands]:
        """Build each command's preceding runs once, grouped by equal start times."""
        keys = {step.key for step in task.steps.values() if step.command}
        if not keys:
            return {}
        grouped: dict[tuple, list[_Step]] = {}
        for step in task.steps.values():
            if step.key in keys and not (
                step.refused and step.seq in task.timeline.failed_rejections
            ):
                grouped.setdefault(step.key, []).append(step)

        def run_summary(step):
            outcome = "stopped" if step.stopped else "failed ✗" if step.failed else "passed ✓"
            return f"{clock(step.started - task.started)} {outcome}"

        result = {}
        by_start = attrgetter("started")
        for matching in grouped.values():
            if len(matching) < 2:
                continue
            previous, last_recorded, history = [], None, ""
            for _, group in groupby(sorted(matching, key=by_start), key=by_start):
                current = list(group)
                if previous:
                    latest = previous[-1]
                    # The Away recap follows journal order among the earlier starts.
                    if last_recorded is None or latest.position > last_recorded.position:
                        last_recorded = latest
                    if summaries and latest.tool != "background":
                        runs = ", ".join(run_summary(step) for step in previous)
                        history = f"{history}, {runs}" if history else "Earlier runs: " + runs
                    past = _EarlierCommands(latest, last_recorded.failed, history)
                    for step in current:
                        result[step.id] = past
                previous = current
        return result

    @staticmethod
    def _validation_line(rejected: TimelineStep) -> StepLine:
        # A failed input check never entered the tool. Retain its public cause
        # and original code without assigning it an execution duration.
        return StepLine(
            rejected.at_ms,
            rejected.kind,
            rejected.text,
            rejected.right,
            rejected.mark,
            False,
            rejected.step_ids,
            False,
            rejected.detail,
            timeline_key=rejected.key,
        )

    def _step_line(
        self, task: _Task, step: _Step, end: int, questions, past: _EarlierCommands | None
    ) -> tuple[StepLine, int]:
        running = step.ended is None
        stop = step.ended if step.ended is not None else end
        right, mark = "", ""
        if step.refused:
            rejection = task.timeline.failed_rejections.get(step.seq)
            if rejection:
                return self._validation_line(rejection), step.started
            text = "Did not run " + (step.command or step.path or step.tool.replace("_", " "))
        elif step.kind == "edit":
            text = step_sentence(step.tool, name_of(step.path), running=running)
            right = counts(step.added, step.removed)
        elif step.tool == "background":
            text = step_sentence("background", step.command, running=running)
        elif step.command:
            earlier = past.latest if past else None
            again = " again" if earlier else ""
            text = step_sentence("shell", step.command, running=running) + again
            right = took(stop - step.started)
            if step.stopped:
                text += ": stopped"
            elif step.failed:
                text += ": failed ✗"
                mark = "failed"
            elif not running and earlier and earlier.failed:
                # Passed where the same command's run before it failed.
                text += f": passed ✓ (failed at {clock(earlier.started - task.started)})"
                mark = "passed"
        elif step.tool == SUBAGENT_TOOL:
            helper = task.helpers.get(step.id)
            name = helper.name if helper else subagent_name(step.arguments)
            text = step_sentence(SUBAGENT_TOOL, name, running=running)
            right = took(stop - step.started)
        else:
            text = _did(step) if not running else _doing(step)
        if step.failed and not step.command and not step.refused and not step.stopped:
            text += ": failed ✗"
            mark = "failed"
        answered = self._answered(questions)
        flags = _flags(step.flags, *(question.flags for question in questions))
        line = StepLine(
            step.started - task.started,
            step.kind,
            text,
            right,
            mark,
            False,
            (step.id,),
            running,
            self._tracking(step, end, answered, flags, past.summary if past else ""),
            stop - step.started,
            flags,
        )
        return line, max(step.started, step.ended or step.started, answered[1] if answered else 0)

    @staticmethod
    def _tracking(step: _Step, end: int, answered, flags, history: str) -> tuple[str, ...]:
        """What peek says about a step: its answer and how long it waited, how long it
        took, its exit code, the same command's earlier runs and its reach. Never what
        the conversation shows (output, diffs, files with counts)."""
        lines = [answered[0]] if answered else []
        stop = step.ended if step.ended is not None else end
        lines.append(
            ("Running for " if step.ended is None else "Took ") + took(stop - step.started)
        )
        if step.command and step.ended is not None and step.exit_code is not None:
            lines.append(f"Exit code {step.exit_code}")
        if history and step.command and step.tool != "background":
            lines.append(history)
        return (*lines, *_reach_words(flags))

    @staticmethod
    def _answered(questions) -> tuple[str, int] | None:
        """The yes this step waited for, in words, and when it was given."""
        for question in questions:
            if question.answer in {"yes", "session"}:
                scope = " for this session" if question.answer == "session" else ""
                waited = took(question.resolved - question.asked)
                return f"You said yes{scope} after {waited}", question.resolved
        return None

    def _question_line(self, task: _Task, question: _Question, end: int) -> tuple[StepLine, int]:
        mark, right = "", ""
        if question.resolved is None:
            text, right = question.asking, took(end - question.asked)
        elif question.answer == "yes":
            text = f"You said yes to {question.label}"
        elif question.answer == "session":
            text = f"You said yes to {question.label} for this session"
        elif question.answer == "no":
            text, mark = f"You said no to {question.label}", "refused"
        else:
            text = f"{question.asking}: not answered"
        line = StepLine(
            question.asked - task.started,
            "you",
            text,
            right,
            mark,
            False,
            (question.call_id,) if question.call_id else (),
            question.resolved is None,
            self._waited(question, end),
            (question.resolved or end) - question.asked,
            _flags(question.flags),
        )
        return line, question.resolved or question.asked

    @staticmethod
    def _waited(question: _Question, end: int) -> tuple[str, ...]:
        waited = took((question.resolved or end) - question.asked)
        if question.resolved is None:
            first = f"Waiting for your answer for {waited}"
        elif question.answer == "no":
            first = f"You said no after {waited}"
        else:
            first = f"Not answered after {waited}"
        return (first, *_reach_words(_flags(question.flags)))

    # The now block.

    def _held_now(self, task: _Task) -> Now:
        """The card while held (level "held"): your own hold says after what; a rule's
        says what waits and which rule."""
        from .activity_ahead import HELD_WORDS

        hold = task.hold
        if hold.by == "you":
            done = [step for step in task.steps.values() if step.ended is not None]
            lines = []
            if done:
                lines.append(f"Held after: {_did(max(done, key=lambda step: step.ended))}")
            if hold.next_step:
                lines.append(f"Next: {hold.next_step}")
            return Now("held", HELD_WORDS["you"], tuple(lines), hold.since_ms)
        lines = [f"Waits: {hold.next_step}"] if hold.next_step else []
        rule = next((rule for rule in self.rules if rule.get("id") == hold.rule_id), None)
        if rule is not None:
            lines.append(f"Rule: {rule_words(rule)}")
        elif task.hold_why:
            lines.append(task.hold_why)
        # Level "held", not needs_you: the tab, the status item and the bell say "held"
        # (terminal_beacon.py); the You row carries the amber "Look now".
        words = HELD_WORDS.get(hold.by, HELD_WORDS["rule"])
        return Now("held", words, tuple(lines), hold.since_ms)

    def _fence(self) -> str:
        """The narrowest enabled action boundary, excluding folder fences."""
        enabled = {
            str(rule.get("subject") or "").strip()
            for rule in self.rules
            if rule.get("kind") == "fence"
            and rule.get("on") is not False
            and rule.get("action", "hold") == "hold"
        }
        return next((name for name in signs.REACH_CLASSES if name in enabled), "")

    def _rules(self) -> tuple[Rule, ...]:
        """The runtime's rules (hold_rules_changed), then the model's own watches."""
        return self._gate_rules() + self._watch_rules()

    def _gate_rules(self) -> tuple[Rule, ...]:
        return tuple(
            Rule(
                str(rule.get("id") or ""),
                str(rule.get("kind") or ""),
                str(rule.get("subject") or ""),
                str(rule.get("action") or "hold"),
                rule.get("value") if type(rule.get("value")) is int else None,
                rule_words(rule),
                rule.get("on") is not False,
                self.rule_fired.get(str(rule.get("id") or "")),
            )
            for rule in self.rules
        )

    def _budgets(self, task: _Task, end: int) -> tuple[Budget, ...]:
        """Each budget rule that is on, against what the task used: agent time (no waits
        for you, no holds), steps, model calls, context %, untested code files."""
        rows = []
        for rule in self.rules:
            kind = BUDGET_KINDS.get(rule.get("kind"))
            value = rule.get("value")
            if kind is None or rule.get("on") is False or type(value) is not int:
                continue
            rows.append(Budget(kind, self._used(task, kind, end), value, str(rule.get("action"))))
        return tuple(rows)

    def _used(self, task: _Task, kind: str, end: int) -> int:
        if kind == "steps":
            return task.calls_run
        if kind == "calls":
            return task.model_calls
        if kind == "context":
            # Match Agent._gate: rounding can fire a notification a half percent early.
            if self.context_tokens is None or not self.context_window:
                return 0
            return 100 * self.context_tokens // self.context_window
        if kind == "untested":
            from .activity_chapters import DOC_SUFFIXES

            steps = task.steps.values()
            passed = [
                step.started
                for step in steps
                if step.told is not None and step.told.passed and step.ended is not None
                if not (step.failed or step.stopped)
            ]
            last_pass = max(passed, default=-1)
            return len(
                {
                    step.path
                    for step in steps
                    if step.kind == "edit" and step.path and step.started > last_pass
                    if not (step.failed or step.refused or step.path.lower().endswith(DOC_SUFFIXES))
                }
            )
        waits = sum(
            max(0, (question.resolved or end) - question.asked)
            for question in task.questions.values()
        )
        held = task.held_ms + (end - task.held_since if task.held_since is not None else 0)
        return max(0, end - task.started - waits - held)

    def _now(self, task: _Task, end: int, sign: Sign | None, step_line) -> Now:
        if task.ended is not None:
            time = "Time: " + (
                " · ".join(task.time_split.parts()) if task.time_split else "unavailable"
            )
            if task.stop == "completed":
                last = self._last_command(task)
                mark = "failed" if last == LAST_FAILED else ""
                duration = f" in {clock(end - task.started)}" if task.time_split else ""
                return Now(
                    "done",
                    f"Done{duration}{last}",
                    (time,),
                    task.ended,
                    mark,
                )
            return Now("stopped", _stopped(task.stop), (time,), task.ended)
        if task.hold is not None and task.hold.state == "held":
            return self._held_now(task)
        waiting = [question for question in task.questions.values() if question.resolved is None]
        if waiting:
            question = waiting[-1]
            # The approval box shows the action itself; the panel keeps its history.
            lines = []
            before = [answer for answer in self.answers if answer[0] == question.step.key]
            if before:
                _key, answer, at, seq, started = before[-1]
                when = f"at {clock(at - started)}" if seq == task.seq else "in an earlier task"
                said = {
                    "yes": "You said yes to this",
                    "session": "You said yes to this for this session",
                    "no": "You said no to this",
                }.get(answer)
                if said:
                    lines.append(f"{said} {when}")
            runs = [run for run in self.runs if run[0] == question.step.key]
            if runs:
                _key, ms, failed = runs[-1]
                lines.append(
                    f"Last run took {took(ms)} and " + ("failed ✗" if failed else "passed ✓")
                )
            return Now(
                "needs_you",
                "Needs you",
                tuple(lines) or (question.kind,),
                question.asked,
                approval_subject_only=not lines,
            )
        reasons = self._reasons(task, end, sign)
        if reasons:
            lines = tuple(text for text, _since in reasons) + ("Still working, nothing to answer.",)
            return Now("keep_an_eye", "Keep an eye", lines, reasons[0][1])
        running = sorted(
            (step for step in task.steps.values() if step.ended is None),
            key=lambda step: step.started,
        )
        if running:
            step = running[-1]
            lines = []
            if step.tool == SUBAGENT_TOOL:
                helper = task.helpers.get(step.id)
                if helper is not None and helper.activity:
                    lines.append("⎿ " + helper.activity)
            elif step.kind == "run":
                output = step.last_lines(1)
                if output:
                    lines.append("⎿ " + output[0])
            if len(running) > 1:
                lines.append(f"and {plural(len(running) - 1, 'more step')}")
            line, _last = step_line(step)
            return Now("working", line.text, tuple(lines), step.started)
        if task.writing_since is not None:
            return Now("working", "Writing the reply", (), task.writing_since)
        from .presentation import WAITING

        return Now("working", WAITING, (), task.idle_since)

    @staticmethod
    def _last_command(task: _Task) -> str:
        """The done headline's word on the task's last command: it failed, it now passes
        after failing, or the test run passed; nothing when no command ran."""
        commands = sorted(
            (
                step
                for step in task.steps.values()
                if step.command and step.tool != "background" and not step.stopped
            ),
            key=lambda step: step.started,
        )
        if not commands:
            return ""
        last = commands[-1]
        if last.failed:
            return LAST_FAILED
        if last.tells:
            return " · last test run passed"
        if any(step.key == last.key and step.failed for step in commands[:-1]):
            return " · the failed command now passes ✓"
        return ""

    def _reasons(
        self, task: _Task, end: int, sign: Sign | None = None
    ) -> list[tuple[str, int | None]]:
        """Why to keep an eye, each with the moment it began. Slipping and going in
        circles come from signs.sign_of (its first line)."""
        reasons: list[tuple[str, int | None]] = []
        ordered = sorted(task.steps.values(), key=lambda step: step.started)
        failed = [
            step
            for step in ordered
            if step.failed
            and not step.refused
            and step.ended is not None
            and not any(other.key == step.key and other.started > step.started for other in ordered)
        ]
        if failed:
            step = failed[-1]
            ago = clock(end - step.ended)
            if step.tells:
                text = f"The test run failed {ago} ago."
            elif step.command:
                text = f"{step.command} failed {ago} ago."
            elif step.kind == "edit":
                text = f"The edit of {name_of(step.path)} failed {ago} ago."
            else:
                text = f"A step failed {ago} ago."
            reasons.append((text, step.ended))
        if sign is not None and sign.lines:
            reasons.append((f"{sign.lines[0]}.", task.started + sign.since_ms))
        from .activity_ahead import Running, keep_an_eye_after, usual_of

        for step in ordered:
            if step.ended is not None or step.kind != "run" or not step.command:
                continue
            usual = usual_of(self.tables, Running(step.key, step.kind, step.command, 0))
            after = keep_an_eye_after(usual)
            if after is not None:
                # With 3+ runs before, past max(2 × slowest, slowest + 30 s).
                if end - step.started >= after:
                    reasons.append(
                        (
                            f"{step.command} has run for {clock(end - step.started)}, longer than usual.",
                            step.started,
                        )
                    )
                continue
            if end - step.started >= LONG_RUN_MS:
                reasons.append(
                    (f"{step.command} has run for {clock(end - step.started)}.", step.started)
                )
            if end - step.last_output >= SILENT_MS:
                reasons.append(
                    (
                        f"{step.command} has printed nothing for {clock(end - step.last_output)}.",
                        step.last_output,
                    )
                )
        if task.retrying is not None:
            at, attempt, of, _reason = task.retries[task.retrying]
            numbers = f" ({attempt} of {of})" if type(attempt) is int and type(of) is int else ""
            reasons.append((f"The model is trying again{numbers}.", at))
        percent = self._percent()
        if percent is not None and percent >= CONTEXT_EYE:
            reasons.append((f"{percent}% of the context is used.", None))
        return reasons

    def _away(self, task: _Task, since: int, unseen: int, previous_runs) -> str:
        """What happened since the last key, in a few words."""
        parts = []
        steps = [step for step in task.steps.values() if (step.ended or 0) > since]
        failed = [step for step in steps if step.command and step.failed]
        if len(failed) == 1:
            parts.append(f"{failed[0].command} failed ✗")
        elif failed:
            parts.append(f"{len(failed)} runs failed ✗")
        for step in steps:
            if step.command and not step.failed and not step.stopped:
                earlier = previous_runs.get(step.id)
                if earlier is not None and earlier.last_recorded_failed:
                    parts.append(f"{step.command} passed ✓")
        edited = {
            step.path
            for step in steps
            if step.kind == "edit" and not step.failed and not step.stopped
        }
        if edited:
            parts.append(plural(len(edited), "file") + " edited")
        asked = [question for question in task.questions.values() if question.asked > since]
        if asked:
            parts.append(plural(len(asked), "question"))
        if task.ended is not None and task.ended > since:
            parts.append("done" if task.stop == "completed" else "stopped")
        return " · ".join(parts) if parts else plural(unseen, "new step")

    # The tape and the time split.

    def _spans(self, task: _Task, end: int):
        """(start, end, kind, id) of each step and each question, since the task's start."""
        spans = []
        for step in task.steps.values():
            stop = step.ended if step.ended is not None else end
            spans.append((step.started - task.started, stop - task.started, step.kind, step.id))
        for question in task.questions.values():
            stop = question.resolved if question.resolved is not None else end
            spans.append(
                (question.asked - task.started, stop - task.started, "you", question.call_id)
            )
        return spans

    def _tape(self, task: _Task, end: int, elapsed: int, step_line):
        cell = FIRST_CELL_MS
        while elapsed > cell * CELLS:
            cell *= 2
        spans = self._spans(task, end)
        marks = []
        for step in task.steps.values():
            if step.ended is None or not step.command:
                continue
            line, _last = step_line(step)
            if line.mark:
                marks.append((step.ended - task.started, line.mark, step.id))
        # How much happened in each cell: steps started, questions asked, lines of output
        # (at the moment they came), edits made (at the moment they ended).
        weight: dict[int, int] = {}
        moments = [(step.started, 1) for step in task.steps.values()]
        moments += [(question.asked, 1) for question in task.questions.values()]
        moments += task.outputs
        for at, points in moments:
            index = (at - task.started) // cell
            weight[index] = weight.get(index, 0) + points
        for step in task.steps.values():
            if step.kind == "edit" and step.ended is not None and not step.failed:
                index = max(0, step.ended - task.started - 1) // cell
                weight[index] = weight.get(index, 0) + 1
        cells = []
        for index in range(CELLS):
            low, high = index * cell, min((index + 1) * cell, elapsed)
            if low >= elapsed:
                cells.append(TapeCell("none", "", low, None))
                continue
            # The most important thing that happened in the cell, whatever its length:
            # a question, then an edit (even one that took no time), a run, a read.
            best: dict[str, tuple[int, str]] = {}
            for start, stop, kind, step_id in spans:
                if not (start < high and (stop > low or (start == stop and start >= low))):
                    continue
                overlap = max(0, min(stop, high) - max(start, low))
                if kind not in best or overlap > best[kind][0]:
                    best[kind] = (overlap, step_id)
            kind = next((name for name in TAPE_ORDER if name in best), "think")
            step_id = best[kind][1] if kind in best else None
            mark = ""
            for at, sign, marked in sorted(marks, key=lambda item: item[1] != "failed"):
                if (at - 1) // cell == index and not mark:
                    mark, step_id = sign, marked
            cells.append(TapeCell(kind, mark, low, step_id or None, min(4, weight.get(index, 0))))
        head = None if task.ended is not None else min(CELLS - 1, elapsed // cell)
        return tuple(cells), cell, head

    # The session's files and the task's helpers.

    def _changes(self, task: _Task | None) -> Changes:
        running = task is not None and task.ended is None
        reads = task.reads if task is not None else {}
        edits = task.edits if task is not None else {}

        def row(path, added, removed, kind, active, asked):
            return FileRow(
                path,
                added,
                removed,
                kind,
                active,
                asked,
                reads.get(path, [0])[0],
                edits.get(path, 0),
            )

        active = {
            step.path
            for step in (task.steps.values() if running else ())
            if step.kind == "edit" and step.ended is None
        }
        asked = {
            question.step.path
            for question in (task.questions.values() if running else ())
            if question.resolved is None and question.step.tool in EDIT_TOOLS
        }
        rows, edited = [], set()
        for absolute, (path, added, removed, kind, last) in self.files.items():
            if absolute in self.restored:
                continue
            edited.add(path)
            touched = path in active or path in asked
            rows.append(
                (touched, last, row(path, added, removed, kind, path in active, path in asked))
            )
        if task is not None and running:
            for step in task.steps.values():
                if step.kind == "edit" and step.ended is None and step.path not in edited:
                    kind = "new" if step.new_file else "edited"
                    rows.append(
                        (
                            True,
                            step.started,
                            row(step.path, 0, 0, kind, True, step.path in asked),
                        )
                    )
                    edited.add(step.path)
            for question in task.questions.values():
                path = question.step.path
                if path in asked and path not in edited:
                    kind = "new" if question.step.new_file else "edited"
                    rows.append((True, question.asked, row(path, 0, 0, kind, False, True)))
                    edited.add(path)
        rows.sort(key=lambda item: (item[0], item[1]), reverse=True)
        files = tuple(item for _touched, _last, item in rows)
        kept = [entry for absolute, entry in self.files.items() if absolute not in self.restored]
        looked = sorted(
            ((last, path, count) for path, (count, last) in reads.items() if path not in edited),
            reverse=True,
        )
        read_only = tuple(
            FileRow(path, 0, 0, "read", False, False, count, 0)
            for _last, path, count in looked[:READ_ONLY_ROWS]
        )
        return Changes(
            files,
            sum(entry[1] for entry in kept),
            sum(entry[2] for entry in kept),
            self._can_undo(kept) if kept else None,
            read_only,
        )

    def _can_undo(self, kept) -> bool:
        """Whether /undo can put back every edit: each edited file has the state Gear
        Fifth saved before it and a known state after (the checkpoints' own rules)."""
        from .core.checkpoints import UNKNOWN

        latest: dict[str, dict] = {}
        for task in self.checkpoints.tasks:
            for path, change in task["files"].items():
                if path not in task["restored"]:
                    latest[path] = change
        for absolute in self.files:
            if absolute in self.restored:
                continue
            change = latest.get(absolute)
            if change is None or change["after"] is UNKNOWN:
                return False
        return True

    def _helpers(self, task: _Task, now_ms: int) -> tuple[SubagentRow, ...]:
        rows = []
        for helper in task.helpers.values():
            if helper.ended is not None and now_ms - helper.ended > HELPER_STAYS_MS:
                continue
            state = "running" if helper.ended is None else "failed" if helper.failed else "done"
            rows.append(
                SubagentRow(helper.name, state, helper.started, helper.activity, helper.steps)
            )
        return tuple(rows)


# What a tape cell shows when several things happened in it, most important first; the
# marks (✗ failed, then ✓ passed after a failure) win over all of these.
TAPE_ORDER = ("you", "edit", "run", "read")


# Stops that are failures, not stops: the task's row says failed.
FAILED_STOPS = {"error", "provider_error", "repeated_failure", "refused"}
READ_ONLY_ROWS = 12
# A search's hits, as grep's tool prints them: file:line:text.
# The budget rules (core/holds.py) and the Budget kinds they show as.
BUDGET_KINDS = {
    "budget_time": "time",
    "budget_steps": "steps",
    "budget_calls": "calls",
    "budget_context": "context",
    "untested": "untested",
}


def rule_words(rule: dict) -> str:
    """A rule (core/holds.py) in the Rules list's words: when it holds, tells or notes."""
    kind, value = rule.get("kind"), rule.get("value")
    subject = " ".join(str(rule.get("subject") or "").split())
    count = value if type(value) is int else 0
    if kind == "next_command":
        return "before the next command"
    if kind == "command_again":
        return f"before {subject} runs again"
    if kind == "change_file":
        return f"before any change to {name_of(subject)}"
    if kind == "change_folder":
        return f"before any change in {subject.rstrip('/')}/"
    if kind == "consecutive_fails":
        return f"when {subject} fails " + ("once" if count == 1 else f"{count} times in a row")
    if kind == "fails":
        return f"when {subject or 'a test run'} fails " + (
            "once" if count == 1 else f"{count or 2} times"
        )
    if kind == "sign":
        return {"slipping": "when it is slipping", "circles": "when it is going in circles"}.get(
            subject, "when it is slipping or going in circles"
        )
    if kind == "budget_time":
        return f"agent time {clock(count)}"
    if kind == "watch":
        return _watch_words(subject, value)
    return {
        "new": "before something new",
        "helper_start": "before a helper starts",
        "helper_back": "when a helper comes back",
        "forecast_step": f"before this step: {subject}",
        "before_end": "before it finishes",
        "fence": f"Fence · {signs.fence_words(subject)}",
        "budget_steps": f"{count} steps",
        "budget_calls": f"{count} model calls",
        "budget_context": f"context {count} %",
        "untested": f"untested: {count} files",
    }.get(kind, str(kind or ""))


def _watch_words(subject: str, value) -> str:
    if value in {None, "read", "changed"}:
        name = name_of(subject)
        return {
            "read": f"when {name} is read",
            "changed": f"when {name} changes",
        }.get(value, f"when {name} is read or changed")
    if value == "past_usual":
        return f"when {subject or 'a step'} runs past its usual"
    return f"when {subject} {value}"


# git commands that change version history (the "history" flag of signs.StepFact).
GIT_HISTORY = {"commit", "push", "rebase", "reset", "merge", "cherry-pick", "revert", "am", "tag"}


def _test_file(path: str) -> bool:
    """A test file by its name or folder: test_x.py, x_test.go, x.test.ts, tests/…"""
    text = "/" + path.replace("\\", "/").lower()
    name = text.rsplit("/", 1)[-1]
    return (
        "/tests/" in text
        or "/test/" in text
        or "/__tests__/" in text
        or name.startswith("test_")
        or name.split(".")[0].endswith("_test")
        or ".test." in name
        or ".spec." in name
    )


# A file a failing output names: path:line.
_NAMED = re.compile(r"([\w./-]+\.\w+):\d+")
_HITS = re.compile(r"^(?!\s)([^:\n]+):\d+:", re.MULTILINE)
FLAG_ORDER = ("outside", "network", "unknown")
# The reach flags in words, for peek.
FLAG_WORDS = {
    "outside": "Changes outside this folder",
    "network": "Reaches other computers",
    "unknown": "A command the rules did not know",
}


def _reach_words(flags) -> tuple[str, ...]:
    return tuple(FLAG_WORDS[flag] for flag in flags)


def _reach(effects, classification) -> set[str]:
    """What an event says about a step's reach; nothing is guessed."""
    flags = set()
    if isinstance(effects, (list, tuple)) and "network" in effects:
        flags.add("network")
    if isinstance(classification, dict):
        if classification.get("label") == "unknown":
            flags.add("unknown")
        words = " ".join(str(classification.get(key) or "") for key in ("effect", "reason"))
        if "outside the workspace" in words:
            flags.add("outside")
    return flags


def _flags(*sets) -> tuple[str, ...]:
    joined = set().union(*sets) if sets else set()
    return tuple(flag for flag in FLAG_ORDER if flag in joined)


def _fallback(step: _Step) -> str:
    return step.path or step.summary.split("\n", 1)[0]


def _did(step: _Step) -> str:
    """A finished step's sentence, with its full path or pattern, in the words of the
    conversation and the app (step_words)."""
    return step_sentence(step.tool, step_subject(step.tool, step.arguments, _fallback(step)))


def _doing(step: _Step) -> str:
    """A running step's sentence; a file is named by its name."""
    if step.tool == "read":
        subject = name_of(step.path)
    else:
        subject = step_subject(step.tool, step.arguments, _fallback(step))
    return step_sentence(step.tool, subject, running=True)


def _stopped(stop: str | None) -> str:
    from .presentation import STOP_LABELS

    if stop == "cancelled":
        return "Stopped by you"
    if stop == "interrupted":
        return "Task interrupted"
    words = STOP_LABELS.get(stop or "", f"stopped: {stop}")
    return words[:1].upper() + words[1:]
