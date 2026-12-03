"""The folder's earlier tasks, as rows for the Activity panel's forecasts (SPEC-2, section 2).

How long an action usually takes, what tends to come after a read or a failed test run,
whether a step was asked and what the person said, and how long the agent works before it
needs the person: the panel learns these from the tasks this folder's saved sessions hold.
``read_in_background`` reads them once, in a thread, when the panel's model meets its
session (terminal_screen.py), and hands them to ``ActivityModel.history``. The reading is
bounded in time and bytes, never raises, and reads only Gear Fifth's own session logs
through the session module's reader; a deleted session is no longer read, so it is
forgotten.

``RowMaker`` makes the rows from one session's events in order, as they come, so the live
model makes the same rows from its own session; ``rows_from_events`` keeps those of the
finished tasks of a saved log. The rows are plain dicts, each with a "type"; ``task`` is
"<session>:<the request's event number>" and ``ts_ms`` is when the thing began:

- step, one per finished tool step and per step the person said no to: tool, subject (the
  action is (tool, subject), the model's "again" key: ``_Step.key``), kind (read, edit, run,
  or other for the model's own bookkeeping), duration_ms (the run, without a question's
  wait; 0 for a no), asked, answer (yes, session, no or ""), exit_code (int or None), failed,
  after (the outcome before it in its task: start, answer, read, edit, run, run_failed,
  test_passed or test_failed; for an asked step, the outcome before its question) and
  permission (ask, auto or sandbox).
- model, one per model turn: model (its name) and duration_ms, from the turn's start (the
  request, a step's end or an answer) to its reply.
- stretch, one per stretch of agent time from one of the person's turns (the request, an
  answer, a resume or a note) to the next time the agent needs them: permission,
  duration_ms and ended_by (question, hold or end). A note starts a new stretch; waits and
  holds lie between stretches, so they are left out. Your own hold or stop is no need: the
  stretch it cuts short gives no row.
- end, one per task: after (its last outcome), stop (as turn_ended says it) and permission.
"""

from __future__ import annotations

import os
import threading
import time
from pathlib import Path

from .activity import INTERNAL_TOOLS, _Step
from .protocol import GearFifthError
from .session import load, read_start, validate_session_id

MAX_TASKS = 200  # the newest finished tasks kept
MAX_FILE_BYTES = 32 << 20  # a larger log is passed over
MAX_TOTAL_BYTES = 64 << 20  # the logs read in all
MAX_SECONDS = 2.0  # no further log is read after this long


