"""What the window shows and what it sends, decided without Qt.

The controller speaks the private line protocol through a ``BackendClient`` (or a
stand-in with the same ``request`` and ``close``) and turns what the runtime sends
into the plain values of ``ViewModel``. It never decides what is allowed: an
approval is shown as the runtime asks it and answered only with the person's
choice among the answers that request offers.

Threads: the client delivers packets on its reader thread. ``post`` must run a
callable later on the window's thread; every packet is handled there, and a
packet from an earlier connection is dropped by its generation number.
"""

from __future__ import annotations

import json
import re
import time
from bisect import bisect_left
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

from ..approval_review import action_overview
from ..config import HELPERS_FLAG
from ..connect_command import private_line, session_refusal, shown_line
from ..presentation import (
    MID_TASK_SUMMARY,
    SLOW_REPLY_SECONDS,
    approval_answer,
    attachment_note,
    call_label,
    compaction_failure_notice,
    confirm_answer,
    edit_counts,
    edited_counts,
    failure_line,
    note_text,
    retry_notice,
    sandbox_lines,
    summary,
)
from ..protocol import GearFifthError, resume_notices
from ..runtime_settings import check_workspace_scope
from ..work_panel import WORK_DESTINATIONS
from .activity import DesktopActivity
from .inputs import InputHistory
from .jobs import DesktopJobs
from .picker import menu_view
from .text import (
    approval_facts,
    bounded_tail,
    context_text,
    elapsed_text,
    exact,
    folder_label,
    is_change,
    one_line,
    review_label,
    shown,
    tool_line,
)
from .timelines import DesktopTimelines, TimelineRequest
from .view_model import (
    ApprovalCard,
    AssistantMessage,
    CommandResult,
    DocsOffer,
    Item,
    Notice,
    Problem,
    ToolStep,
    UserMessage,
    ViewModel,
    Welcome,
    WorkingTree,
)
from .work import git_moves, plan_rows, session_files, unavailable_diff, working_tree

PROTOCOL_VERSION = 1
STARTUP_SECONDS = 30
# Requests that hold the session: the runtime answers another one with "busy".
HOLDS_SESSION = {"open", "history", "mode", "send", "command", "docs"}
# What open takes from the command line; a resume keeps the session's own
# mode, approval and isolation.
OPEN_OPTIONS = (
    "mode",
    "provider",
    "model",
    "endpoint",
    "api_key_env",
    "effort",
    "approval",
    "sandbox",
    "sandbox_network",
    "subagents",
    "trust_project",
)
RESUME_KEEPS = {"mode", "approval", "sandbox", "sandbox_network"}
# Shift-Tab switches between Ask and Auto, and from Sandbox back to Ask, as in the terminal.
# Sandbox is chosen by name in the permissions menu.
NEXT_APPROVAL = {"ask": "auto", "auto": "ask", "sandbox": "ask"}


def shown_approval(approval: str, enforcement) -> str:
    """ask, auto or sandbox for the status line, from the runtime's approval and isolation."""
    sandboxed = isinstance(enforcement, dict) and enforcement.get("kind") == "os"
    return "sandbox" if sandboxed else "auto" if approval == "auto" else "ask"


# A resumed session's steps whose saved records are read to name them.
DETAILED_STEPS = 30
# A normal live journal needs one range. Bound storage when delivery leaves gaps.
MAX_EVENT_RANGES = 128
MODE_ORDER = ("plan", "build", "tdd")
ANSWER_TEXT = 1024 * 1024
_HISTORY_TOOL = re.compile(r"^Tool (\S+): (\S+)$")
# Events after which the work panel's plan or changes may differ.
WORK_EVENTS = {
    "plan_updated",
    "checkpoint_saved",
    "tool_finished",
    "files_restored",
    "conversation_rewound",
    "team_updated",
    "turn_ended",
}
# After these the model is asked again, so the app waits for its reply.
MODEL_NEXT = {
    "tool_finished",
    "tool_call_rejected",
    "plan_updated",
    "steering_applied",
    "model_retry",
}


@dataclass
class Pending:
    method: str
    purpose: str = "user"
    text: str | None = None  # a message to put back in the box if it fails
    item: Item | None = None
    command: str = ""
    timeline: TimelineRequest | None = None
    note_id: int | None = None


def sources_view(sources: dict) -> dict:
    """The sources under a docs answer, as the page draws them, every text one line."""
    cited = [
        {
            "n": item["n"],
            "file": one_line(item.get("file") or ""),
            "location": one_line(item.get("location") or ""),
        }
        for item in sources.get("cited") or []
        if isinstance(item, dict) and type(item.get("n")) is int
    ][:40]
    unknown = [n for n in sources.get("unknown") or [] if type(n) is int][:20]
    count = sources.get("passages") if type(sources.get("passages")) is int else 0
    size = one_line(sources.get("size") or "")
    searched = [
        one_line(query) for query in sources.get("searched") or [] if isinstance(query, str)
    ]
    if not count:
        note = "No passage matched " + " and ".join(f"“{query}”" for query in searched[:3]) + "."
    elif not cited and not unknown:
        note = f"The answer cites none of the {count} passages sent ({size})."
    else:
        note = f"{count} passage{'s' if count != 1 else ''} sent with the question ({size})."
    return {"cited": cited, "unknown": unknown, "note": note}


def diagnostics(client) -> str:
    """The last lines the runtime printed on its error output, made safe."""
    raw = bytes(getattr(client, "_stderr", b"") or b"")[-4096:]
    lines = shown(raw.decode(errors="replace")).strip().split("\n")
    return "\n".join(lines[-30:]).strip()


def exit_status(client) -> int | None:
    process = getattr(client, "process", None)
    try:
        return process.poll() if process is not None else None
    except OSError:
        return None


def approval_title(tool: str, effects: list) -> str:
    if tool == "write":
        return "Gear Fifth wants to write a file"
    if tool == "edit" or "write" in effects:
        return "Gear Fifth wants to change a file"
    if tool in {"shell", "background"} or "execute" in effects:
        return "Gear Fifth wants to run a command"
    if "network" in effects or tool.startswith("web"):
        return "Gear Fifth wants to reach the web"
    return "Gear Fifth wants to take an action"


def session_covers(grant: bool) -> str:
    """What the answer "for this session" allows, in one line."""
    if grant:
        return (
            "For this session allows what the line above states, without asking again,"
            " until this session's runtime closes."
        )
    return (
        "For this session allows this exact action again without asking, until this"
        " session's runtime closes; a changed script or file is asked about again."
    )


