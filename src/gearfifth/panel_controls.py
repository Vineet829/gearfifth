"""What the Activity panel can ask of the runtime: hold and resume a task, one step,
rules, notes, compare, back to a step's files, export, the agent's facts (SPEC-2,
sections 4 and 6).

``PanelControls`` is built in cli.py, where the session's commands and the runtime
live, and handed to the panel (``ActivityPanel.controls``). Every call returns a
``Result`` at once and never raises into the panel: ``ok``, and a short line for the
card in plain words. Work that has to wait, such as a note on its way to the agent,
runs as a task on the session's loop; when it fails later, ``notify`` (when the panel
set one) gets that Result. A call from another thread runs on the session's loop and
is waited for there. The session's rules live in the runtime, whose revision is the
truth; the panel reads them back from hold_rules_changed through its model.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import re
from collections.abc import Callable
from dataclasses import dataclass

from .activity_timeline import launched_job_id
from .protocol import GearFifthError
from .session import validate_session_id
from .signs import FENCE_TRIGGERS, fence_words

NOT_YET = "Not available yet."
NOTHING_RUNNING = "Nothing is running"
QUESTION_OPEN = "A question is open: answer it first"
# How long a call from another thread waits for the session's loop.
LOOP_WAIT_SECONDS = 5.0


@dataclass(frozen=True)
class Result:
    """How a call went: ``ok``, a short line for the card, and what it returns."""

    ok: bool = False
    words: str = NOT_YET
    value: object = None


def _action_fence(rule: dict) -> bool:
    return (
        rule["kind"] == "fence" and rule["action"] == "hold" and rule["subject"] in FENCE_TRIGGERS
    )


def _active_fence(rules: list[dict]) -> bool:
    return any(rule["on"] and _action_fence(rule) for rule in rules)


def rule_words(rule: dict) -> str:
    """A rule as the Rules page says it, after "Holds"."""
    kind, subject, value = rule["kind"], rule.get("subject") or "", rule.get("value")
    phrases = {
        "next_command": "before the next command",
        "command_again": f"before {subject} runs again",
        "change_file": f"before any change to {subject}",
        "change_folder": f"before any change in {subject}",
        "fails": f"when {subject or 'a test run'} fails {value or 2} times",
        "consecutive_fails": f"when {subject} fails {value} times in a row",
        "sign": f"when it is {subject or 'slipping or going in circles'}",
        "new": "before something new",
        "helper_start": "before a helper starts",
        "helper_back": "when a helper comes back",
        "forecast_step": f"before {subject or 'this forecast step'}",
        "before_end": "before it finishes",
        "fence": fence_words(subject),
        "budget_time": f"after {value} ms of agent time",
        "budget_steps": f"after {value} steps",
        "budget_calls": f"after {value} model calls",
        "budget_context": f"at {value}% of the context",
        "untested": f"at {value} changed files with no test run",
    }
    return phrases.get(kind, kind)


def _words(error: BaseException) -> str:
    if isinstance(error, GearFifthError):
        if error.code == "busy":
            return NOTHING_RUNNING
        if error.code == "session_closed":
            return "The session is not open"
        return error.message
    return f"That did not work ({type(error).__name__})"


def _note_message(step: str, text: str) -> str:
    words = " ".join(str(text or "").split())
    about = " ".join(str(step or "").split())
    return f"[Note from you{' about ' + about if about else ''}] {words}" if words else ""


class PanelControls:
    """The panel's way to the runtime. ``runtime`` is the session's runtime (its
    ``hold``, ``resume``, ``step``, ``apply_rules``, ``steer``, ``agent_facts`` and
    ``export_task``), ``commands`` the session's slash commands."""

    def __init__(self, runtime=None, commands=None, *, loop=None, notify=None):
        self.runtime = runtime
        self.commands = commands
        # The panel's card line for a Result that comes later (a note that failed).
        self.notify: Callable[[Result], None] | None = notify
        try:
            self._loop = loop or asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None
        self._tasks: set[asyncio.Task] = set()
        self._job_receipts: dict[tuple[str, str, str], tuple[int, str | None]] = {}
        self._timeline_cache: Result | None = None
        self._timeline_loading = False
        self._timeline_changing = False

    # ------------------------------------------------------------------ plumbing

    def _session_open(self, session_id) -> bool:
        return bool(
            isinstance(session_id, str)
            and session_id
            and self.runtime is not None
            and not getattr(self.runtime, "_closed", False)
            and getattr(getattr(self.runtime, "session", None), "id", None) == session_id
        )

    def _task_problem(self, task_seq, session_id) -> str:
        if (
            type(task_seq) is not int
            or task_seq <= 0
            or not self._session_open(session_id)
            or self.runtime.current_task_seq() != task_seq
        ):
            return "This task is no longer running"
        if self.runtime.question_open():
            return QUESTION_OPEN
        terminal = getattr(self.commands, "terminal", None)
        stopping = getattr(terminal, "active_cancel", None)
        return "The task is stopping" if stopping is not None and stopping.is_set() else ""

    def can_control_task(self, task_seq: int, session_id: str) -> bool:
        """The inspector can act only on its still-live turn, outside an approval."""
        return not self._task_problem(task_seq, session_id)

    def hold_requested(self, task_seq: int, session_id: str) -> bool:
        """Whether a hold was really requested and the matching task has yet to reach it."""
        return (
            self.can_control_task(task_seq, session_id) and self.runtime.agent.holds.pending_request
        )

    def _run(self, work: Callable[[], Result]) -> Result:
        """``work`` on the session's loop: here when this is that loop, else waited for."""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        loop = self._loop
        if loop is None or running is loop or loop.is_closed() or not loop.is_running():
            return self._safely(work)
        done: concurrent.futures.Future = concurrent.futures.Future()
        loop.call_soon_threadsafe(lambda: done.set_result(self._safely(work)))
        try:
            return done.result(timeout=LOOP_WAIT_SECONDS)
        except Exception:
            return Result(False, "The session did not answer in time")

    def _safely(self, work: Callable[[], Result]) -> Result:
        if self.runtime is None:
            return Result(False, "The session is not open")
        try:
            return work()
        except Exception as error:
            return Result(False, _words(error))

    def _later(self, coroutine) -> None:
        """Run ``coroutine`` as a task; when it fails, tell the panel in a card line."""
        task = asyncio.get_running_loop().create_task(coroutine)
        self._tasks.add(task)

        def finished(task: asyncio.Task) -> None:
            self._tasks.discard(task)
            if task.cancelled() or task.exception() is None or self.notify is None:
                return
            try:
                self.notify(Result(False, _words(task.exception())))
            except Exception:
                pass  # the panel's card line never stops the session

        task.add_done_callback(finished)

    # --------------------------------------------------------------- holding

    def hold(self) -> Result:
        """Hold the task at its next stop point (task_held follows)."""

        def work() -> Result:
            if not self.runtime.task_running():
                return Result(False, NOTHING_RUNNING)
            if self.runtime.question_open():
                return Result(False, QUESTION_OPEN)
            self.runtime.hold()
            return Result(True, "Holds once the running step ends.")

        return self._run(work)

    def resume(self) -> Result:
        """Let a held task go on (task_resumed, how: go_on)."""

        def work() -> Result:
            holds = self.runtime.agent.holds if self.runtime.agent is not None else None
            if holds is None or (holds.held is None and not holds.requested):
                return Result(False, "Nothing is held")
            self.runtime.resume()
            return Result(True, "Going on.")

        return self._run(work)

    def step(self) -> Result:
        """Let a held task take one step, then hold again (task_resumed, how: one_step)."""

        def work() -> Result:
            if not self.runtime.task_running():
                return Result(False, NOTHING_RUNNING)
            if self.runtime.question_open():
                return Result(False, QUESTION_OPEN)
            self.runtime.step()
            return Result(True, "One step, then it holds again.")

        return self._run(work)

    def control_step(
        self, action: str, task_seq: int, session_id: str, hold_seq: int | None = None
    ) -> Result:
        """Apply a hold control only while its originating turn and state still match."""

        def work() -> Result:
            problem = self._task_problem(task_seq, session_id)
            if problem:
                return Result(False, problem)
            holds = self.runtime.agent.holds
            if hold_seq is not None:
                boundary = next(
                    (
                        event
                        for event in reversed(self.runtime.session.events)
                        if event["kind"]["type"]
                        in {"task_held", "task_resumed", "user_message", "turn_ended"}
                    ),
                    None,
                )
                if (
                    type(hold_seq) is not int
                    or not holds.waiting_for_release
                    or not boundary
                    or boundary["seq"] != hold_seq
                    or boundary["kind"]["type"] != "task_held"
                ):
                    return Result(False, "That hold has already ended")
            if action == "hold":
                if holds.held is not None or holds.requested:
                    return Result(False, "A hold is already active or requested")
                return self.hold()
            if action == "step":
                if not holds.waiting_for_release or holds.credits:
                    return Result(False, "The task is not waiting at a hold")
                return self.step()
            if action == "resume":
                if holds.held is not None and not holds.waiting_for_release:
                    return Result(False, "That hold has already ended")
                return self.resume()
            return Result(False, "Unknown task control")

        return self._run(work)

    def stop_task(self, task_seq: int, session_id: str) -> Result:
        def work() -> Result:
            problem = self._task_problem(task_seq, session_id)
            if problem:
                return Result(False, problem)
            self.runtime.stop_task(task_seq)
            terminal = getattr(self.commands, "terminal", None)
            if getattr(terminal, "active_cancel", None) is not None:
                terminal.request_stop()
            return Result(True, "Stopping the current task")

        return self._run(work)

    # ----------------------------------------------------------------- rules

    def set_rules(self, rules: list[dict]) -> Result:
        """Replace the holding rules (dicts: id, kind, subject, action, value, on); the
        value is the new revision (hold_rules_changed follows)."""
        return self._run(lambda: Result(True, "Rules saved.", self.runtime.apply_rules(rules)))

    def add_rule(
        self, kind: str, subject: str = "", value: int | None = None, *, action="hold"
    ) -> Result:
        """Save a stop or a limit notification and return its id and revision."""

        def work() -> Result:
            rules, revision = self.runtime.hold_rules()
            if kind == "fence" and subject in FENCE_TRIGGERS:
                if _active_fence(rules):
                    return Result(False, "Turn off the current fence before adding another.")
                if any(_action_fence(rule) and rule["subject"] == subject for rule in rules):
                    return Result(False, "Turn on the saved fence in Rules.")
            taken = {rule["id"] for rule in rules}
            # A delayed remove must not apply to a newly added rule of the same kind.
            number = max(revision, len(rules)) + 1
            while f"{kind}-{number}" in taken:
                number += 1
            rule = {"id": f"{kind}-{number}", "kind": kind, "subject": subject or ""}
            rule.update(action=action, on=True)
            if value is not None:
                rule["value"] = value  # else the kind's own default, such as 2 for fails
            if kind not in ("next_command", "before_end") and any(
                (r["kind"], r["subject"], r["value"], r["action"])
                == (kind, rule["subject"], value, action)
                for r in rules
            ):
                return Result(False, "This rule is already in Rules.")
            revision = self.runtime.apply_rules([*rules, rule])
            kept = self.runtime.hold_rules()[0][-1]
            return Result(
                True,
                "Notification saved." if action == "tell" else f"Holds {rule_words(kept)}.",
                {"id": rule["id"], "revision": revision},
            )

        return self._run(work)

    def toggle_rule(self, rule_id: str) -> Result:
        """Turn a rule off, or on again; the value is the new revision."""

        def work() -> Result:
            rules, _ = self.runtime.hold_rules()
            rule = next((rule for rule in rules if rule["id"] == rule_id), None)
            if rule is None:
                return Result(False, "No such rule")
            if not rule["on"] and _action_fence(rule) and _active_fence(rules):
                return Result(False, "Turn off the current fence before enabling another.")
            rule["on"] = not rule["on"]
            revision = self.runtime.apply_rules(rules)
            state = "On" if rule["on"] else "Off"
            if rule["action"] == "tell":
                return Result(True, "Notification " + state.lower() + ".", revision)
            return Result(True, f"{state}: holds {rule_words(rule)}.", revision)

        return self._run(work)

    def remove_rule(self, rule_id: str) -> Result:
        """Remove a rule; the value is the new revision."""

        def work() -> Result:
            rules, _ = self.runtime.hold_rules()
            rule = next((rule for rule in rules if rule["id"] == rule_id), None)
            if rule is None:
                return Result(False, "No such rule")
            revision = self.runtime.apply_rules([item for item in rules if item is not rule])
            if rule["action"] == "tell":
                return Result(True, "Notification removed.", revision)
            return Result(True, f"Removed: holds {rule_words(rule)}.", revision)

        return self._run(work)

    # ----------------------------------------------------------------- notes

    def note(self, step: str, text: str, at: str = "next") -> Result:
        """A note to the agent about ``step`` (its time and sentence, such as "0:22,
        Edited names.py +14 −9"). For now it goes as a correction: the agent reads it
        before its next step. ``at`` ("next" or "forecast") is kept for later."""

        def work() -> Result:
            message = _note_message(step, text)
            if not message:
                return Result(False, "A note needs words")
            if at not in {"next", "forecast"}:
                return Result(False, "A note goes with the next step or a forecast step")
            if not self.runtime.task_running():
                return Result(False, NOTHING_RUNNING)
            self._later(self.runtime.steer(message))
            return Result(
                True,
                "Sent to the agent as a correction; it reads it before its next step.",
                {"text": message, "at": at},
            )

        return self._run(work)

    async def note_step(self, task_seq: int, session_id: str, about: str, text: str) -> Result:
        """Check the originating turn when the note is actually received by the agent."""
        owner = self._loop
        if owner is not None and owner is not asyncio.get_running_loop():
            if not owner.is_running():
                return Result(False, "The session is not open")
            delivery = self.note_step(task_seq, session_id, about, text)
            try:
                future = asyncio.run_coroutine_threadsafe(delivery, owner)
            except RuntimeError:
                delivery.close()
                return Result(False, "The session is not open")
            return await asyncio.wrap_future(future)
        problem = self._task_problem(task_seq, session_id)
        if problem:
            return Result(False, problem)
        message = _note_message(about, text)
        if not message:
            return Result(False, "A note needs words")
        try:
            receipt = await self.runtime.steer(message)
        except GearFifthError as error:
            return Result(False, _words(error))
        return Result(True, "Note queued for the next step", receipt)

    # --------------------------------------------------------- background jobs

    def _job_owner(self, job_id, call_id, session_id) -> str | None:
        """Verify the exact background start and job receipt in this session's own history."""
        if (
            not self._session_open(session_id)
            or not isinstance(call_id, str)
            or not call_id
            or not isinstance(job_id, str)
            or not re.fullmatch(r"job-[A-Za-z0-9_-]{12}", job_id)
        ):
            return None
        identity = (session_id, job_id, call_id)
        size = len(self.runtime.session.events)
        cached = self._job_receipts.get(identity)
        if cached is not None and (cached[1] is not None or cached[0] == size):
            return cached[1]
        matched = False
        for event in reversed(self.runtime.session.events):
            kind = event["kind"]
            name = kind["type"]
            if name == "session_forked":
                break  # A fork copies its parent's records; it did not launch those processes.
            if event.get("session") != session_id:
                continue
            if name == "tool_finished":
                result = kind.get("result")
                if isinstance(result, dict) and result.get("call_id") == call_id:
                    matched = launched_job_id(result) == job_id
            elif name == "tool_started" and kind.get("call_id") == call_id:
                if matched and kind.get("tool") == "background":
                    fingerprint = kind.get("fingerprint")
                    fingerprint = fingerprint if isinstance(fingerprint, str) else ""
                    self._job_receipts[identity] = (size, fingerprint)
                    return fingerprint
                matched = False
            elif name == "tool_call_requested":
                call = kind.get("call")
                if isinstance(call, dict) and call.get("id") == call_id:
                    matched = False
        self._job_receipts[identity] = (size, None)
        return None

    def owns_job(self, job_id: str, call_id: str, session_id: str) -> bool:
        return self._job_owner(job_id, call_id, session_id) is not None

    async def stop_job(self, job_id: str, call_id: str, session_id: str) -> Result:
        """Stop a confirmed live job through its existing supervisor, off the input loop."""
        fingerprint = self._job_owner(job_id, call_id, session_id)
        if fingerprint is None:
            return Result(False, "This session did not launch that background job")
        store = self.runtime.tools.jobs

        def stop() -> Result:
            info = store.get(job_id)
            if (
                info.get("id") != job_id
                or (info.get("call_id") and info["call_id"] != call_id)
                or (fingerprint and info.get("fingerprint") and info["fingerprint"] != fingerprint)
            ):
                return Result(False, "The job does not match this launch")
            if info.get("state") == "unknown":
                return Result(False, "The background job's outcome is unknown")
            if info.get("state") not in {"starting", "running"}:
                return Result(False, "The background job has already ended")
            if not info.get("active") or info.get("stop_requested"):
                return Result(False, "The job is stopping or no longer active")
            if not self._session_open(session_id):
                return Result(False, "The session is not open")
            result = store.stop(job_id)
            if result.get("state") == "cancelled":
                return Result(True, "Background job stopped")
            if result.get("state") in {"starting", "running"}:
                if result.get("stop_requested"):
                    return Result(True, "Background job stop requested")
                return Result(False, "The job is still active with no confirmed stop")
            if result.get("state") == "unknown":
                return Result(False, "The background job's outcome is unknown")
            return Result(False, "The job ended before its stop was confirmed")

        try:
            return await asyncio.to_thread(stop)
        except (GearFifthError, OSError) as error:
            return Result(False, _words(error))

    # --------------------------------------------------------------- phase 3

    async def step_details(self, result_seq: int) -> Result:
        """Read one saved result by its journal event number."""
        if self.runtime is None:
            return Result(False, "The session is not open")
        try:
            page = await self.runtime.inspect_async("details", event_seq=result_seq)
        except GearFifthError as error:
            return Result(False, error.message)
        return Result(True, "", page["data"])

    async def step_preview(self, result_seq: int) -> Result:
        """An optional excerpt should never interrupt reading or replace a user action."""
        read = getattr(self.runtime, "inspect_async", None)
        if read:
            for delay in (0, 0.1, 0.3):
                await asyncio.sleep(delay)
                try:
                    page = (await read("details", event_seq=result_seq))["data"]
                except GearFifthError as error:
                    if error.code == "busy":
                        continue
                    break
                record = page.get("record", {})
                excerpt = page.get("failure_excerpt")
                if record.get("event_seq") == result_seq and isinstance(excerpt, str):
                    return Result(True, value=(excerpt, bool(record.get("capture_truncated"))))
                break
        return Result(True)

    async def compare(self, seq: int) -> Result:
        """The files as they were at event ``seq`` against now: a list of {path, added,
        removed, new, gone}."""
        return Result()

    async def show_compare(self, seq: int, path: str) -> Result:
        """Show ``path``'s change since event ``seq`` in the conversation."""
        return Result()

    async def restore_plan(self, seq: int) -> Result:
        """What putting the files back to event ``seq`` would do: {files, lost,
        uncovered, running}; nothing changes."""
        return Result()

    async def restore_to(self, seq: int) -> Result:
        """Put the files back to event ``seq`` (files_restored follows, with its step)."""
        return Result()

    # ------------------------------------------------------- record and facts

    def timeline_graph(self) -> Result | None:
        """Return the last graph immediately. Only one background refresh may run at a time."""

        def request():
            session_id = getattr(self.runtime.session, "id", None)
            recorder = getattr(self.runtime.agent, "timelines", None)
            if not self._session_open(session_id) or recorder is None:
                return Result(False, "Timelines are unavailable for this session")
            if not self._timeline_loading:
                try:
                    asyncio.get_running_loop()
                except RuntimeError:
                    return self._timeline_cache or Result(False, "Timelines need an active session")
                self._timeline_loading = True
                self._later(self._load_timeline_graph(session_id, recorder))
            return self._timeline_cache

        return self._run(request)

    def timeline_progress(self) -> str:
        """Read only live memory while the first snapshot is being built."""
        recorder = getattr(getattr(self.runtime, "agent", None), "timelines", None)
        if recorder is None or not self._timeline_loading or recorder.scope_issue:
            return ""
        if recorder.refresh_on_open and not recorder.error:
            if getattr(self.runtime.agent, "_busy", False):
                return "Waiting for the running action to finish."
            return "Saving the starting workspace…"
        return ""

    def has_step_checkpoints(self) -> bool:
        recorder = getattr(getattr(self.runtime, "agent", None), "timelines", None)
        return bool(recorder and recorder.branch and recorder.branch["head"])

    async def _load_timeline_graph(self, session_id, recorder) -> None:
        from .timelines import TIMELINE_ERRORS

        try:
            issue = recorder.scope_issue
            if (
                self._timeline_cache is None
                and recorder.refresh_on_open
                and recorder.branch
                and recorder.branch["head"]
            ):
                # A large workspace can take time to refresh on resume. Its previous history
                # is usable throughout, including for forks from another branch's checkpoint.
                saved = await asyncio.to_thread(recorder.index.graph, session_id)
                self._publish_graph(session_id, Result(True, "", saved))
            if not issue:
                try:
                    await recorder.start(
                        idle=not getattr(self.runtime.agent, "_busy", False)
                        and not self.runtime.task_running()
                    )
                except TIMELINE_ERRORS as error:
                    recorder.failed(error)
                if recorder.error:
                    issue = f"Could not save the workspace. {recorder.error}"
            graph = await asyncio.to_thread(recorder.index.graph, session_id)
            graph = await recorder.live_heads(graph)
            runs = getattr(getattr(self.commands, "terminal", None), "timeline_runs", None)
            if runs is not None:
                graph = {
                    **graph,
                    "heads": [
                        {**head, **(runs.describe(head["session"]) or {})}
                        for head in graph["heads"]
                    ],
                }
            if issue:
                graph = {**graph, "issue": issue, "scope_blocked": bool(recorder.scope_issue)}
            result = Result(True, "", graph)
        except Exception as error:
            message = (
                error.message
                if isinstance(error, GearFifthError)
                else str(error) or type(error).__name__
            )
            previous = self._timeline_cache.value if self._timeline_cache else None
            graph = (
                previous
                if isinstance(previous, dict)
                else {"current": session_id, "nodes": [], "heads": []}
            )
            result = Result(
                False, message, {**graph, "issue": f"Could not load the timeline. {message}"}
            )
        finally:
            self._timeline_loading = False
        self._publish_graph(session_id, result)

    def _publish_graph(self, session_id, result):
        if self._session_open(session_id) and self._timeline_cache != result:
            self._timeline_cache = result
            if self.notify is not None:
                self.notify(result)

    async def save_timeline_checkpoint(self) -> Result:
        """Capture the current working state, regardless of which graph node is selected."""
        source = getattr(getattr(self.runtime, "session", None), "id", None)
        if not self._session_open(source):
            return Result(False, "The timeline session is no longer open")
        if self._timeline_changing:
            return Result(False, "A timeline action is already in progress")
        self._timeline_changing = True
        try:
            node = await self.runtime.agent.save_timeline_checkpoint(label=None)
            return Result(True, "Checkpoint saved", node)
        except Exception as error:
            return Result(
                False, error.message if isinstance(error, GearFifthError) else _words(error)
            )
        finally:
            self._timeline_changing = False

    async def checkpoint_steps(self, node_id: str, *, grouped=False) -> Result:
        session = getattr(getattr(self.runtime, "session", None), "id", None)
        recorder = getattr(getattr(self.runtime, "agent", None), "timelines", None)
        if not recorder or not self._session_open(session):
            return Result(False, "This timeline session is no longer open")
        try:
            value = await asyncio.to_thread(
                recorder.index.checkpoint_steps, session, node_id, grouped=grouped
            )
            return Result(True, "", value)
        except (GearFifthError, OSError, ValueError) as error:
            return Result(False, str(error))

    async def timeline_changes(self, before: str, after: str, path: str | None = None) -> Result:
        """Inspect saved branch results without accessing either working folder."""
        from .timelines import TIMELINE_ERRORS

        session = getattr(getattr(self.runtime, "session", None), "id", None)
        recorder = getattr(getattr(self.runtime, "agent", None), "timelines", None)
        if not self._session_open(session) or recorder is None:
            return Result(False, "The timeline session is no longer open")
        try:
            data = await asyncio.to_thread(
                recorder.index.timeline_changes, session, before, after, path
            )
        except TIMELINE_ERRORS as error:
            return Result(False, str(error))
        if not self._session_open(session):
            return Result(False, "The timeline session changed while opening the comparison")
        return Result(True, "", data)

    async def step_checkpoint(
        self, session: str, first: int, last: int, *, fork_before=False
    ) -> Result:
        """Resolve the selected step on its own lineage, including a fork's inherited steps."""
        from .timeline_steps import step_checkpoints

        recorder = getattr(getattr(self.runtime, "agent", None), "timelines", None)
        if not recorder or not self._session_open(session):
            return Result(False, "This step belongs to another session")
        try:
            graph = await asyncio.to_thread(recorder.index.graph, session)
            points = step_checkpoints(graph, first, last)
            target = points["before"] if fork_before else points["after"]
            if target is None:
                if not graph["nodes"]:
                    return Result(
                        False,
                        recorder.scope_issue
                        or "No checkpoints were recorded for this session. Open Timelines to start recording.",
                    )
                return Result(
                    False,
                    "There is no saved checkpoint before this step."
                    if fork_before
                    else "There is no saved checkpoint covering this step yet.",
                )
            if not self._session_open(session):
                return Result(False, "This step belongs to another session")
            child = None
            if fork_before:
                result = await self.fork_timeline(target)
                if not result.ok:
                    return result
                child = result.value
                graph = await asyncio.to_thread(recorder.index.graph, session)
            return Result(
                True,
                "Forked before this step." if child else "",
                {"graph": graph, "point": target, "child": child},
            )
        except (GearFifthError, OSError, ValueError) as error:
            return Result(False, str(error))

    async def control_timeline(self, session_id, action, task_seq, instance) -> Result:
        recorder = getattr(getattr(self.runtime, "agent", None), "timelines", None)
        if recorder is None or not self._session_open(recorder.session.id):
            return Result(False, "The timeline session is no longer open")
        try:
            reply = await recorder.control_timeline(session_id, action, task_seq, instance)
            return Result(True, reply["message"], reply)
        except (GearFifthError, OSError, ValueError) as error:
            return Result(False, str(error))

    async def fork_timeline(self, node_id: str, *, switch: bool = False) -> Result:
        """Fork the exact checkpoint. A rewind also opens the new branch after checkout."""
        return await self._change_timeline(node_id, fork=True, switch=switch)

    async def open_timeline(self, session_id: str) -> Result:
        """Open an existing head in this graph, preserving a draft in the current prompt."""
        return await self._change_timeline(session_id, fork=False, switch=True)

    def prepare_timeline_task(self, target: str, action: str) -> Result:
        """Open the composer for a checkpoint or an existing branch."""

        def work():
            source = self.runtime.session.id
            terminal = getattr(self.commands, "terminal", None)
            cached = getattr(self._timeline_cache, "value", None)
            if (
                not isinstance(cached, dict)
                or cached.get("current") != source
                or not self._session_open(source)
            ):
                return Result(False, "Refresh the branch list first")
            if action == "start":
                if not any(point["id"] == target for point in cached["nodes"]):
                    return Result(False, "Choose a saved checkpoint from this graph")
                if getattr(terminal, "timeline_runs", None) is None:
                    return Result(False, "Start a parallel agent from the terminal")
            else:
                head = next((h for h in cached["heads"] if h["session"] == target), None)
                if head is None or source == target:
                    return Result(False, "Choose another branch from this timeline graph")
                if action == "review":
                    runs = getattr(terminal, "timeline_runs", None)
                    if not runs or not (runs.describe(target) or {}).get("can_review"):
                        return Result(False, "This approval is no longer waiting")
                elif (
                    action != "assign"
                    or not head.get("can_assign", True)
                    or head["status"] not in ("saved", "parked")
                ):
                    return Result(False, "Choose a parked branch to assign a task")
            if (
                action == "review"
                and self.runtime.task_running()
                or not terminal
                or not terminal.prepare_timeline_command(source, target, action)
            ):
                return Result(False, "Finish the active prompt before opening this branch action")
            return Result(
                True,
                {"start": "", "assign": "Enter the branch task", "review": "Opening approval"}[
                    action
                ],
            )

        return self._run(work)

    async def _change_timeline(self, target, *, fork, switch) -> Result:
        source = getattr(getattr(self.runtime, "session", None), "id", None)
        recorder = getattr(getattr(self.runtime, "agent", None), "timelines", None)
        if not self._session_open(source) or recorder is None:
            return Result(False, "The timeline session is no longer open")
        if self._timeline_changing:
            return Result(False, "A timeline action is already in progress")
        if not fork and target == source:
            return Result(True, "Current timeline", source)

        terminal = getattr(self.commands, "terminal", None)
        prompt = None
        if switch:
            if (
                self.runtime.task_running()
                or terminal is None
                or not terminal.timeline_prompt_ready(source)
            ):
                return Result(False, "Switch timelines when the current session is idle")
            prompt = terminal.input_task

        self._timeline_changing = True
        child = None
        try:
            if fork:
                child = target = await asyncio.to_thread(recorder.index.fork, source, target)
                if not switch:
                    return Result(True, "Fork saved in Branches", child)
            validate_session_id(target)
            issue = await asyncio.to_thread(self._prepare_timeline, recorder.index, source, target)
            if not issue:
                if (
                    self._session_open(source)
                    and not self.runtime.task_running()
                    and terminal.queue_timeline_session(source, target, prompt=prompt)
                ):
                    return Result(True, "Opening timeline", target)
                issue = "The active prompt changed before the timeline could open"
        except Exception as error:
            issue = error.message if isinstance(error, GearFifthError) else _words(error)
        finally:
            self._timeline_changing = False
        return Result(False, ("Fork saved in Branches. " if child else "") + issue, child)

    @staticmethod
    def _prepare_timeline(index, source, target) -> str:
        """Validate membership and build a parked checkout away from the terminal loop."""
        from .runtime_settings import session_open_elsewhere

        owner, chosen = index.branch(source), index.branch(target)
        if not owner or not chosen or owner["family"] != chosen["family"]:
            return "Choose a branch from this timeline graph"
        path = index.sessions / (target + ".jsonl")
        if not path.is_file():
            return "The saved session for this timeline is unavailable"
        if session_open_elsewhere(path):
            return "This timeline is open in another terminal"
        index.ensure_workspace(target)
        return ""

    def export_task(self, task_seq: int) -> Result:
        """Write the task's record beside the session (a 0600 file); the value is its path."""

        def work() -> Result:
            path = self.runtime.export_task(task_seq)
            return Result(True, f"Saved this task's record: {path}", path)

        return self._run(work)

    def agent_facts(self) -> Result:
        """Read the current agent configuration without changing it."""
        return self._run(lambda: Result(True, "", self.runtime.agent_facts()))