class RowMaker:
    """The rows one session's events make, in order: ``feed`` returns the rows an event
    completes. Anything it cannot read is passed over."""

    def __init__(self):
        self.workspace = ""
        self.model = ""
        self.permission = "ask"
        self.calls: dict[str, dict] = {}
        self.task = ""  # the open task's id; "" between tasks
        self._reset()

    def _reset(self):
        self.after = "start"
        self.turn_from: int | None = None  # the model turn's start
        self.stretch_from: int | None = None
        self.stretch_permission = self.permission
        self.steps: dict[str, tuple] = {}  # call id: (step, after, permission)
        self.asked: dict[str, dict] = {}  # call id: its question
        self.questions: dict[str, str] = {}  # request id: call id

    def feed(self, envelope) -> list[dict]:
        try:
            return self._feed(envelope)
        except (AttributeError, KeyError, TypeError, ValueError, IndexError):
            return []

    def _feed(self, envelope: dict) -> list[dict]:
        kind = envelope["kind"]
        name, ts = kind["type"], envelope["ts_ms"]
        if type(ts) is not int:
            return []
        if name == "session_started":
            self.workspace = str(kind.get("workspace") or "")
            self._model(kind.get("model"))
            self._permission(kind)
        elif name == "model_changed":
            self._model(kind.get("to"))
        elif name == "policy_changed" and "approval" in kind:
            self._permission(kind)
        elif name == "user_message":
            self.task = f"{envelope['session']}:{envelope['seq']}"
            self._reset()
            self.turn_from = ts
            self._open(ts)
        elif name in {"session_resumed", "session_forked"}:
            self.task = ""  # a task left open here never ended
        elif name == "tool_call_requested":
            call = kind["call"]
            if isinstance(call.get("id"), str):
                self.calls[call["id"]] = call
        elif self.task:
            handler = getattr(self, "_on_" + str(name), None)
            if handler is not None:
                return handler(kind, ts) or []
        return []

    # ------------------------------------------------------------ the task's events

    def _on_approval_requested(self, kind, ts):
        request = kind["request"]
        action = request["action"]
        call = action.get("call") if isinstance(action.get("call"), dict) else {}
        call_id = str(call.get("id") or "")
        self.questions[str(request["id"])] = call_id
        # Strict mode asks twice: the step keeps its first question.
        self.asked.setdefault(
            call_id,
            {
                "ts": ts,
                "after": self.after,
                "permission": self.permission,
                "tool": str(call.get("name") or ""),
                "summary": str(action.get("summary") or call.get("name") or ""),
                "effects": action.get("effects"),
                "answer": "",
            },
        )
        return self._close(ts, "question")

    def _on_approval_resolved(self, kind, ts):
        question = self.asked.get(self.questions.get(str(kind["request_id"]), ""))
        response = kind.get("response") if isinstance(kind.get("response"), dict) else {}
        if question is not None:
            if response.get("decision") == "approve":
                question["answer"] = "session" if response.get("scope") == "session" else "yes"
            else:
                question["answer"] = "no"
        self.after = "answer"
        self.turn_from = ts
        self._open(ts)

    def _on_tool_started(self, kind, ts):
        call_id = kind["call_id"]
        call = self.calls.get(call_id) or {}
        step = self._step(
            call_id, str(kind["tool"]), str(kind["summary"]), kind["effects"], ts, call
        )
        question = self.asked.get(call_id)
        if question is not None:
            self.steps[call_id] = (step, question["after"], question["permission"])
        else:
            self.steps[call_id] = (step, self.after, self.permission)

    def _on_tool_finished(self, kind, ts):
        result = kind["result"]
        self.turn_from = ts
        entry = self.steps.pop(str(result.get("call_id")), None)
        if entry is None:
            return None
        step, after, permission = entry
        error = result.get("error") if isinstance(result.get("error"), dict) else {}
        if error.get("code") == "cancelled":
            return None  # stopped: no finished step
        code = result.get("exit_code") if type(result.get("exit_code")) is int else None
        failed = result.get("status") != "success" or bool(error) or bool(code)
        if step.tool not in INTERNAL_TOOLS:
            step.failed = failed
            if step.kind == "run" and step.tells:
                self.after = "test_failed" if failed else "test_passed"
            elif step.kind == "run":
                self.after = "run_failed" if failed else "run"
            else:
                self.after = step.kind
        return [self._step_row(step, ts - step.started, code, failed, after, permission)]

    def _on_tool_call_rejected(self, kind, ts):
        call_id = str(kind["call_id"])
        self.turn_from = ts
        question = self.asked.get(call_id)
        error = kind.get("error") if isinstance(kind.get("error"), dict) else {}
        if question is None or question["answer"] != "no" or error.get("code") == "cancelled":
            return None  # only the person's no is a step of theirs; a stop is the task's
        call = self.calls.get(call_id) or {}
        step = self._step(
            call_id,
            question["tool"],
            question["summary"],
            question["effects"],
            question["ts"],
            call,
        )
        return [self._step_row(step, 0, None, False, question["after"], question["permission"])]

    def _on_assistant_message(self, kind, ts):
        rows = []
        if self.turn_from is not None:
            rows.append(
                {
                    "type": "model",
                    "task": self.task,
                    "ts_ms": self.turn_from,
                    "model": self.model,
                    "duration_ms": max(0, ts - self.turn_from),
                }
            )
        self.turn_from = ts
        return rows

    def _on_user_steering(self, kind, ts):
        if kind.get("by") == "user" and "team" not in kind:
            self._open(ts)  # a correction: the stretch is counted from it

    def _on_user_note(self, kind, ts):
        self._open(ts)  # a note tied to a step (SPEC-2, section 4)

    def _on_task_held(self, kind, ts):
        if kind.get("by") == "you":
            self.stretch_from = None  # your own hold is no need: the stretch is no sample
            return []
        return self._close(ts, "hold")

    def _on_task_resumed(self, kind, ts):
        self.turn_from = ts
        self._open(ts)

    def _on_turn_ended(self, kind, ts):
        if kind.get("stop") == "cancelled":
            self.stretch_from = None  # stopped by you: no need, so no sample
        rows = self._close(ts, "end")
        rows.append(
            {
                "type": "end",
                "task": self.task,
                "ts_ms": ts,
                "after": self.after,
                "stop": str(kind.get("stop") or "completed"),
                "permission": self.permission,
            }
        )
        self.task = ""
        return rows

    # ------------------------------------------------------------ helpers

    def _model(self, model) -> None:
        if isinstance(model, dict) and isinstance(model.get("model"), str) and model["model"]:
            self.model = " ".join(model["model"].split())

    def _permission(self, kind) -> None:
        from .policy import approval_mode

        enforcement = kind.get("enforcement")
        self.permission = approval_mode(
            str(kind.get("approval") or ""), enforcement if isinstance(enforcement, dict) else {}
        )

    def _open(self, ts: int) -> None:
        self.stretch_from, self.stretch_permission = ts, self.permission

    def _close(self, ts: int, ended_by: str) -> list[dict]:
        if self.stretch_from is None:
            return []
        row = {
            "type": "stretch",
            "task": self.task,
            "ts_ms": self.stretch_from,
            "permission": self.stretch_permission,
            "duration_ms": max(0, ts - self.stretch_from),
            "ended_by": ended_by,
        }
        self.stretch_from = None
        return [row]

    def _step(self, call_id, tool, summary, effects, ts, call) -> _Step:
        step = _Step(call_id, tool, summary, effects, ts, call.get("arguments"))
        if step.path and self.workspace and step.path.startswith(self.workspace + "/"):
            step.path = step.path[len(self.workspace) + 1 :]  # as the panel names it
        return step

    def _step_row(self, step, duration, code, failed, after, permission) -> dict:
        question = self.asked.get(step.id)
        return {
            "type": "step",
            "task": self.task,
            "ts_ms": step.started,
            "tool": step.tool,
            "subject": step.key[1],
            "kind": "other" if step.tool in INTERNAL_TOOLS else step.kind,
            "duration_ms": max(0, duration),
            "asked": question is not None,
            "answer": question["answer"] if question is not None else "",
            "exit_code": code,
            "failed": failed,
            "after": after,
            "permission": permission,
        }