class AppController:
    def __init__(
        self,
        view: ViewModel,
        options,
        *,
        start_client: Callable,
        post: Callable[[Callable[[], None]], None],
        schedule: Callable[[float, Callable[[], None]], object],
        load_sessions: Callable | None = None,
        clock: Callable[[], float] = time.monotonic,
        home: Path | None = None,
    ):
        self.view = view
        self.options = options
        self.start_client = start_client
        self.post = post
        self.schedule = schedule
        self.load_sessions = load_sessions
        self.clock = clock
        self.home = home
        self.workspace = Path(getattr(options, "workspace", None) or Path.cwd()).resolve()
        self.session_id: str | None = getattr(options, "session_id", None)
        self._history_through = 0
        self._event_ranges: list[tuple[int, int]] = []
        self.client = None
        self.generation = 0
        self.pending: dict[int, Pending] = {}
        self.activity = DesktopActivity(self)
        self.timelines = DesktopTimelines(self)
        self.jobs = DesktopJobs(self)
        self._timeline_drafts: dict[str, str] = {}
        self.ready = False
        self.closing = False
        self.new_session = True
        self.approval: ApprovalCard | None = None
        self.cards: dict[str, ApprovalCard] = {}
        self.steps: dict[str, ToolStep] = {}
        self.calls: dict[str, dict] = {}
        self.declined: set[str] = set()
        self.assistant: AssistantMessage | None = None
        self.streamed = False
        self.task_started: float | None = None
        # The lines the task's edits added and removed, and whether every edit's was
        # counted whole: the facts line says them as the terminal's end line does.
        self.edited_lines = (0, 0, True)
        self.last_report: dict | None = None
        self.stopping = False
        self._startup_timer = None
        self._tick_timer = None
        self._sessions_loading = False
        self._sessions_again = False
        self._opening: dict = {}
        self._details_queue: list[tuple[ToolStep, bool]] = []
        self._queued_diff = ""
        # Earlier inputs for Up and Down in the message box.
        self.history = InputHistory()
        # What new sessions take from the app's settings when the command line is silent.
        self.defaults: dict = {}
        # Whether the app said that --helpers is now --subagents; it says so once.
        self._said_helpers = False
        self.strict_default = False  # send /strict when a new session opens
        # Since when the task waits for the model's reply; None while something else runs.
        self.waiting_since: float | None = None
        self.held_since: float | None = None  # the task is paused
        self._work_again = False
        self._git_retry = None
        # The work panel_git_attempt = 0
        # The work panel is closed until the person opens it; the plan, the changed
        # files and running background commands are read all the same, so its button
        # can say that it has something.
        self._peeks: list[str] = []  # views read while the panel is closed
        self._changes_due = False  # a file was about to change: read the changes after
        self._jobs_due = False  # a background command started: read the jobs after
        # While the runtime starts, the box takes a message and sends it once ready.
        self.starting = False
        self.send_when_ready = False
        self.turn_state = ""  # how the last task ended, for the sidebar's mark

    # ------------------------------------------------------------------ starting

    def start(self) -> None:
        """Connect at launch unless the folder is too broad to use by default."""
        if self.load_sessions is not None and not self.view.sessions:
            self.view.sessions_loading = True
            self.view.emit("sessions")
        explicit = (
            getattr(self.options, "workspace", None) is not None or self.session_id is not None
        )
        home = (self.home or Path.home()).resolve()
        try:
            check_workspace_scope(self.workspace, home, explicit=explicit)
        except GearFifthError as error:
            self.view.set_status(folder=folder_label(self.workspace), activity="Not connected")
            self.activity.tell(closed=True)
            self._add(
                Problem(
                    title="Choose a project folder",
                    text=shown(error.message) + ".",
                    actions=["choose_folder"],
                )
            )
            self._sync()
            return
        self.connect(self.session_id)

    def connect(self, session_id: str | None = None, *, fork: bool = False) -> None:
        """Start a runtime and open this folder: a new session, ``session_id``, or a
        copy of ``session_id`` with ``fork``."""
        self._retire()
        self._timeline_drafts.clear()
        self._prepare_view(session_id, new=session_id is None, current=None if fork else session_id)
        params = {"workspace": str(self.workspace)}
        for key in OPEN_OPTIONS:
            value = getattr(self.options, key, None)
            if value is not None and not (session_id and key in RESUME_KEEPS):
                params[key] = value
        if getattr(self.options, "helpers", None):
            # --helpers, the name of --subagents in Gear Fifth 0.3.0.
            params["subagents"] = True
        if session_id:
            params["session_id"] = session_id
            if fork:
                params["fork"] = True
        else:
            for key, value in self.defaults.items():
                if getattr(self.options, key, None) is None:
                    params[key] = value
        generation = self.generation
        try:
            self.client = self.start_client(
                lambda item: self.post(lambda: self._handle(generation, item))
            )
        except OSError as error:
            self._problem(
                "Gear Fifth could not start",
                f"The runtime did not start: {shown(error)}",
            )
            return
        if self._request("open", params, purpose="startup") is None:
            self._disconnect("Gear Fifth could not start", "The runtime did not take the request.")
            return
        self.starting = True
        self._wait_for_startup("Opening the folder")
        self._sync()
        self.refresh_sessions()

    def _prepare_view(self, session_id, *, new, current, keep_work=False):
        """Reset foreground state while keeping the composer under its caller's control."""
        self.view.clear()
        self.activity.tell(reset=True)
        self.view.set_session_state("")
        self.send_when_ready, self.turn_state = False, ""
        self.session_id = session_id
        self.new_session = new
        self.last_report = None
        self.view.current_session = current
        self.view.set_models(open=False, loading=False)
        self.history.reset()
        work = self.view.work
        self._peeks, self._changes_due, self._jobs_due = [], False, False
        self._work_again = False
        self._details_queue.clear()
        self._queued_diff = ""
        self.view.set_work(
            open=work.open if keep_work else False,
            git=WorkingTree(),
            plan=[],
            plan_notice="",
            changes=[],
            commands=0,
            selected="",
            job_rows=None,
            jobs_truncated=False,
            jobs_unreadable=0,
            job_output={},
            job_stops={},
            context_detail="",
            context_message="",
            message="",
            failed="",
            failed_detail="",
            loading=False,
            usage=type(work.usage)(),
        )
        self.view.set_status(
            folder=folder_label(self.workspace),
            activity="Starting",
            context=context_text(None, new_session=self.new_session),
            context_tokens=None,
            context_window=None,
            waiting="",
            waiting_long=False,
        )

    def _timeline_opened(self, status):
        # The server switched only its foreground runtime. Keep the same client
        # and worker supervisor, and discard late reads from the previous session.
        if self.session_id:
            self._timeline_drafts[self.session_id] = self.view.draft
        self._clear_foreground()
        self.history = InputHistory()
        self.timelines.reset(keep_workers=True)
        self.workspace = Path(status["workspace"])
        session_id = status["session_id"]
        self._prepare_view(session_id, new=False, current=session_id, keep_work=True)
        self.view.set_draft(self._timeline_drafts.pop(session_id, ""))
        self.starting = True
        self._opened(status)

    def new(self) -> None:
        self.connect(None)

    def resume(self, session_id: str) -> None:
        self.connect(session_id)

    def fork(self, session_id: str | None = None) -> None:
        """Open a copy of a saved session as a new session; the original stays."""
        session_id = session_id or self.session_id
        if session_id:
            self.connect(session_id, fork=True)

    def restart(self) -> None:
        """Start again: the same session when one was open, so nothing is lost."""
        self.connect(self.session_id)

    def choose_folder(self, folder: Path) -> None:
        self.workspace = Path(folder).resolve()
        self.options.workspace = self.workspace
        self.connect(None)

    def _wait_for_startup(self, stage: str) -> None:
        self._cancel_startup_timer()
        generation = self.generation

        def expired():
            if generation == self.generation and not self.ready and not self.closing:
                self._disconnect(
                    "Gear Fifth could not start", f"{stage} took longer than {STARTUP_SECONDS} s."
                )

        self._startup_timer = self.schedule(STARTUP_SECONDS, expired)

    def _cancel_startup_timer(self) -> None:
        if self._startup_timer is not None:
            self._startup_timer.cancel()
            self._startup_timer = None

    # ------------------------------------------------------------------ requests

    def _request(
        self,
        method,
        params=None,
        *,
        purpose="user",
        text=None,
        item=None,
        command="",
        timeline=None,
        note_id=None,
    ):
        if self.client is None:
            return None
        try:
            identifier = self.client.request(method, params)
        except (OSError, RuntimeError, ValueError) as error:
            if purpose == "user":
                self._add(Notice(text=shown(error), tone="error"))
            return None
        self.pending[identifier] = Pending(method, purpose, text, item, command, timeline, note_id)
        if method != "jobs":  # a reading beside the session: no control depends on it
            self._sync()
        return identifier

    def _holds(self, *methods) -> bool:
        return any(pending.method in methods for pending in self.pending.values())

    @property
    def busy(self) -> bool:
        return self._holds(*HOLDS_SESSION) or self.timelines.holds_foreground()

    @property
    def task_running(self) -> bool:
        return any(
            pending.method == "send" or pending.method == "command" and pending.purpose == "user"
            for pending in self.pending.values()
        )

    def _sync(self) -> None:
        """Bring the controls and the activity in line with the pending requests."""
        sending = self._holds("send")
        question = self.approval is not None
        can_send = (
            self.ready and not question and not self._holds("steer") and (sending or not self.busy)
        )
        if question:
            placeholder = "Answer the question above: Y, S or N. Esc stops the task."
        elif sending:
            placeholder = "Type a correction for the running task…"
        elif not self.ready and self.starting:
            placeholder = "Type your first message; Enter sends it once Gear Fifth is ready…"
        elif not self.ready:
            placeholder = "Gear Fifth is not connected. Your text stays here."
        else:
            placeholder = "Describe what you want to do in this folder…"
        self.view.set_controls(
            ready=self.ready,
            busy=self.busy,
            task_running=self.task_running,
            question_open=question,
            can_send=can_send,
            send_label="Update task" if sending else "Send",
            placeholder=placeholder,
            can_switch=self.ready and not self.busy,
            starting=self.starting and not self.ready,
            queued=self.send_when_ready,
        )
        if not self.ready:
            return
        if question:
            activity = "Waiting for your answer"
        elif self.stopping and self.task_running:
            activity = "Stopping…"
        elif self.task_running and self.task_started is not None:
            activity = "Working · " + elapsed_text(self.clock() - self.task_started)
        elif self.busy:
            activity = "Working"
        else:
            activity = "Ready"
        waiting, slow = "", False
        if self.task_running and not question and self.held_since is not None:
            waiting = f"Paused · {elapsed_text(self.clock() - self.held_since)}"
        elif self.task_running and not question and self.waiting_since is not None:
            seconds = self.clock() - self.waiting_since
            slow = seconds >= SLOW_REPLY_SECONDS
            waiting = (
                "Still waiting for the model" if slow else "Waiting for the model"
            ) + f" · {elapsed_text(seconds)}"
        if self.view.status.activity != activity or self.view.status.waiting != waiting:
            self.view.set_status(activity=activity, waiting=waiting, waiting_long=slow)
        if question:
            self.view.set_session_state("waiting")
        elif self.task_running:
            self.view.set_session_state("running")
        elif self.view.session_state in {"running", "waiting"}:
            # A command or a question that ended without a task's outcome.
            self.view.set_session_state(self.turn_state)

    def _tick(self) -> None:
        self._tick_timer = None
        if self.task_running and not self.closing:
            self._sync()
            self._tick_timer = self.schedule(1.0, self._tick)

    # ------------------------------------------------------------------ the person's actions

    def submit(self) -> bool:
        """Send the message box's text. True when it was taken (and the box emptied)."""
        text = self.view.draft.strip()
        if not text:
            return False
        if not self.ready:
            if self.starting:
                # Sent as soon as the runtime is ready; the text stays in the box till then.
                self.send_when_ready = True
                self._sync()
            else:
                self.view.say("Gear Fifth is not connected; your text stays in the box.")
            return False
        if text.startswith("/timelines"):
            taken = self.timelines.composer(self.view.draft)
            if taken is not None:
                return taken
        if self.approval is not None:
            self.view.say("Answer the question first: Y, S or N, or Esc to stop the task.")
            return False
        if self._holds("steer"):
            return False
        sending = self._holds("send")
        if self.busy and not sending:
            self.view.say("Wait until the current step finishes.")
            return False
        if sending:
            if text.startswith("/"):
                self.view.say("Stop the current task before using a command.")
                return False
            method = "steer"
        elif text.split() == ["/docs"]:
            # Docs mode is turned on and off here, with the app's own preview card.
            self.view.set_draft("")
            self.history.add(text)
            self._close_assistant()
            self._add(UserMessage(text="/docs"))
            self.toggle_docs()
            self._sync()
            return True
        elif "\n" not in text and text.startswith("/"):
            refusal = session_refusal(text)
            if refusal is not None:
                # The line may hold a key: it is never sent, kept or shown again.
                self.view.set_draft("")
                self._add(Notice(text=refusal, tone="error"))
                return True
            method = "command"
        else:
            method = "send"
        kept = None if private_line(text) else text
        identifier = self._request(method, {"text": text}, text=kept, command=shown_line(text))
        if identifier is None:
            return False
        self.view.set_draft("")
        if kept is not None:
            self.history.add(kept)
        if method != "steer":
            # A correction goes in below the answer, which goes on streaming: the
            # runtime takes the correction at the next step.
            self._close_assistant()
        self._add(UserMessage(text=shown(shown_line(text)), update=method == "steer"))
        if method in {"send", "steer"}:
            self.waiting_since = self.clock()
        if method == "send":
            self.task_started = self.clock()
            self.edited_lines = (0, 0, True)
            self.stopping = False
            self.streamed = False
            if self._tick_timer is None:
                self._tick_timer = self.schedule(1.0, self._tick)
        self._sync()
        return True

    def answer(self, card: ApprovalCard, choice: str) -> bool:
        """Return the person's answer: ``once``, ``session`` or ``deny``."""
        if card is not self.approval or card.state != "open":
            return False
        if choice == "session" and "session" not in card.scopes:
            return False
        response = (
            {"decision": "deny", "scope": "once"}
            if choice == "deny"
            else {"decision": "approve", "scope": "session" if choice == "session" else "once"}
        )
        identifier = self._request(
            "approve", {"request_id": card.request_id, "response": response}, item=card
        )
        if identifier is None:
            return False
        card.state = "sent"
        card.answer = "Sending your answer…"
        # Shown once the runtime takes it: what approval_resolved would say, from the
        # answer the runtime records for this response.
        taken = response if choice != "deny" else {"decision": "reject", "scope": "once"}
        card.taken = shown(approval_answer(taken, card.line, grant=card.grant))
        self.approval = None
        self.view.changed(card)
        if not self.ready:
            self._wait_for_startup("Opening the folder")
        self._sync()
        return True

    def stop(self) -> None:
        """Stop the running task, or the start that is still under way."""
        if self.client is not None and not self.ready and self._holds("open", "history"):
            self._disconnect("Starting was stopped", "Choose Start again when you are ready.")
            return
        if self.busy or self._holds("steer"):
            self.stopping = True
            self._request("cancel", purpose="cancel")
            self._sync()

    def set_mode(self, mode: str) -> None:
        if not self.ready or self.busy:
            self.view.say("The mode can change when the task ends.")
            self._sync()
            return
        # Docs mode is turned on with /docs only (toggle_docs).
        if mode != self.view.status.mode and mode != "docs":
            self._request("mode", {"mode": mode}, purpose="mode")

    def toggle_docs(self) -> None:
        """/docs typed in the message box: turn docs mode on, or off in docs mode. On, it
        needs the folder's index: the runtime says what one would hold and asks first,
        as the terminal does."""
        if not self.ready or self.busy:
            self.view.say("The mode can change when the task ends.")
            self._sync()
        elif self.view.status.mode == "docs":
            self.leave_docs()
        else:
            self._request("docs", {"action": "preview"}, purpose="docs")

    def leave_docs(self) -> None:
        """Leave docs mode as /docs does: for the mode the session was in before it."""
        if not self.ready or self.busy:
            self.view.say("The mode can change when the task ends.")
            self._sync()
        elif self.view.status.mode == "docs":
            self._request("docs", {"action": "off"}, purpose="mode")

    def answer_docs(self, answer: str) -> None:
        """The person's answer to docs mode's question: make the index, or not."""
        offer = self.view.find("docs", state="asking")
        if offer is None:
            return
        if answer != "yes":
            offer.state, offer.result = "declined", "No index made; nothing was saved."
            self.view.changed(offer)
            return
        if not self.ready or self.busy:
            self.view.say("The index can be made when the task ends.")
            return
        if self._request("docs", {"action": "build"}, purpose="docs", item=offer) is not None:
            offer.state, offer.progress = "building", "Reading the documents…"
            self.view.changed(offer)

    def _docs_result(self, pending: Pending, result: dict) -> None:
        if pending.purpose == "mode":
            # docs on or off: the session's status.
            self._status_from(result)
            return
        offer = pending.item
        if isinstance(offer, DocsOffer):
            offer.state = "done"
            offer.result = one_line(result.get("line") or "The index is ready.")
            if result.get("left_out_line"):
                offer.result += " " + one_line(result["left_out_line"])
            self.view.changed(offer)
            self._status_from(result)
            return
        if result.get("indexed") is True:
            self._request("docs", {"action": "on"}, purpose="mode")
            return
        text = lambda key: one_line(result.get(key) or "")  # noqa: E731
        facts = [text(key) for key in ("found_line", "left_out_line", "search_line") if text(key)]
        choices = [
            {"answer": choice["answer"], "label": one_line(choice.get("label") or "")}
            for choice in result.get("choices") or []
            if isinstance(choice, dict) and choice.get("answer") in {"yes", "no", "keywords"}
        ]
        self._add(
            DocsOffer(
                folder=text("folder"),
                intro=[
                    one_line(line) for line in result.get("intro") or [] if isinstance(line, str)
                ][:3],
                facts=facts,
                question=text("question"),
                choices=[choice for choice in choices if choice["answer"] != "keywords"],
                note=text("experimental"),
                state="asking" if choices else "empty",
            )
        )

    def cycle_mode(self) -> None:
        current = self.view.status.mode
        modes = [mode for mode in MODE_ORDER if mode in self.view.controls.modes] or list(
            MODE_ORDER
        )
        following = modes[(modes.index(current) + 1) % len(modes)] if current in modes else modes[0]
        self.set_mode(following)

    def set_approval(self, mode: str) -> None:
        """Switch to Ask, Auto or Sandbox mode with the terminal's own /ask, /auto and
        /sandbox."""
        if mode not in NEXT_APPROVAL:
            return
        if not self.ready or self.busy:
            self.view.say("Ask, Auto or Sandbox can change when the task ends.")
            self._sync()
            return
        if mode != (self.view.status.approval or "ask"):
            self._request("command", {"text": "/" + mode}, purpose="approval")

    def set_strict(self, strict: bool) -> None:
        """Strict or normal checks, with the runtime's own /strict, which turns them on or
        off."""
        if not self.ready or self.busy:
            self.view.say("Strict or normal can change when the task ends.")
            self._sync()
            return
        if strict != self.view.status.strict:
            self._request("command", {"text": "/strict"}, purpose="approval")

    def undo(self, argument: str = "") -> None:
        """The runtime's own /undo: put back what the last task changed, or list."""
        if not self.ready or self.busy:
            self.view.say("Undo is available when the task ends.")
            return
        text = "/undo" + (f" {argument}" if argument else "")
        self._request("command", {"text": text}, command=text)

    def cycle_approval(self) -> None:
        """Shift-Tab: Ask and Auto in turn; from Sandbox, Ask."""
        self.set_approval(NEXT_APPROVAL[self.view.status.approval or "ask"])

    def open_models(self) -> None:
        """Open the model chooser and ask the runtime for its /model list, which it
        sends again as each server answers and while the chooser stays open."""
        if not self.ready or self.busy:
            self.view.say("The model can change when the task ends.")
            return
        listing = self._listing()
        if listing is not None and self.view.models.open:
            return
        # The last list shows at once while the servers are asked again.
        self.view.set_models(open=True, loading=True, message="", failed=False)
        if listing is None and self._request("models", {"watch": True}, purpose="models") is None:
            self.view.set_models(
                loading=False, failed=True, message="The model list could not be asked for."
            )

    def _listing(self) -> int | None:
        return next(
            (number for number, pending in self.pending.items() if pending.method == "models"),
            None,
        )

    def close_models(self) -> None:
        self.view.set_models(open=False, loading=False)
        if self._listing() is not None:
            # Closing the list stops the requests that still wait, as in the terminal.
            self._request("cancel", purpose="cancel")

    def choose_model(self, name: str, *, in_use: bool = False) -> None:
        # The runtime closes its list when the switch arrives.
        self.view.set_models(open=False, loading=False)
        if in_use or not name or name == self.view.status.model:
            self._add(Notice(text=f"Model unchanged: {self.view.status.model}."))
            return
        if not self.ready or self.busy:
            self.view.say("The model can change when the task ends.")
            return
        self._request("command", {"text": "/model " + name}, purpose="model")

    def load_details(self, step: ToolStep, *, next_page: bool = False) -> bool:
        """Ask for a step's recorded action and output, which makes no model request."""
        if step.seq is None or step.loading or not self.ready:
            return False
        params = {"view": "details", "event_seq": step.seq}
        if next_page:
            if step.next_offset is None:
                return False
            params["offset"] = step.next_offset
        self._details_queue = [queued for queued in self._details_queue if queued[0] is not step]
        if self._holds("inspect", "git_changes"):
            # A selected page takes precedence over background naming of saved rows.
            self._details_queue.insert(0, (step, next_page))
            return True
        if self._request("inspect", params, purpose="details", item=step) is None:
            return False
        step.loading = True
        self.view.changed(step)
        return True

    def _next_details(self) -> None:
        """Name the steps of a resumed session, one inspection at a time: the runtime
        runs one inspection at once and answers another with "busy"."""
        if self._holds("inspect", "git_changes"):
            return
        if self._queued_diff:
            key, self._queued_diff = self._queued_diff, ""
            work = self.view.work
            if work.open and work.view == "changes" and work.selected == key:
                self.select_change(key)
                if self._holds("git_changes"):
                    return
        while self._details_queue:
            step, next_page = self._details_queue.pop(0)
            if step in self.view.steps() and self.load_details(step, next_page=next_page):
                return
        if self._work_again:
            self._work_again = False
            self.refresh_work()

    # ------------------------------------------------------------------ the work panel

    def open_work(self, view: str | None = None, *, job: str | None = None) -> None:
        """The person opens the panel, or picks one of its views. Opened without a
        view, it shows the last one, or the one with something in it when that is
        empty."""
        work = self.view.work
        target = view or work.remembered_view
        if target not in WORK_DESTINATIONS:
            target = "activity"
        if (
            not view
            and target == "changes"
            and not work.changes
            and any(job.active for job in work.job_rows or [])
        ):
            target = "activity"
        if target != self.view.work.view:
            self.view.set_work(
                message="", loading=False, failed="", failed_detail="", job_output={}
            )
        if job and target == "jobs":
            # The next job list validates the selection and starts the output read.
            self.view.set_work(job_output={"id": job, "stream": ""})
        self.view.set_work(open=True, view=target)
        if target != "timelines":
            self.timelines.close_panel()
        self.activity.sync()
        self.refresh_work()

    def close_work(self) -> None:
        """The person closes the panel."""
        self.view.set_work(open=False, job_output={})
        self.activity.sync()
        self.timelines.close_panel()

    def toggle_work(self) -> None:
        if self.view.work.open:
            self.close_work()
        else:
            self.open_work()

    def _peek(self, view: str) -> None:
        """Read ``view`` whether the panel shows it or not: what it holds puts a mark
        on the panel's button. No model request is made."""
        work = self.view.work
        if work.open and work.view == view:
            self.refresh_work()
            return
        if view == "jobs":
            self.jobs.read()
            return
        if view not in self._peeks:
            self._peeks.append(view)
        self._next_peek()

    def _cancel_git_retry(self) -> None:
        if self._git_retry is not None:
            self._git_retry.cancel()
            self._git_retry = None

    def _retry_git(self) -> None:
        self._git_retry = None
        if self.ready and not self.closing and "git" not in self._peeks:
            self._peek("git_retry")

    def _next_peek(self) -> None:
        if not self.ready:
            return
        for view in list(self._peeks):
            if self._holds("inspect", "git_changes"):
                return  # the runtime runs one inspection at a time
            self._peeks.remove(view)
            if view in {"git", "git_retry"}:
                self._cancel_git_retry()
                if view == "git":
                    self._git_attempt = 0
                if view == "git_retry" and "git" in self._peeks:
                    continue
                if self._request("git_changes", {}, purpose=view) is None:
                    self._failed(
                        Pending("git_changes", view),
                        {"message": "Could not send the request to the runtime."},
                    )
            else:
                self._request("inspect", {"view": view}, purpose="peek")
            return

    def show_work(self, view: str) -> None:
        if view in WORK_DESTINATIONS:
            if view != self.view.work.view:
                self.view.set_work(job_output={})
            self.view.set_work(view=view, message="", loading=False, failed="", failed_detail="")
            if view != "timelines":
                self.timelines.close_panel()
            self.activity.sync()
            self.refresh_work()

    def select_change(self, key: str) -> None:
        """Select a changed file by its key; a working-tree file whose diff the list
        left out is read alone."""
        self._queued_diff = ""
        self.view.set_work(selected=key)
        chosen = next((item for item in self.view.work.git.files if item.key == key), None)
        if chosen is not None and chosen.omitted and self.ready:
            if self._holds("inspect", "git_changes"):
                # A detail read or a failed Git request can also be occupying the reader.
                if not any(
                    p.purpose == "git_one" and p.command == chosen.source_path
                    for p in self.pending.values()
                ):
                    self._queued_diff = key
            elif (
                self._request(
                    "git_changes",
                    {"path": chosen.source_path},
                    purpose="git_one",
                    command=chosen.source_path,
                )
                is None
            ):
                self.view.set_work(git=unavailable_diff(self.view.work.git, chosen.source_path))

    def _git_result(self, pending, result: dict) -> None:
        """The working tree's rows from ``git_changes``; one file's rows replace its own."""
        work = self.view.work
        previous = work.git if pending.purpose == "git_one" else None
        tree = working_tree(result, previous, pending.command)
        moved = git_moves(work.git, tree)
        self.view.set_work(git=tree, selected=moved.get(work.selected, work.selected))
        keys = [item.key for item in work.changes] + [item.key for item in work.git.files]
        if keys and work.selected not in keys:
            self.view.set_work(selected=keys[0])
        # Refreshing the list can omit the selected diff again. Also honor a
        # selection made while a different file was being read.
        if (
            work.open
            and work.view == "changes"
            and any(
                item.key == work.selected and item.omitted and item.source_path != pending.command
                for item in work.git.files
            )
        ):
            self.select_change(work.selected)
        self._next_peek()
        self._next_details()

    def refresh_work(self) -> None:
        """Read the shown view from the runtime; no model request is made."""
        work = self.view.work
        if not work.open:
            return
        if not self.ready:
            self.view.set_work(message="Not connected.", loading=False)
            return
        if work.view == "activity":
            self.activity.sync()
        elif work.view == "timelines":
            self.timelines.refresh()
        elif work.view in {"plan", "changes"}:
            if self._holds("inspect", "git_changes"):
                # The runtime runs one inspection at a time.
                self._work_again = True
                return
            if (
                self._request("inspect", {"view": work.view}, purpose="work", command=work.view)
                is not None
            ):
                self.view.set_work(loading=True, message="", failed="", failed_detail="")
            else:
                self._failed(
                    Pending("inspect", "work", command=work.view),
                    {"message": "Could not send the request to the runtime."},
                )
        elif work.view == "jobs":
            self.jobs.read()

    def load_context_detail(self) -> None:
        """The terminal's /details context: what fills the context, measured locally."""
        if not self.ready or self.busy:
            self.view.set_work(context_message="Context details can be read when the step ends.")
            return
        if self._request("command", {"text": "/details context"}, purpose="context") is not None:
            self.view.set_work(context_message="Reading context…")

    def _work_result(self, result: dict, *, peek: bool = False) -> None:
        view = result.get("view")
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        if view == "plan":
            self._show_plan(data.get("steps"), data.get("notice"))
        elif view == "changes":
            files = session_files(data)
            selected = self.view.work.selected
            keys = {item.key for item in files} | {item.key for item in self.view.work.git.files}
            # The session's own files come first: its first file once it has some.
            first = not self.view.work.changes and selected.startswith("git:")
            if files and (selected not in keys or first):
                selected = files[0].key
            self.view.set_work(
                changes=files,
                commands=data.get("commands") if type(data.get("commands")) is int else 0,
                selected=selected,
            )
            # The working tree is read after the session's own files.
            if "git" not in self._peeks:
                self._peeks.append("git")
        if not peek and view == self.view.work.view:
            self.view.set_work(loading=False)
        if self._work_again:
            self._work_again = False
            self.refresh_work()
        self._next_peek()
        self._next_details()

    def _show_plan(self, steps, notice=None) -> None:
        plan = plan_rows(steps)
        fields = {"plan": plan}
        if notice is not None:
            fields["plan_notice"] = shown(notice)
        self.view.set_work(**fields)

    def refresh_sessions(self) -> None:
        if self.load_sessions is None:
            return
        if self._sessions_loading:
            self._sessions_again = True
            return
        self._sessions_loading = True
        workspace, generation = self.workspace, self.generation
        if not self.view.sessions:
            # Nothing to show yet: the list shows placeholders while it loads.
            self.view.sessions_loading = True
            self.view.emit("sessions")

        def done(rows, message=""):
            self._sessions_loading = False
            self.view.sessions_loading = False
            if self.closing:
                return
            if rows is not None and workspace == self.workspace:
                self.view.set_sessions(rows, message)
            elif message:
                self.view.set_sessions(self.view.sessions, message)
            if self._sessions_again or generation != self.generation:
                self._sessions_again = False
                self.refresh_sessions()

        self.load_sessions(workspace, done)

    def timeline(self, fields: dict) -> bool:
        return self.timelines.submit(fields)

    def has_running_timeline_agents(self) -> bool:
        return self.client is not None and self.timelines.running()

    def needs_confirmation_to_close(self) -> bool:
        return self.client is not None and (self.task_running or self.has_running_timeline_agents())

    def close(self) -> None:
        """Leave: stop the work, close the runtime and reap it."""
        self.closing = True
        self.activity.reset()
        self.timelines.reset()
        self.jobs.reset()
        self._cancel_git_retry()
        self._cancel_startup_timer()
        if self._tick_timer is not None:
            self._tick_timer.cancel()
            self._tick_timer = None
        client, self.client = self.client, None
        self.generation += 1
        self.pending.clear()
        if client is not None:
            client.close()

    # ------------------------------------------------------------------ connection state

    def _retire(self) -> None:
        """Drop the current runtime; late packets from it are ignored."""
        self.generation += 1
        client, self.client = self.client, None
        self._clear_foreground()
        self.timelines.reset()
        if client is not None:
            client.close(timeout=1)

    def _clear_foreground(self):
        self.jobs.reset()
        self._cancel_git_retry()
        self._cancel_startup_timer()
        if self._tick_timer is not None:
            self._tick_timer.cancel()
            self._tick_timer = None
        self.pending.clear()
        self.activity.reset()
        self.ready = False
        self.approval = None
        self.cards.clear()
        self.steps.clear()
        self._history_through = 0
        self._event_ranges.clear()
        self.calls.clear()
        self.declined.clear()
        self.assistant = None
        self.streamed = False
        self.task_started = None
        self.stopping = False
        self.waiting_since = self.held_since = None

    def _disconnect(self, title: str, text: str, *, stopped: bool = False) -> None:
        """The runtime is gone or cannot be used: say what happened, keep the draft.

        ``stopped`` means the runtime ended by itself, so its exit status is news.
        """
        client = self.client
        restored = False
        for pending in list(self.pending.values()):
            if pending.text and pending.method in {"send", "command", "steer"}:
                self._restore(pending.text)
                restored = True
        open_card = self.approval
        running = [step for step in self.steps.values() if step.state == "running"]
        self._retire()
        status = exit_status(client) if client is not None else None
        details = diagnostics(client) if client is not None else ""
        for step in running:
            step.state, step.note = "unknown", "outcome unknown: the connection closed"
            self.view.changed(step)
        if open_card is not None:
            open_card.state = "answered"
            open_card.answer = "→ not answered: the connection closed"
            self.view.changed(open_card)
        self.view.finish_turn()
        if running or open_card is not None or stopped:
            self.view.set_session_state("failed")
        if stopped and status is not None:
            text += (
                f"\nThe system ended the runtime (signal {-status})."
                if status < 0
                else f"\nThe runtime exited with status {status}."
            )
        if restored:
            text += (
                "\nYour message is back in the box; the task may have run. Look at the"
                " session after starting again before you send it again."
            )
        self._problem(title, text, details)

    def _problem(self, title: str, text: str, details: str = "") -> None:
        self.ready = False
        self.starting = self.send_when_ready = False
        self._close_assistant()
        self.activity.tell(closed=True)
        work = self.view.work
        if work.view in {"plan", "changes"} or any(row.omitted for row in work.git.files):
            fields = {"git": unavailable_diff(work.git)}
            if work.view in {"plan", "changes"}:
                fields.update(loading=False, message="Not connected.")
            self.view.set_work(**fields)
        self._add(Problem(title=title, text=text, details=details, actions=["restart"]))
        self.view.set_status(activity="Not connected")
        self._sync()

    def _restore(self, text: str) -> None:
        draft = self.view.draft
        self.view.set_draft(draft + ("\n\n" if draft.strip() else "") + text)

    # ------------------------------------------------------------------ packets

    def _handle(self, generation: int, item: dict) -> None:
        if generation != self.generation or self.closing or not isinstance(item, dict):
            return
        if item.get("transport_closed") or "transport_error" in item:
            message = item.get("transport_error")
            started = self.ready
            self._disconnect(
                "The connection to Gear Fifth closed" if started else "Gear Fifth could not start",
                shown(message) + "." if message else "The runtime stopped.",
                stopped=True,
            )
            return
        if "activity" in item:
            self.activity.packet(item["activity"])
            return
        if "approval" in item:
            self._approval(item["approval"])
        elif "id" in item:
            pending = self.pending.get(item["id"])
            self._reply(item)
            if pending is not None and pending.method == "jobs":
                return
        elif isinstance(item.get("event"), dict):
            self._event(item["event"])
        self._sync()

    def _reply(self, item: dict) -> None:
        pending = self.pending.pop(item["id"], None)
        if pending is None:
            return
        try:
            self._answered(pending, item)
        finally:
            self._send_queued()
            self.activity.read_next()

    def _answered(self, pending: Pending, item: dict) -> None:
        if "error" in item:
            self._failed(pending, item["error"] if isinstance(item["error"], dict) else {})
            return
        result = item.get("result") if isinstance(item.get("result"), dict) else {}
        method, purpose = pending.method, pending.purpose
        if method == "timelines":
            self.timelines.reply(pending.timeline, result)
        elif method in {"activity", "control"}:
            self.activity.reply(pending, result)
        elif method == "open":
            self._opened(result)
        elif method == "history":
            self._history(result)
        elif method in {"mode", "status"}:
            self._status_from(result)
        elif method == "send":
            self._finished(result)
        elif method == "docs":
            self._docs_result(pending, result)
        elif method == "steer":
            self.view.say("Correction queued for the next step.")
        elif method == "command":
            self._command(pending, result)
        elif method == "inspect" and purpose == "details":
            self._details(pending.item, result)
        elif purpose == "activity_output":
            self.activity.output_reply(pending, result)
            self._next_peek()
            self._next_details()
        elif method == "inspect" and purpose in {"work", "peek"}:
            self._work_result(result, peek=purpose == "peek")
        elif method == "git_changes":
            self._git_result(pending, result)
        elif method == "jobs":
            self.jobs.reply(pending, result)
        elif method == "approve" and isinstance(pending.item, ApprovalCard):
            # The runtime took the answer. A question of the main task also gets
            # approval_resolved, with the same words; an undo's or a team worker's
            # question gets only this reply and approval_closed.
            card = pending.item
            if card.state == "sent":
                card.state, card.answer = "answered", card.taken
                self.view.changed(card)
        elif method == "models":
            if self.view.models.open and result.get("stopped"):
                # Closed and opened again before the earlier list ended: ask again.
                self._request("models", {"watch": True}, purpose="models")
            elif self.view.models.open:
                self.view.set_models(menu=menu_view(result.get("menu")), loading=False)

    def _failed(self, pending: Pending, error: dict) -> None:
        message = shown(error.get("message") or "The request failed").strip()
        method, purpose = pending.method, pending.purpose
        if method == "timelines":
            self.timelines.reply(pending.timeline, {}, message)
            return
        if method in {"activity", "control"}:
            self.activity.refused(pending, error)
            return
        if method in {"open", "history"}:
            self._disconnect("Gear Fifth could not open this folder", message)
            return
        if purpose == "activity_output":
            self.activity.output_reply(pending, {}, message)
            self._next_peek()
            self._next_details()
            return
        if purpose == "modes":
            self._ready()
            return
        if method == "jobs":
            self.jobs.reply(pending, {}, error)
            return
        if purpose == "acknowledge":
            return  # the unknown outcomes are listed again at the next resume
        if purpose == "peek":
            # A reading for a panel that is not shown: nothing to say.
            self._next_peek()
            self._next_details()
            return
        if method == "git_changes":
            tree = self.view.work.git
            if error.get("code") == "method_not_found":
                self.view.set_work(git=WorkingTree())  # an older runtime: no group
            elif purpose == "git_one":
                self.view.set_work(git=unavailable_diff(tree, pending.command))
            elif (
                error.get("code") == "busy"
                and purpose in {"git", "git_retry"}
                and self._git_attempt < 3
            ):
                # A fresh read starts a new budget. Never spin on a busy runtime.
                delay = 0.5 * 2**self._git_attempt
                self._git_attempt += 1
                self._git_retry = self.schedule(delay, self._retry_git)
            else:
                failed = "Gear Fifth could not read the working tree: " + message
                self.view.set_work(git=replace(tree, failed=failed))
            self._next_peek()
            self._next_details()
            return
        if purpose == "models":
            if error.get("code") == "method_not_found":
                message = (
                    "This Gear Fifth runtime cannot list models for the app. Update Gear Fifth."
                )
            elif error.get("code") != "cancelled":
                message = message[:1].upper() + message[1:].rstrip(".") + "."
            self.view.set_models(
                loading=False, failed=error.get("code") != "cancelled", message=message
            )
            return
        if purpose == "work" and pending.command != self.view.work.view:
            # Give the newly selected view priority over queued background reads.
            if self._work_again:
                self._work_again = False
                self.refresh_work()
            self._next_peek()
            self._next_details()
            return
        if purpose in {"work", "context"}:
            what = {
                "work": {"plan": "the plan", "changes": "the changed files"}.get(
                    self.view.work.view, "this view"
                ),
                "context": "what fills the context",
            }[purpose]
            if error.get("code") == "busy":
                failed = (
                    f"Gear Fifth is busy reading something else, so {what} could not be read yet."
                )
            elif error.get("code") == "session_closed":
                failed = f"The session is not open, so {what} could not be read."
            else:
                failed = f"Gear Fifth could not read {what}."
            if purpose == "context":
                self.view.set_work(context_message=f"{failed} {message}".strip())
            else:
                self.view.set_work(loading=False, message="", failed=failed, failed_detail=message)
            if self._work_again:
                self._work_again = False
                self.refresh_work()
            self._next_peek()
            self._next_details()
            return
        if method == "docs":
            offer = pending.item
            if isinstance(offer, DocsOffer):
                stopped = error.get("code") == "cancelled"
                offer.state = "stopped" if stopped else "failed"
                offer.result = (
                    "Stopped; no index was made."
                    if stopped
                    else f"The index was not made: {message}"
                )
                self.view.changed(offer)
            else:
                self._add(Notice(text=message, tone="error"))
            return
        if purpose == "details" and isinstance(pending.item, ToolStep):
            pending.item.loading = False
            pending.item.note = message
            self.view.changed(pending.item)
            self._next_peek()
            self._next_details()
            return
        if method == "approve" and isinstance(pending.item, ApprovalCard):
            pending.item.state, pending.item.answer = "answered", "→ not answered: " + message
            self.view.changed(pending.item)
            return
        if pending.text and method in {"send", "command", "steer"}:
            self._restore(pending.text)
        if method == "send":
            self.task_started = None
            self._close_assistant()
        self._add(Notice(text=message, tone="error"))
        if method == "mode" or purpose in {"model", "approval"}:
            self._request("status", purpose="status")

    def _status_from(self, result: dict) -> None:
        fields = {}
        if isinstance(result.get("mode"), str):
            fields["mode"] = one_line(result["mode"])
        model = result.get("model")
        if isinstance(model, dict) and model.get("model"):
            fields["model"] = one_line(model["model"])
            fields["provider"] = one_line(model.get("provider") or "")
        if isinstance(result.get("approval"), str):
            fields["approval"] = shown_approval(result["approval"], result.get("enforcement"))
        if isinstance(result.get("strict"), bool):
            fields["strict"] = result["strict"]
        if isinstance(result.get("workspace"), str):
            fields["folder"] = folder_label(result["workspace"])
            fields["folder_path"] = one_line(result["workspace"])
        self.view.set_status(**fields)

    def _opened(self, result: dict) -> None:
        if result.get("protocol_version") != PROTOCOL_VERSION:
            self._disconnect(
                "This Gear Fifth runtime does not match the app",
                "Update Gear Fifth so that the app and the runtime come from the same version.",
            )
            return
        self.session_id = str(result.get("session_id") or "") or None
        self.view.current_session = self.session_id
        if isinstance(result.get("workspace"), str):
            self.workspace = Path(result["workspace"])
        self._status_from(result)
        self._opening = result
        if self._request("history", purpose="startup") is None:
            self._disconnect("Gear Fifth could not open this folder", "History could not load.")
            return
        self._wait_for_startup("Loading the conversation")

    def _history(self, result: dict) -> None:
        opening = self._opening
        items = result.get("items") if isinstance(result.get("items"), list) else []
        through = result.get("through_seq")
        if type(through) is int and through >= 0:
            self._history_through = through
        else:
            # Older runtimes identify visible rows but omit the final journal position.
            self._history_through = max(
                (
                    row["seq"]
                    for row in items
                    if isinstance(row, dict) and type(row.get("seq")) is int
                ),
                default=0,
            )
        if result.get("truncated"):
            self._add(
                Notice(text="Showing recent messages; the saved session keeps the full history.")
            )
        for row in items:
            if not isinstance(row, dict):
                continue
            text = str(row.get("text", ""))
            if row.get("role") == "user":
                self._add(UserMessage(text=shown(text)))
                self.history.add(text)
            elif row.get("role") == "assistant":
                self._add(AssistantMessage(text=text))
            elif row.get("role") == "tool":
                match = _HISTORY_TOOL.match(text)
                call_id, status = match.groups() if match else ("", "unknown")
                self._add(
                    ToolStep(
                        call_id=one_line(call_id),
                        line=f"Tool step {one_line(call_id)}".strip(),
                        state="done" if status == "success" else "failed",
                        seq=row.get("seq") if type(row.get("seq")) is int else None,
                    )
                )
            else:
                continue
            if isinstance(row.get("stopped"), str) and row["stopped"]:
                # Where a task stopped before it finished: the last item it left.
                self._add(Notice(text=shown(row["stopped"]), tone="warning"))
        # What the session opens with: lines that only inform, such as what the
        # project gives the model, and warnings.
        lines = [
            (shown(text), "quiet") for text in opening.get("notices") or [] if isinstance(text, str)
        ]
        # What to use now for an option that the three modes replaced, said once.
        replaced = getattr(self.options, "old_option_lines", None) or []
        lines = [(shown(text), "quiet") for text in replaced] + lines
        if replaced:
            self.options.old_option_lines = []
        lines += [(shown(text), "warning") for text in opening.get("warnings") or []]
        if getattr(self.options, "helpers", None) and not self._said_helpers:
            self._said_helpers = True
            lines.insert(0, (HELPERS_FLAG, "quiet"))
        # What the resume found (unknown outcomes, a damaged last log line), in the
        # terminal's words (protocol.resume_notices); once shown, the unknown
        # outcomes are reported with acknowledge, so later resumes need not list them.
        unknown = []
        for notice in opening.get("resume_notices", resume_notices(opening)):
            if isinstance(notice, dict) and isinstance(notice.get("text"), str):
                lines.append((shown(notice["text"]), "warning"))
                if isinstance(notice.get("call_id"), str):
                    unknown.append(notice["call_id"])
        if self.view.items:
            # After a saved conversation, as the terminal prints them after its recap.
            for text, tone in lines:
                self._add(Notice(text=text, tone="info" if tone == "quiet" else "warning"))
        # The saved turns are over: their timelines show folded.
        self.view.finish_turn()
        if not self.view.items:
            # A new session opens on the start screen, with its lines under the
            # question; the conversation begins with the person's first message.
            self._add(
                Welcome(
                    folder=self.view.status.folder,
                    notes=[{"text": text, "tone": tone} for text, tone in lines],
                )
            )
        if unknown:
            self._request("acknowledge", {"uncertain": unknown}, purpose="acknowledge")
        self._opening = {}
        # The modes the runtime offers, before the box takes a message: the runtime
        # answers a message sent meanwhile with "busy".
        if self._request("command", {"text": "/mode"}, purpose="modes") is None:
            self._ready()

    def _ready(self) -> None:
        self._cancel_startup_timer()
        self.ready = True
        self.starting = False
        self.view.set_status(activity="Ready")
        self._sync()
        self.activity.start()
        if self.strict_default and self.new_session and not self.view.status.strict:
            # Strict checks for new sessions, with the runtime's own /strict.
            self._request("command", {"text": "/strict"}, purpose="approval")
        self.refresh_sessions()
        # History names a step only by its call; its saved record says what it did.
        self._details_queue = [
            (step, False) for step in self.view.steps() if step.seq is not None and not step.summary
        ][-DETAILED_STEPS:]
        if not self.new_session:
            # A saved session may have a plan and changed files: the panel's button says so.
            self._peeks = ["changes", "plan"]
        # The working tree's changes, as git reports them, are read for every folder.
        self._peeks.append("git")
        if self.view.work.open:
            self.refresh_work()
        self._next_peek()
        self._next_details()
        self._send_queued()

    def _send_queued(self) -> None:
        """The message the person sent while the runtime started goes now."""
        if self.send_when_ready and self.ready and not self.busy:
            self.send_when_ready = False
            if not self.submit():
                self._sync()

    def _finished(self, report: dict) -> None:
        sources = report.get("docs_sources")
        answer = next(
            (item for item in reversed(self.view.items) if isinstance(item, AssistantMessage)), None
        )
        if isinstance(sources, dict) and answer is not None:
            answer.sources = sources_view(sources)
            self.view.changed(answer)
        self._close_assistant()
        self.task_started = None
        asked_to_stop, self.stopping = self.stopping, False
        if self.approval is not None:
            self.approval.state, self.approval.answer = "answered", "→ not answered: the task ended"
            self.view.changed(self.approval)
            self.approval = None
        self.waiting_since = self.held_since = None
        self.last_report = report
        self.new_session = False
        stop = report.get("stop")
        state = (
            "done"
            if stop == "completed"
            else "failed"
            if stop in {"error", "provider_error", "repeated_failure", "refused"}
            else "stopped"
        )
        text = edited_counts(shown(summary(report)).strip(), *self.edited_lines)
        from ..approval_review import display_path

        changed = [
            one_line(
                display_path(
                    entry.get("path") if isinstance(entry, dict) else entry, self.workspace
                )
            )
            for entry in report.get("changed_files") or []
            if isinstance(entry, (dict, str))
        ]
        self._add(
            Notice(
                text=text,
                tone="outcome",
                state=state,
                parts=text.split(" · "),
                files=[path for path in changed if path][:20],
            )
        )
        self.view.finish_turn()
        self.turn_state = state
        self.view.set_session_state(state)
        if not asked_to_stop:
            # Said by the system when the window is not in front (see webapp).
            words = {"done": "finished", "failed": "failed", "stopped": "stopped"}[state]
            folder = Path(self.workspace).name if self.workspace else "the project"
            self.view.call_attention(f"Task {words} in {folder}", self.view.current_session)
        tokens, window = report.get("context_tokens"), report.get("context_window")
        self.view.set_status(
            context=context_text(report, new_session=False),
            context_tokens=tokens if type(tokens) is int else None,
            context_window=window if type(window) is int and window > 0 else None,
        )
        usage = self.view.work.usage
        usage.record(report)
        self.view.set_work(usage=usage)
        self.refresh_sessions()
        if changed and not (self.view.work.open and self.view.work.view == "changes"):
            self._peek("changes")
        if "git" not in self._peeks:
            self._peeks.append("git")  # commands change the working tree too
        if self._jobs_due or self.view.work.job_rows:
            # Background commands started, or some were listed: their state now.
            self._jobs_due = False
            self._peek("jobs")
        self._next_peek()

    def _command(self, pending: Pending, result: dict) -> None:
        text = shown(result.get("text", "")).rstrip("\n")
        purpose = pending.purpose
        if purpose == "modes":
            modes = [mode for mode in re.findall(r"/mode (\w+)", text) if mode in MODE_ORDER]
            if modes:
                ordered = [mode for mode in MODE_ORDER if mode in modes]
                self.view.set_controls(modes=ordered)
            self._ready()
            return
        if purpose == "context":
            self.view.set_work(context_message="", context_detail=text)
            return
        if purpose in {"model", "approval"}:
            self._add(Notice(text=text, tone="info"))
            self._request("status", purpose="status")
            return
        if result.get("truncated"):
            text += "\n[Output shortened; the saved session keeps the rest.]"
        self._add(CommandResult(command=pending.command, text=text))
        if pending.command.split(" ")[0] == "/jobs" and self.jobs.visible:
            self.jobs.read()
        if result.get("continue", True) is False:
            self.view.emit("quit")
            return
        self._request("status", purpose="status")
        self.refresh_sessions()

    def _details(self, step, result: dict) -> None:
        if not isinstance(step, ToolStep):
            return
        step.loading = False
        data = result.get("data") if isinstance(result.get("data"), dict) else {}
        record = data.get("record") if isinstance(data.get("record"), dict) else {}
        if record.get("tool"):
            step.tool = one_line(record["tool"])
        if isinstance(record.get("capture_truncated"), bool):
            step.capture_truncated = record["capture_truncated"]
        if data.get("action"):
            step.summary = exact(data["action"])
            step.line = tool_line(step.tool, step.summary)
        text = shown(data.get("text", ""))
        step.output = bounded_tail((step.output if data.get("offset") else "") + text)
        step.next_offset = data.get("next_offset") if type(data.get("next_offset")) is int else None
        if step.note and step.state != "failed":
            step.note = ""
        self.view.changed(step)
        self._next_peek()
        self._next_details()

    def _approval(self, request: dict) -> None:
        if not isinstance(request, dict):
            return
        action = request.get("action") if isinstance(request.get("action"), dict) else {}
        call = action.get("call") if isinstance(action.get("call"), dict) else {}
        tool = str(call.get("name") or "tool")
        text = exact(action.get("summary") or "Review this action before you answer.")
        request_id = str(request.get("request_id", request.get("id", "")))
        notes = request.get("notes") if isinstance(request.get("notes"), list) else []
        effects = action.get("effects") if isinstance(action.get("effects"), list) else []
        card = ApprovalCard(
            request_id=request_id,
            call_id=str(call.get("id") or ""),
            tool=one_line(tool),
            title=approval_title(tool, effects),
            line=tool_line(tool, text),
            summary=text,
            change=is_change(tool, text),
            overview=[one_line(line) for line in action_overview(action, self.workspace)],
            notes=[one_line(note) for note in notes[:4]],
            reason=one_line(request.get("reason") or ""),
            details=json.dumps(action, ensure_ascii=True, indent=2, default=str),
            scopes=[
                scope for scope in request.get("scopes", ["once"]) if scope in {"once", "session"}
            ]
            or ["once"],
            grant=bool(action.get("grant")),
            session_covers=session_covers(bool(action.get("grant"))),
            facts=approval_facts(tool, action, self.workspace),
            confirm_yes=confirm_answer(request),
        )
        card.label, card.label_tone = review_label(request)
        card.strict = request.get("strict") is True
        card.confirm = request.get("confirm") is True
        if card.label and card.notes and card.notes[0] == one_line(card.label):
            card.notes = card.notes[1:]
        # The runtime's label line is the first note too; it is shown once.
        card.notes = [
            note
            for note in card.notes
            if not note.startswith(("Cannot be undone", "Could not be checked"))
            and "/undo can put back" not in note
        ]
        if card.confirm:
            card.title = "Are you sure?"
            card.notes = []
        elif card.strict:
            card.notes.append("Strict: a second question follows your yes.")
        self.waiting_since = None
        self._close_assistant()
        self.cards[request_id] = card
        self.approval = card
        self.view.call_attention("Gear Fifth is waiting for your answer", self.view.current_session)
        # Time spent reading a question does not count against the start's deadline.
        self._cancel_startup_timer()
        self._add(card)

    def _new_event_sequence(self, seq: int) -> bool:
        if seq <= self._history_through:
            return False
        # Keep exact intervals so a late first delivery still reaches the view.
        ranges = self._event_ranges
        start = bisect_left(ranges, seq - 1, key=lambda span: span[1])
        stop = start
        low = high = seq
        while stop < len(ranges) and ranges[stop][0] <= seq + 1:
            first, last = ranges[stop]
            if first <= seq <= last:
                return False
            low, high = min(low, first), max(high, last)
            stop += 1
        ranges[start:stop] = [(low, high)]
        if len(ranges) > MAX_EVENT_RANGES:
            del ranges[0]
        return True

    def _event(self, event: dict) -> None:
        if event.get("session") and self.session_id and event["session"] != self.session_id:
            return
        kind = event.get("kind", event)
        if not isinstance(kind, dict):
            return
        name = kind.get("type")
        if not isinstance(name, str):
            return
        seq = event.get("seq")
        if (
            self.session_id
            and event.get("session") == self.session_id
            and kind is not event
            and type(seq) is int
            and seq > 0
            and not self._new_event_sequence(seq)
        ):
            return
        if name == "timelines_changed":
            self.timelines.changed(kind.get("session"))
            return
        moment = event.get("ts_ms") if type(event.get("ts_ms")) is int else None
        if name in {"task_held", "task_resumed", "turn_ended"}:
            self.held_since = self.clock() if name == "task_held" else None
            if name == "task_resumed" and self.waiting_since is not None:
                self.waiting_since = self.clock()
        if name in MODEL_NEXT and self.task_running:
            self.waiting_since = self.clock()
        elif name in {"assistant_delta", "tool_started", "hook_started", "turn_ended"}:
            self.waiting_since = None
        showing_changes = self.view.work.open and self.view.work.view == "changes"
        if name in WORK_EVENTS and showing_changes:
            self.refresh_work()
        if name == "checkpoint_saved":
            self._changes_due = True  # a file is about to change
        elif name in {"files_restored", "conversation_rewound"} or (
            name == "tool_finished" and self._changes_due
        ):
            self._changes_due = False
            if not showing_changes:
                self._peek("changes")
        elif name == "tool_started" and kind.get("tool") == "background":
            self._jobs_due = True
        self.jobs.event(name, kind)
        if name == "docs_progress":
            offer = self.view.find("docs", state="building")
            done, total = kind.get("done"), kind.get("total")
            if offer is not None and type(done) is int and type(total) is int and total > 0:
                current = one_line(kind.get("current") or "")
                offer.progress = f"Reading {total:,} documents… {done:,}/{total:,}" + (
                    f" · {current}" if current else ""
                )
                self.view.changed(offer)
            return
        if name == "model_menu":
            if self.view.models.open:
                menu = menu_view(kind.get("menu"))
                self.view.set_models(menu=menu, loading=menu["filling"], failed=False, message="")
            return
        if name == "assistant_delta":
            self._delta(str(kind.get("text", "")))
        elif name == "plan_updated":
            self._show_plan(kind.get("steps"))
        elif name == "assistant_message":
            if self.assistant is not None and moment is not None:
                self.assistant.time_ms = moment
            content = kind.get("content") if isinstance(kind.get("content"), list) else []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "tool_use":
                    if isinstance(block.get("id"), str):
                        self.calls.setdefault(block["id"], block)
            if not self.streamed:
                for block in content:
                    if isinstance(block, dict) and block.get("type") == "text":
                        self._delta(str(block.get("text", "")))
                if self.assistant is not None:
                    self.assistant.time_ms = moment
            elif self.assistant is not None and any(
                isinstance(block, dict) and block.get("type") == "tool_use" for block in content
            ):
                # A call the model wrote as text and the runtime read: the reply keeps
                # only its words, and the call shows as a normal step.
                final = "".join(
                    str(block.get("text", ""))
                    for block in content
                    if isinstance(block, dict) and block.get("type") == "text"
                )
                if final.strip() != self.assistant.text.strip():
                    if final.strip():
                        self.assistant.text = final
                        self.view.changed(self.assistant)
                    else:
                        self.view.remove(self.assistant)
                        self.assistant = None
            self._close_assistant()
        elif name == "tool_call_requested":
            call = kind.get("call") if isinstance(kind.get("call"), dict) else {}
            if isinstance(call.get("id"), str):
                self.calls[call["id"]] = call
        elif name in {"tool_started", "hook_started"}:
            self._close_assistant()
            tool = str(kind.get("tool") or "check")
            summary_text = exact(kind.get("summary") or tool)
            call = self.calls.get(str(kind.get("call_id") or "")) or {}
            step = ToolStep(
                call_id=str(kind.get("call_id") or ""),
                tool=one_line(tool),
                line=tool_line(tool, summary_text),
                summary=summary_text,
                started_ms=moment,
                arguments=call.get("arguments") if isinstance(call.get("arguments"), dict) else {},
            )
            if step.call_id:
                self.steps[step.call_id] = step
            self._add(step)
        elif name == "tool_output_delta":
            step = self.steps.get(str(kind.get("call_id") or "")) or next(
                (step for step in reversed(self.steps.values()) if step.state == "running"), None
            )
            if step is not None:
                step.output = bounded_tail(step.output + shown(kind.get("chunk", "")))
                self.view.changed(step)
        elif name == "tool_finished":
            self._tool_finished(kind.get("result"), event.get("seq"), moment)
        elif name == "tool_call_rejected":
            self._tool_rejected(kind)
        elif name == "approval_resolved":
            card = self.cards.get(str(kind.get("request_id", "")))
            response = kind.get("response") if isinstance(kind.get("response"), dict) else {}
            if card is not None:
                card.state = "answered"
                card.answer = shown(approval_answer(response, card.line, grant=card.grant))
                if self.approval is card:
                    self.approval = None
                if response.get("decision") != "approve" and card.call_id:
                    # The refusal that follows repeats this answer; it is not shown again.
                    self.declined.add(card.call_id)
                self.view.changed(card)
        elif name == "approval_closed":
            # The question is no longer open: stopped or withdrawn before it was
            # answered, including an undo's or a team worker's question, which leave
            # no approval_resolved here. An answer sent is settled by its reply.
            card = self.cards.get(str(kind.get("request_id", "")))
            if card is not None and card.state == "open":
                card.state = "answered"
                card.answer = shown(approval_answer({"decision": "reject"}, card.line))
                if self.approval is card:
                    self.approval = None
                self.view.changed(card)
        elif name == "user_message":
            sent = next(
                (
                    item
                    for item in reversed(self.view.items)
                    if isinstance(item, UserMessage) and not item.update
                ),
                None,
            )
            if sent is not None and sent.time_ms is None:
                sent.time_ms = moment
                self.view.changed(sent)
            note = attachment_note(kind, self.workspace)
            if note:
                self._add(Notice(text=one_line(note)))
        elif name == "model_retry":
            self._add(Notice(text=shown(retry_notice(kind))))
        elif name == "conversation_compacted" and kind.get("mid_task"):
            # The terminal's line; a summary asked for with /compact has its reply.
            self._add(Notice(text=MID_TASK_SUMMARY))
        elif name == "compaction_failed" and kind.get("by") == "system":
            if notice := compaction_failure_notice(kind):
                self._add(Notice(text=notice, tone="warning"))
        elif name in {"warning", "error", "tdd_progress", "helper_activity"}:
            # The terminal's line (note_text): for a tool call it could not read, not
            # the message meant for the model.
            value = note_text(kind)
            tone = {"warning": "warning", "error": "error"}.get(name, "muted")
            if str(value).startswith("The model wrote its tool call as text"):
                tone = "muted"  # said once per session, quietly
            self._add(Notice(text=shown(value), tone=tone))
        elif name == "turn_ended":
            self._close_assistant()
        elif name == "mode_changed" and isinstance(kind.get("to"), str):
            self.view.set_status(mode=one_line(kind["to"]))
        elif name == "policy_changed" and isinstance(kind.get("approval"), str):
            self.view.set_status(approval=shown_approval(kind["approval"], kind.get("enforcement")))
        elif name == "model_changed" and isinstance(kind.get("to"), dict):
            self.view.set_status(model=one_line(kind["to"].get("model", "")))
            self.view.set_status(context=context_text(None, new_session=False))

    def _delta(self, text: str) -> None:
        if not text:
            return
        if self.assistant is None:
            self.assistant = AssistantMessage(streaming=True)
            self._add(self.assistant)
        self.assistant.text = (self.assistant.text + text)[-ANSWER_TEXT:]
        self.streamed = True
        self.view.changed(self.assistant)

    def _close_assistant(self) -> None:
        if self.assistant is not None:
            self.assistant.streaming = False
            self.view.changed(self.assistant)
        self.assistant = None
        self.streamed = False

    def _tool_finished(self, result, seq, moment=None) -> None:
        if not isinstance(result, dict):
            return
        step = self.steps.get(str(result.get("call_id", "")))
        if step is None:
            return
        error = result.get("error") if isinstance(result.get("error"), dict) else None
        step.state = "done" if result.get("status") == "success" and not error else "failed"
        if step.state == "done" and step.tool in {"edit", "write"}:
            added, removed, whole = edit_counts(step.tool, step.summary)
            before = self.edited_lines
            self.edited_lines = (before[0] + added, before[1] + removed, before[2] and whole)
        if error:
            step.note = one_line(failure_line(result, error)[0])  # the terminal's words
        step.output = bounded_tail(shown(result.get("output", "")))
        step.capture_truncated = result.get("truncated") is True
        step.sandbox = sandbox_lines(result)
        step.seq = seq if type(seq) is int else None
        step.ended_ms = moment
        self.view.changed(step)

    def _tool_rejected(self, kind: dict) -> None:
        call_id = str(kind.get("call_id") or "")
        error = kind.get("error") if isinstance(kind.get("error"), dict) else {}
        call = self.calls.pop(call_id, {})
        if call_id in self.declined and error.get("code") == "approval_rejected":
            # The card above already says it was declined.
            self.declined.discard(call_id)
            return
        self.declined.discard(call_id)
        message = str(error.get("message") or "rejected").split("\n")[0].rstrip(".")
        hint = ""
        if error.get("code") == "mode_forbidden" and self.view.status.mode == "plan":
            hint = "; Build mode allows this"
        told = "" if error.get("code") in {"cancelled", "output_limit"} else " (the model was told)"
        self._close_assistant()
        self._add(
            ToolStep(
                call_id=one_line(call_id),
                tool=one_line(call.get("name") or ""),
                line=one_line(call_label(call, self.workspace)),
                state="not run",
                note=one_line(f"not run: {message}{hint}{told}"),
            )
        )

    def _add(self, item: Item) -> Item:
        if self.view.items and isinstance(self.view.items[0], Welcome) and item.kind != "welcome":
            welcome = self.view.items.pop(0)
            self.view.emit("removed", welcome)
        return self.view.add(item)
