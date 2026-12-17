"""Holding a running task: the person's hold, one step, and rules that hold.

A hold asked for while the task runs takes effect at the next gate point, after the
running step ends: at the top of the task loop before a model turn (``turn``), just
before a prepared tool call would be approved or run (``call``), or before the task
finishes (``end``). Nothing new starts while held; the task's stop still ends it at
once. Held time does not count toward the task's time limit or its agent time.

One step lets exactly one tool call run (with the model turn before it when one is
due), then it holds again. Rules hold too: the kinds this gate can judge from the
prepared action and its own counts are below (GATE_KINDS); the others ask a checker
that ``checkers`` maps their kind to (CHECKER_KINDS, written in signs.py).

A hold is not a question: it never answers one, never counts as a decline, and never
starts while one is open, because every gate point lies outside the approval wait.
Only the main task loop holds; subagents and background commands go on.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from collections.abc import Awaitable, Callable, Iterator, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from ..protocol import GearFifthError

if TYPE_CHECKING:
    from ..signs import StepFact

POINTS = ("turn", "call", "end")
# The rule kinds of the Activity panel (SPEC-2, section 6).
GATE_KINDS = (
    "next_command",
    "command_again",
    "change_file",
    "change_folder",
    "fails",
    "consecutive_fails",
    "before_end",
    "budget_time",
    "budget_steps",
    "budget_calls",
)
CHECKER_KINDS = (
    "sign",
    "new",
    "helper_start",
    "helper_back",
    "forecast_step",
    "fence",
    "budget_context",
    "untested",
)
RULE_KINDS = GATE_KINDS + CHECKER_KINDS
ACTIONS = ("hold", "tell", "note")
# Kinds whose value is a positive count or number of milliseconds, and its default.
VALUES = {
    "fails": 2,
    "consecutive_fails": 3,
    "budget_time": None,
    "budget_steps": None,
    "budget_calls": None,
}
NOT_HELD = ["subagents", "background commands"]
HELD_NOTICE = "This session was held when it was saved; it is not held now."
# The newest steps a task keeps for the checkers (Counts.facts).
MAX_FACTS = 400
MAX_RULES = 64

PreparedAction = dict


@dataclass(frozen=True)
class Counts:
    """What the gate knows about the running task at one gate point."""

    point: str = "call"
    calls: int = 0  # tool calls of the main loop that ran in this task
    model_calls: int = 0
    active_ms: int = 0  # agent time: no holds, no waits for an answer
    failures: Mapping[str, int] = field(default_factory=dict)  # by command; "tests" for test runs
    read: frozenset[str] = frozenset()  # files read in this task
    changed: frozenset[str] = frozenset()  # files changed in this task
    commands: frozenset[str] = frozenset()  # commands run in this session
    context_percent: int | None = None
    # The main loop's calls that ran in this task, oldest first (signs.fact_of).
    facts: tuple[StepFact, ...] = ()


# A rule of a kind in CHECKER_KINDS: the reason to hold, or None. It is asked at every
# gate point; the action is None at the turn and end points.
Checker = Callable[[PreparedAction | None, Counts], str | None]


def command_of(call: dict) -> str | None:
    """The command a shell or background call runs, its spaces evened out."""
    arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
    command = arguments.get("command")
    if call.get("name") in {"shell", "background"} and isinstance(command, str):
        return " ".join(command.split())
    return None


def _command(action: PreparedAction | None) -> str | None:
    return command_of((action or {}).get("call") or {})


def _changes(action: PreparedAction | None) -> list[str]:
    return [
        os.path.normpath(str(target["path"]))
        for target in (action or {}).get("targets") or []
        if target.get("access") != "read" and target.get("path")
    ]


def _inside(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder.rstrip(os.sep) + os.sep)


def normalize_rules(rules: object) -> list[dict]:
    """The rules as the gate keeps them; refuses what it cannot use."""

    def refuse(text: str) -> GearFifthError:
        return GearFifthError("invalid_arguments", text)

    if not isinstance(rules, list) or len(rules) > MAX_RULES:
        raise refuse(f"Hold rules are a list of at most {MAX_RULES} rules")
    result, ids = [], set()
    for rule in rules:
        if not isinstance(rule, dict):
            raise refuse("A hold rule is an object")
        identifier, kind = rule.get("id"), rule.get("kind")
        if not isinstance(identifier, str) or not identifier.strip() or len(identifier) > 64:
            raise refuse("A hold rule needs an id of 1-64 characters")
        if identifier in ids:
            raise refuse(f"Two hold rules have the id {identifier}")
        if kind not in RULE_KINDS:
            raise refuse(f"Unknown hold rule kind {kind!r}")
        subject, action = rule.get("subject", ""), rule.get("action", "hold")
        value, on = rule.get("value", VALUES.get(kind)), rule.get("on", True)
        if not isinstance(subject, str) or len(subject) > 4096:
            raise refuse("A hold rule's subject is text")
        if action not in ACTIONS:
            raise refuse(f"A hold rule's action is one of {', '.join(ACTIONS)}")
        if value is not None and (type(value) is not int or value < 1):
            raise refuse("A hold rule's value is a whole number from 1")
        if kind in VALUES and kind != "fails" and value is None:
            raise refuse(f"A {kind} rule needs a value")
        if not isinstance(on, bool):
            raise refuse("A hold rule's on is true or false")
        ids.add(identifier)
        result.append(
            {"id": identifier, "kind": kind, "subject": subject, "action": action}
            | {"value": value, "on": on}
        )
    return result


def _signature(rule: dict) -> tuple:
    return tuple(rule[key] for key in ("id", "kind", "subject", "value"))


class HoldGate:
    """The holds of one session's main task loop.

    ``record`` writes one event to the session's journal. The control routes
    (``request``, ``resume``, ``step``, ``set_rules``) are plain calls from the
    frontend; the waits happen in the task (``point``).
    """

    def __init__(
        self,
        record: Callable[[dict], Awaitable[dict]] | None = None,
        workspace: str = "",
        clock: Callable[[], float] = time.monotonic,
    ):
        self._record, self.workspace, self._clock = record, workspace, clock
        self.requested = False
        self._manual_request = False
        self.credits = 0
        self.rules: list[dict] = []
        self.revision = 0
        self.checkers: dict[str, Callable[[dict], Checker]] = {}
        self._built: dict[tuple, Checker] = {}
        self.held: dict | None = None
        self._release: str | None = None
        self._wake = asyncio.Event()
        self._transition = asyncio.Event()
        self._spent: set[tuple] = set()  # next_command rules that held, for the session
        self._fired: set[tuple] = set()  # once-per-task rules that held in this task
        self._actions: dict[str, PreparedAction] = {}
        self.commands: set[str] = set()
        self._task_start: float | None = None
        self._held_s = 0.0
        self._asked_s = 0.0
        self._hold_start: float | None = None
        self._ask_start: float | None = None
        self._calls = 0
        self._failures: dict[str, int] = {}
        self._streaks: dict[tuple, int] = {}
        self._read: set[str] = set()
        self._changed: set[str] = set()
        self._facts: list[StepFact] = []

    @property
    def asking_now(self) -> bool:
        """Whether a question waits for the person's answer."""
        return self._ask_start is not None

    @property
    def waiting_for_release(self) -> bool:
        """A hold is open and has not already been released from another control."""
        return self.held is not None and self._release is None

    @property
    def pending_request(self) -> bool:
        """The person's hold is pending, distinct from the automatic hold after one step."""
        return self._manual_request and self.held is None

    # ------------------------------------------------------------ control routes

    def request(self) -> None:
        """The person asks for a hold: it takes effect at the next gate point."""
        self.requested = self._manual_request = True

    def resume(self) -> None:
        """Go on: the hold ends, and no further hold is asked for."""
        self.requested, self.credits = False, 0
        self._manual_request = False
        if self.held is not None:
            self._release = "go_on"
        self._wake.set()

    def step(self) -> None:
        """One step: one tool call runs (with the model turn before it), then it holds."""
        self.requested, self.credits = True, 1
        self._manual_request = False
        if self.held is not None:
            self._release = "one_step"
        self._wake.set()

    def set_rules(self, rules: object) -> tuple[list[dict], int]:
        """Replace the rules; returns them as kept and the new revision. A rule sent
        again unchanged keeps whether it already held."""
        normalized = normalize_rules(rules)
        kept = {_signature(rule) for rule in normalized}
        enabled = {_signature(r) for r in normalized if r["on"]}
        self._streaks = {key: n for key, n in self._streaks.items() if key in enabled}
        self._spent &= kept
        self._fired &= kept
        self.rules, self.revision = normalized, self.revision + 1
        self._built = {key: value for key, value in self._built.items() if key in kept}
        return copy_rules(self.rules), self.revision

    def restore(self, rules: list[dict], revision: int) -> None:
        """The rules a resumed session had last."""
        try:
            self.rules = normalize_rules(rules)
        except GearFifthError:
            self.rules = []
        self.revision = revision if type(revision) is int and revision >= 0 else 0

    # ---------------------------------------------------------------- the task

    def begin_task(self) -> None:
        # New events for each task: an event belongs to the loop that first waits on it,
        # and a session's tasks may run on different loops.
        self._wake, self._transition = asyncio.Event(), asyncio.Event()
        self._task_start, self._held_s, self._asked_s = self._clock(), 0.0, 0.0
        self._hold_start = self._ask_start = None
        self._calls, self._failures = 0, {}
        self._streaks.clear()
        self._read, self._changed = set(), set()
        self._fired, self._actions, self._facts = set(), {}, []

    def end_task(self) -> None:
        self.requested, self.credits, self.held, self._release = False, 0, None, None
        self._manual_request = False
        self._task_start = None
        self._actions = {}

    def _now_held(self) -> float:
        return self._clock() - self._hold_start if self._hold_start is not None else 0.0

    def active_seconds(self, *, without_answers: bool = False) -> float:
        """Time since the task began, without holds (and without waits for an answer)."""
        if self._task_start is None:
            return 0.0
        spent = self._clock() - self._task_start - self._held_s - self._now_held()
        if without_answers:
            asking = self._clock() - self._ask_start if self._ask_start is not None else 0.0
            spent -= self._asked_s + asking
        return max(0.0, spent)

    def active_ms(self) -> int:
        return int(self.active_seconds(without_answers=True) * 1000)

    @contextlib.contextmanager
    def asking(self) -> Iterator[None]:
        """Around a wait for the person's answer, which is not agent time."""
        self._ask_start = self._clock()
        try:
            yield
        finally:
            self._asked_s += self._clock() - self._ask_start
            self._ask_start = None

    async def sleep_active(self, seconds: float) -> None:
        """Sleep until the task has run ``seconds`` without holds."""
        while True:
            remaining = seconds - self.active_seconds()
            if remaining <= 0:
                return
            changed = self._transition
            if self.held is not None:
                await changed.wait()
            else:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(changed.wait(), remaining)

    def _changed_state(self) -> None:
        self._transition.set()
        self._transition = asyncio.Event()

    def counts(
        self, point: str, model_calls: int = 0, context_percent: int | None = None
    ) -> Counts:
        return Counts(
            point=point,
            calls=self._calls,
            model_calls=model_calls,
            active_ms=self.active_ms(),
            failures=dict(self._failures),
            read=frozenset(self._read),
            changed=frozenset(self._changed),
            commands=frozenset(self.commands),
            context_percent=context_percent,
            facts=tuple(self._facts),
        )

    def after_call(self, call_id: str, status: str | None) -> None:
        """Count a main-loop call that ended: ``status`` is its result's status, or None
        when it did not run."""
        action = self._actions.pop(call_id, None)
        if action is None or status is None:
            return
        self._calls += 1
        command = _command(action)
        if command is not None:
            self.commands.add(command)
            for rule in self.rules:
                if (
                    rule["on"]
                    and rule["kind"] == "consecutive_fails"
                    and command == " ".join(rule["subject"].split())
                ):
                    key = _signature(rule)
                    self._streaks[key] = self._streaks.get(key, 0) + 1 if status == "failed" else 0
        for target in action.get("targets") or []:
            if target.get("path"):
                path = os.path.normpath(str(target["path"]))
                (self._read if target.get("access") == "read" else self._changed).add(path)
        if status != "success" and command is not None:
            from ..signs import told_by

            call = action["call"]
            told = told_by(call["name"], call["arguments"]["command"])
            keys = [command] + (["tests"] if told is not None and told.failed else [])
            for key in keys:
                self._failures[key] = self._failures.get(key, 0) + 1
        self._fact(call_id, action, status)

    def _fact(self, call_id: str, action: PreparedAction, status: str) -> None:
        """Keep the step for the checkers, as signs.fact_of reads it."""
        from ..signs import fact_of

        try:
            fact = fact_of(
                call_id, action, status, at_ms=self.active_ms(), workspace=self.workspace
            )
        except Exception:
            return  # a step the reader cannot read never stops the task
        self._facts.append(fact)
        del self._facts[:-MAX_FACTS]

    # --------------------------------------------------------------- gate points

    async def point(
        self,
        point: str,
        cancel: asyncio.Event,
        counts: Counts,
        *,
        action: PreparedAction | None = None,
        call_id: str = "",
        next_step: str = "",
    ) -> None:
        """Hold here when the person or a rule asks; return when the hold ends, by go
        on, one step or the task's stop (``cancel``)."""
        if action is not None and call_id:
            self._actions[call_id] = action
        reason = self._reason(point, action, counts)
        if reason is None or cancel.is_set():
            return
        by, rule, why = reason
        self.held = {
            "type": "task_held",
            "point": point,
            "by": by,
            "rule": rule,
            "call_id": call_id,
            "next": next_step,
            **({"why": why} if why else {}),
            "not_held": list(NOT_HELD),
        }
        self._release = None
        self._hold_start = self._clock()
        self._changed_state()
        try:
            if self._record is not None:
                await self._record(dict(self.held))
            while self._release is None and not cancel.is_set():
                self._wake.clear()
                woken = asyncio.create_task(self._wake.wait())
                stopped = asyncio.create_task(cancel.wait())
                try:
                    await asyncio.wait({woken, stopped}, return_when=asyncio.FIRST_COMPLETED)
                finally:
                    woken.cancel()
                    stopped.cancel()
                    await asyncio.gather(woken, stopped, return_exceptions=True)
        finally:
            how, self._release = self._release, None
            self._held_s += self._now_held()
            self._hold_start, self.held = None, None
            self._changed_state()
        if how is None or cancel.is_set():
            return
        if how == "one_step" and point != "turn":
            self.credits = 0  # this call, or the finish, is the one step
        if self._record is not None:
            await self._record({"type": "task_resumed", "how": how})

    def _reason(
        self, point: str, action: PreparedAction | None, counts: Counts
    ) -> tuple[str, str, str] | None:
        """Why to hold at this point: (by, rule id, why), or None."""
        if self.requested:
            if self.credits > 0:
                if point != "turn":
                    self.credits -= 1
                return None
            return "you", "", ""
        for rule in self.rules:
            if not rule["on"] or rule["action"] != "hold":
                continue
            why = self._matches(rule, point, action, counts)
            if why is not None:
                kind = rule["kind"]
                by = (
                    "budget"
                    if kind.startswith("budget_")
                    else kind
                    if kind in {"fence", "untested"}
                    else "rule"
                )
                return by, rule["id"], why
        return None

    def _matches(
        self, rule: dict, point: str, action: PreparedAction | None, counts: Counts
    ) -> str | None:
        kind, subject, value, key = rule["kind"], rule["subject"], rule["value"], _signature(rule)
        if kind in CHECKER_KINDS:
            make = self.checkers.get(kind)
            if make is None:
                return None
            if key not in self._built:
                self._built[key] = make(dict(rule))
            return self._built[key](action, counts)
        command = _command(action)
        if kind == "next_command":
            if point == "call" and "execute" in ((action or {}).get("effects") or []):
                if key not in self._spent:
                    self._spent.add(key)
                    return ""
            return None
        if kind == "command_again":
            wanted = " ".join(subject.split())
            return "" if point == "call" and command is not None and command == wanted else None
        if kind in {"change_file", "change_folder"}:
            if point != "call" or not subject.strip():
                return None
            place = os.path.normpath(os.path.join(self.workspace, subject))
            for path in _changes(action):
                if path == place if kind == "change_file" else _inside(path, place):
                    return ""
            return None
        if kind == "consecutive_fails":
            if self._streaks.get(key, 0) >= value:
                self._streaks[key] = 0
                return ""
            return None
        if kind == "fails":
            failures = "tests" if not subject.strip() else " ".join(subject.split())
            if self._failures.get(failures, 0) >= value:
                self._failures[failures] = 0  # holds again after as many more
                return ""
            return None
        if kind == "before_end":
            return self._once(key, point == "end")
        if kind == "budget_steps":
            return self._once(key, point == "call" and counts.calls >= value)
        if kind == "budget_calls":
            return self._once(key, point == "turn" and counts.model_calls >= value)
        if kind == "budget_time":
            return self._once(key, counts.active_ms >= value)
        return None

    def _once(self, key: tuple, due: bool) -> str | None:
        """Hold once per task when ``due``."""
        if not due or key in self._fired:
            return None
        self._fired.add(key)
        return ""


def copy_rules(rules: list[dict]) -> list[dict]:
    return [dict(rule) for rule in rules]
