"""A session's activity as the packets of the ``activity`` method, which a frontend draws.

``ActivityFeed`` owns the model the terminal's panel draws from, feeds it each of the
session's events once, and says what changed since a view was last told. It has no Qt and
no loop: the server (server_activity.py) decides when. Events and words pass
``redact_records`` as the conversation's do.
"""

from __future__ import annotations

import json
import re
import time
from collections import deque
from operator import is_not

from . import activity_chapters, signs
from .activity import ActivityModel
from .activity_timeline import _dict, _word
from .presentation import sanitize
from .providers.common import redact_records
from .work_panel import in_steps

ROWS = 400  # a packet's rows, at most
PACKET_BYTES = 512 * 1024
EARLIER_BYTES = 128 * 1024  # the earlier tasks in it; the newest stay
COMMAND_CHARACTERS = 240
SENTENCE_CHARACTERS = 240  # of the words beside the rows
SENTENCES = 50  # of one list of them
# A task of more tool calls than this has its snapshot part taken beside the loop.
LONG_TASK = 500
# The snapshot part is taken again no sooner than this many times its own duration.
SNAPSHOT_REST = 20
COMMANDS = {"shell", "background"}
# After these the level (or a pause point) can be another one: the snapshot is taken at once.
LEVEL_EVENTS = {
    "user_message",
    "turn_ended",
    "approval_requested",
    "approval_resolved",
    "task_held",
    "task_resumed",
    "hold_rules_changed",
}
# Phases that begin a step or stand within it, and notes about one that is over: the step
# did not end with them.
NOT_ENDS = {
    "Proposed",
    "Queued",
    "Started",
    "Requested",
    "Request sent",
    "First response text",
    "First output",
    "Subagent activity",
    "Job created",
    "Process started",
    "Shortened result for model",
    "Outcome unconfirmed on resume",
    "Interruption found on resume",
}
# The marks the terminal draws in a snapshot's words.
_MARKS = re.compile("[▀-▟■□▬▮▰▱✗✓≈↺⎿⚙]")


def shown(text: str) -> str:
    """Text as a frontend may show it."""
    text = redact_records(text)
    return text if text.isprintable() else redact_records(sanitize(text))


def short(text: str) -> str:
    return text if len(text) <= SENTENCE_CHARACTERS else text[: SENTENCE_CHARACTERS - 1] + "…"


def words(text: str) -> str:
    """A snapshot's sentence, without the terminal's marks."""
    return short(shown(" ".join(_MARKS.sub("", text).split())))


def ended_at(step) -> int | None:
    """When a step that is over ended, or None when its phases do not say it."""
    for phase in reversed(step.phases if not step.running else ()):
        if phase.label not in NOT_ENDS and not phase.label.startswith("Preparing model request "):
            return phase.at_ms
    return None


def command_line(command) -> str:
    """A command's first line, as the model names it, at most COMMAND_CHARACTERS long."""
    line = _word(command).strip().split("\n", 1)[0]
    return " ".join(line.split())[:COMMAND_CHARACTERS]


def encoded_bytes(value) -> int:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return len(text.encode(errors="backslashreplace"))


class View:
    """What one frontend follows (the latest task, or an earlier one) and was told so far."""

    def __init__(self, number: int, task: int | None = None):
        self.number, self.task = number, task
        self.restart()

    def restart(self) -> None:
        self.begun = False
        self.timeline = self.steps = None
        self.sent: list = []  # by index, the step the frontend holds
        self.more = False  # rows wait for another packet
        self.told: dict = {}