def rows_from_events(events) -> list[dict]:
    """The rows of a saved log's finished tasks, in order. A forked log's tasks before the
    fork are its parent's, which its own log gives, so they are left out."""
    maker, open_tasks, rows = RowMaker(), {}, []
    for event in events:
        kind = event.get("kind") if isinstance(event, dict) else None
        if isinstance(kind, dict) and kind.get("type") == "session_forked":
            open_tasks, rows = {}, []
        for row in maker.feed(event):
            open_tasks.setdefault(row["task"], []).append(row)
            if row["type"] == "end":
                rows.extend(open_tasks.pop(row["task"]))
    return rows


def folder_rows(home: Path | str, workspace: str, open_session: str = "") -> list[dict]:
    """The rows of the newest MAX_TASKS finished tasks of the sessions saved for
    ``workspace``, oldest task first, without ``open_session``'s. The newest logs are read
    first; a log larger than MAX_FILE_BYTES or one that cannot be read is passed over, and
    the reading stops after MAX_TOTAL_BYTES or MAX_SECONDS."""
    folder = Path(home) / ".gearfifth" / "sessions"
    began = time.monotonic()
    logs = []
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                if not entry.name.endswith(".jsonl") or entry.name[:-6] == open_session:
                    continue
                try:
                    if entry.is_file(follow_symlinks=False):
                        info = entry.stat(follow_symlinks=False)
                        logs.append((info.st_mtime_ns, entry.name, info.st_size))
                except OSError:
                    continue
    except OSError:
        return []
    logs.sort(reverse=True)
    tasks: list[list[dict]] = []
    budget = MAX_TOTAL_BYTES
    for _modified, name, size in logs:
        if len(tasks) >= MAX_TASKS:
            break
        if size > MAX_FILE_BYTES or size > budget:
            continue
        path = folder / name
        start = read_start(path)
        if start is None or start["kind"]["workspace"] != workspace:
            continue
        budget -= size
        try:
            events = load(path)["events"]
        except GearFifthError:
            continue
        by_task: dict[str, list[dict]] = {}
        for row in rows_from_events(events):
            by_task.setdefault(row["task"], []).append(row)
        tasks.extend(by_task.values())
        if time.monotonic() - began > MAX_SECONDS:
            break
    # A task's last row is its end: the newest tasks are those that ended last.
    tasks.sort(key=lambda rows: (rows[-1]["ts_ms"], rows[-1]["task"]))
    return [row for rows in tasks[-MAX_TASKS:] for row in rows]


def read_in_background(home: Path | str, session_id: str, deliver) -> threading.Thread:
    """Read the rows of the folder ``session_id`` works in, without its own, in a thread,
    and give them to ``deliver`` (called in that thread). Nothing it meets is raised: a
    fault leaves the panel without history."""

    def read():
        try:
            folder = Path(home) / ".gearfifth" / "sessions"
            start = read_start(folder / f"{validate_session_id(session_id)}.jsonl")
            if start is None:
                return
            deliver(folder_rows(home, start["kind"]["workspace"], session_id))
        except Exception:  # a fault in a thread would print over the screen
            return

    thread = threading.Thread(target=read, name="gearfifth-activity-history", daemon=True)
    thread.start()
    return thread