class ActivityFeed:
    """One session's record."""

    def __init__(self, session):
        self.session = session
        self.model = ActivityModel()
        self.timelines: list = []  # each task's, oldest first
        self.fed = 0  # how many of the journal's events the model has
        self.ready = False
        # Transient events that came during the replay, each with its place in the journal.
        self._waiting: deque = deque()
        self._last = ""
        # A call's command by its request's event number; the newest reply's by call ID.
        self._commands: dict[int, str] = {}
        self._proposed: dict[str, str] = {}
        self._jobs: set[str] = set()  # every background job a call launched
        self.launched: set[str] = set()  # those the job store has not said ended
        self.new_job = False
        self._rows: dict[str, tuple] = {}  # a step's key: (step, its row, the row's bytes)
        self._rows_of = None
        self._now: dict | None = None
        self.dirty = self.urgent = True
        self.taken_at = self.next_snapshot = 0.0

    # ------------------------------------------------------------ feeding

    def replay(self, seconds: float) -> bool:
        """Feed saved events for about ``seconds``; whether all of them are fed."""
        until = time.monotonic() + seconds
        while True:
            while self._waiting and self._waiting[0][0] <= self.fed:
                self._take(self._waiting.popleft()[1])
            if self.fed >= len(self.session.events):
                self.ready = True
                return True
            self._next()
            if time.monotonic() >= until:
                return False

    def event(self, event: dict, now_ms: int) -> None:
        """One event of the session's stream. A saved event is fed from the journal, in
        its order, so none is fed twice and a replay gives the same record."""
        if "kind" in event:
            if self.ready and event.get("session") == self.session.id:
                events = self.session.events
                while self.fed < len(events) and events[self.fed]["seq"] <= event["seq"]:
                    self._next()
        elif event.get("type") != "timeline_changed":
            event = {"seq": None, "ts_ms": now_ms, "kind": event}
            if self.ready:
                self._take(event)
            else:
                self._waiting.append((len(self.session.events), event))

    def _next(self) -> None:
        event = self.session.events[self.fed]
        self.fed += 1
        self._take(event)

    def _take(self, event: dict) -> None:
        event = redact_records(event)
        model, kind, seq = self.model, event["kind"], event["seq"]
        name = kind.get("type")
        model.feed(event)
        task = model.task
        if task is not None and (not self.timelines or self.timelines[-1] is not task.timeline):
            self.timelines.append(task.timeline)
        if name == "tool_call_requested":
            call = _dict(kind.get("call"))
            if call.get("name") in COMMANDS:
                self._commands[seq] = command_line(_dict(call.get("arguments")).get("command"))
        elif name == "assistant_message":
            self._proposed = {
                _word(block.get("id")): command_line(
                    (_dict(block.get("arguments")) or _dict(block.get("input"))).get("command")
                )
                for block in map(_dict, kind.get("content") or ())
                if block.get("type") == "tool_use" and block.get("name") in COMMANDS
            }
        elif name == "tool_started" and kind.get("tool") in COMMANDS:
            step = task.steps.get(_word(kind.get("call_id"))) if task is not None else None
            if step is not None and step.id not in model.calls:
                self._commands[seq] = command_line(step.command)
        if len(model._job_timelines) != len(self._jobs):
            new = model._job_timelines.keys() - self._jobs
            self._jobs |= new
            self.launched |= new
            self.new_job = True
        # Neither more of a reply nor a command's output changes the snapshot part.
        if name != "tool_output_delta" and not name == self._last == "assistant_delta":
            self.dirty = True
        self.urgent |= name in LEVEL_EVENTS
        self._last = name

    def configure(self, settings: dict) -> None:
        self.model.configure(redact_records(settings))

    def jobs(self, rows: list[dict], asked: frozenset) -> bool:
        """The job store's rows, and the launched jobs the look was about; whether they
        changed anything."""
        self.launched -= asked - {row.get("id") for row in rows if row.get("active")}
        changed = self.model.jobs(rows)
        self.dirty |= changed
        return changed

    def context_window(self, window) -> None:
        before = self.model.context_window
        self.model.set_context_window(window)
        self.dirty |= self.model.context_window != before

    def history(self, rows) -> None:
        """The folder's earlier tasks, for usual times."""
        self.model.history(rows)
        self.dirty = True

    @property
    def running(self) -> bool:
        return self.model.task is not None and self.model.task.ended is None

    @property
    def job_running(self) -> bool:
        return bool(self.launched) or any(job.state == "running" for job in self.model.job_rows)

    # ------------------------------------------------------------ packets

    def packet(
        self, view: View, facts: dict, now_ms: int, *, first=False, refresh=False
    ) -> dict | None:
        """What changed since ``view`` was last told, or None. ``refresh`` takes the
        snapshot part again though no event asks for it: its words can tell time."""
        latest = view.task is None
        if latest:
            timeline = self.timelines[-1] if self.timelines else None
            if self._now is None or not self.long:
                self.refresh(now_ms, refresh)
        else:
            timeline = self.timelines[view.task]
        whole = not view.begun or timeline is not view.timeline
        if whole:
            view.restart()
            view.begun, view.timeline = True, timeline
        if timeline is not self._rows_of:
            self._rows, self._rows_of = {}, timeline
        packet = {"session": self.session.id, "view": view.number}
        if whole and not first:
            packet["reset"] = True
        told = {
            "task": self._task(view.task, timeline),
            "now": {**self._now, **facts} if latest else None,
            "earlier": len(self.model.earlier),
        }
        if not latest:
            # Keep the collapsed live prompt current while an earlier record is open.
            told["latest"] = self._task(None, self.timelines[-1])
        # Watch notices can expire while the rest of the snapshot is idle.
        if latest and (notice := self.model._told(now_ms)):
            told["now"]["told"] = words(notice)
        changed = [key for key in told if whole or told[key] != view.told[key]]
        view.told = told
        for key in changed:
            packet[key] = self._earlier() if key == "earlier" else told[key]
        steps = timeline.snapshot() if timeline is not None else ()
        count = len(view.sent)
        rows = self._changed_rows(view, steps, PACKET_BYTES - 1024 - encoded_bytes(packet))
        packet["count"] = len(steps)
        if rows or whole:
            packet["rows"] = rows
        return packet if whole or changed or rows or len(steps) != count else None

    def older(self, view: View) -> dict:
        """The newest of the rows ``view`` still waits for, at the places it was told."""
        return {
            "session": self.session.id,
            "view": view.number,
            "count": len(view.steps),
            "rows": self._changed_rows(view, view.steps, PACKET_BYTES - 1024),
        }

    def _changed_rows(self, view: View, steps: tuple, room: int) -> list:
        if steps is view.steps and not view.more:
            return []
        sent = view.sent
        del sent[len(steps) :]
        sent.extend([None] * (len(steps) - len(sent)))
        changed = [index for index, new in enumerate(map(is_not, steps, sent)) if new]
        rows = []
        for index in reversed(changed):  # the newest first; what is left waits
            row, size = self._row(steps[index])
            room -= size + 16
            if len(rows) == ROWS or room < 0 and rows:
                break
            sent[index] = steps[index]
            rows.append([index, row])
        view.steps, view.more = steps, len(rows) < len(changed)
        rows.reverse()
        return rows

    def _row(self, step) -> tuple[dict, int]:
        kept = self._rows.get(step.key)
        if kept is None or kept[0] is not step:
            row = self._convert(step)
            kept = self._rows[step.key] = (step, row, encoded_bytes(row))
        return kept[1:]

    def _convert(self, step) -> dict:
        tool, target = (step.operation.name, step.operation.subject) if step.operation else ("", "")
        command = ""
        if step.job_id:
            # Job phases have no request sequence. A newer proposal may reuse
            # the call ID, so only the original receipt identifies the command.
            command = self._launched(step)
        elif step.kind == "run" and tool in COMMANDS:
            saved = (self._commands.get(phase.seq) for phase in step.phases)
            command = next(filter(None, saved), "") or (
                self._proposed.get(step.step_ids[0], "") if step.step_ids else ""
            )
        row = {
            "key": shown(step.key),
            "in_steps": in_steps(step),
            "at": step.at_ms,
            "kind": step.kind,
            "text": shown(step.text),
        }
        values = {
            "right": shown(step.right),
            "mark": step.mark,
            "running": step.running,
            "detail": [shown(line) for line in step.detail],
            "phases": [[shown(phase.label), phase.at_ms] for phase in step.phases],
            "seq": step.seq,
            "result": step.result_seq,
            "calls": [shown(call) for call in step.step_ids],
            "tool": shown(tool),
            "target": shown(target),
            "command": shown(command),
            "parent": shown(step.parent_call_id or ""),
            "job": step.job_id,
            "launch": step.job_launch_seq,
        }
        row.update((key, value) for key, value in values.items() if value)
        if (ended := ended_at(step)) is not None:
            row["ended"] = ended
        return row

    def _launched(self, job) -> str:
        """A background process runs the command of the call that launched it."""
        if job.job_launch_seq is None:
            return ""
        for step in self._rows_of.rows.values() if self._rows_of else ():
            if step.result_seq == job.job_launch_seq and step.job_id is None:
                found = (self._commands.get(phase.seq) for phase in step.phases)
                return next(filter(None, found), "")
        return ""

    def _task(self, number: int | None, timeline) -> dict | None:
        if timeline is None:
            return None
        if number is None:
            title, ended = self.model.task.title, self.model.task.ended
        else:
            row = self.model.earlier[number]
            title, ended = row.title, timeline.started + row.duration_ms
        return {
            "number": len(self.timelines) - 1 if number is None else number,
            "seq": timeline.task_seq,
            "title": shown(title),
            "started_ms": timeline.started,
            "ended_ms": ended,
            "steps": timeline.tool_calls,
            **self._prompt_fields(timeline.followups()),
        }

    @staticmethod
    def _prompt_fields(followups):
        if not followups:
            return {}
        # The full record and the latest prompt can share a bounded packet.
        previews = []
        room = EARLIER_BYTES // 2
        for index, title in reversed(followups):
            item = [index, shown(title)]
            room -= encoded_bytes(item) + 1
            if room < 0:
                break
            previews.append(item)
        return {"followups": previews[::-1]}

    def _earlier(self) -> list[dict]:
        found, room = [], EARLIER_BYTES
        for number in range(len(self.model.earlier) - 1, -1, -1):
            row = self.model.earlier[number]
            item = {
                "number": number,
                "title": shown(row.title),
                "duration_ms": row.duration_ms,
                "steps": row.steps,
                "outcome": row.outcome,
                "files": row.files,
                "added": row.added,
                "removed": row.removed,
                **self._prompt_fields(row.followups),
            }
            room -= encoded_bytes(item) + 1
            if room < 0:
                break
            found.append(item)
        return found[::-1]

    @property
    def long(self) -> bool:
        return bool(self.timelines) and self.timelines[-1].tool_calls > LONG_TASK

    def due(self, asked: bool = False) -> bool:
        """Whether the snapshot part is to be taken again now."""
        wanted = (self.dirty or asked) and time.monotonic() >= self.next_snapshot
        return self._now is None or self.urgent or wanted

    def refresh(self, now_ms: int, asked: bool = False) -> None:
        if not self.due(asked):
            return
        began = time.monotonic()
        self.dirty = self.urgent = False  # before it is read: what comes meanwhile counts
        self._now = self._snapshot(now_ms)
        self.taken_at = time.monotonic()
        self.next_snapshot = self.taken_at + SNAPSHOT_REST * (self.taken_at - began)

    def _snapshot(self, now_ms: int) -> dict:
        """The model's snapshot (``snapshot_for_terminal``), of which a frontend draws a
        few parts: only these are made, and each only where the level shows it."""
        model, task = self.model, self.model.task
        if task is None:
            now, hold, plan, split = model.snapshot_for_terminal(now_ms).now, None, (), None
            you = usual = None
            eye = still_open = ()
        else:
            now, sign, ahead, still_open = self._parts(task, now_ms)
            you, usual = ahead.you, ahead.usual
            hold = task.hold if task.ended is None else None
            plan, split = task.plan, task.time_split
            eye = now.lines if now.level == "keep_an_eye" else ()
            if eye and sign is not None and sign.lines:
                eye = sign.lines
        rules = [
            {
                "id": shown(rule.id),
                "kind": rule.kind,
                "subject": short(shown(rule.subject)),
                "value": rule.value,
                "words": words(rule.words),
                "on": rule.on,
            }
            for rule in model._rules()
            if rule.action == "hold"
        ]
        return {
            "level": now.level,
            "headline": words(now.headline),
            # A running command's output is the conversation's.
            "lines": [words(line) for line in now.lines[:SENTENCES] if not line.startswith("⎿")],
            "since_ms": now.since_ms,
            "mark": now.mark,
            "hold": {
                "state": hold.state,
                "by": hold.by,
                "words": next((r["words"] for r in rules if r["id"] == hold.rule_id), ""),
                "next": words(hold.next_step),
                "since_ms": hold.since_ms,
                "seq": hold.seq,
            }
            if hold is not None
            else None,
            "usual": {"low_ms": usual.low_ms, "high_ms": usual.high_ms, "runs": usual.runs}
            if usual is not None and usual.high_ms
            else None,
            "you": words(you.words) if you is not None and you.low_ms is not None else "",
            "eye": [words(line) for line in eye[:SENTENCES]],
            "still_open": [words(line.removeprefix("! ")) for line in still_open[:SENTENCES]],
            "plan": {
                "done": sum(item.status == "done" for item in plan),
                "total": len(plan),
                "current": words(next((p.text for p in plan if p.status == "in_progress"), "")),
            }
            if plan
            else None,
            "time": {
                "model": split.model_ms,
                "steps": split.steps_ms,
                "you": split.you_ms,
                "rest": split.unassigned_ms,
            }
            if split is not None
            else None,
            "rules": rules,
        }

    def _parts(self, task, now_ms: int) -> tuple:
        model = self.model
        end = task.ended if task.ended is not None else max(now_ms, task.started)

        def step_line(step):
            asked = [q for q in task.questions.values() if q.call_id == step.id]
            past = model._previous_runs(task, summaries=False).get(step.id)
            return model._step_line(task, step, end, asked, past)

        waits = (
            task.ended is not None
            or task.hold is not None
            and task.hold.state == "held"
            or any(question.resolved is None for question in task.questions.values())
        )
        facts = () if waits and task.ended is None else model.step_facts(task, end)
        sign = None if waits else signs.sign_of(facts)
        now = model._now(task, end, sign, step_line)
        eye = now.level == "keep_an_eye"
        still_open = ()
        if eye or task.ended is not None:
            jobs = tuple(job.command for job in model.job_rows if job.state == "running")
            still_open = activity_chapters.still_open(facts, jobs=jobs)
        return now, sign, model._ahead(task, end, keep_an_eye=eye), still_open
