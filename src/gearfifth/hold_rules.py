"""The hold rules that need the signs (SPEC-2, section 4): the checkers that
core/holds.HoldGate asks for the kinds it cannot judge from its own counts.

``register(gate)`` puts one factory per kind in ``gate.checkers``; the gate builds a
checker for each rule and asks it at every gate point: ``check(action, counts)``
returns why to hold, in words, or None. The action is the prepared call at a "call"
point and None at a turn's start and at the end. The steps so far come from
``counts.facts`` (signs.StepFact, kept by the gate from signs.fact_of); without them a
rule that needs them never holds.

- fence: before a step whose reach is past the fence's class; for a path fence
  ("src/ tests/"), before a change outside its folders or a step that reaches outside
  the folder or the network. An unknown command counts as outside.
- untested: once N code files changed with no passing test run since, before a change
  to a further file (the same files and test runs still go); with "end" in its subject,
  also before the task ends.
- sign: when the task starts slipping or going in circles ("slipping" or "circles" in
  its subject for one of them), once per sign.
- new: before a change to a file this task never read, or a command new to this
  session ("files" or "commands" in its subject for one of them).
- budget_context: once per task, when the context is at least the rule's percentage.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable

from .signs import (
    REACH_CLASSES,
    flags_of,
    reach_of,
    relative,
    sign_of,
    untested_files,
)

# How many code files may wait for a passing test run when an untested rule names none.
UNTESTED_FILES = 3
# A command in a hold's words, cut after this many characters.
LABEL_CHARACTERS = 30
# Words of a path fence that name no folder.
FENCE_WORDS = {"only", "in", "and"}


def _call(action: dict | None) -> tuple[str, dict]:
    call = (action or {}).get("call") if isinstance((action or {}).get("call"), dict) else {}
    arguments = call.get("arguments") if isinstance(call.get("arguments"), dict) else {}
    return str(call.get("name") or ""), arguments


def _command(action: dict | None) -> str:
    tool, arguments = _call(action)
    command = arguments.get("command")
    if tool in {"shell", "background"} and isinstance(command, str) and command.strip():
        return " ".join(command.split())
    return ""


def _changes(action: dict | None, workspace: str) -> list[str]:
    """The files a prepared action changes, as the conversation names them."""
    return [
        relative(os.path.normpath(str(target["path"])), workspace)
        for target in (action or {}).get("targets") or []
        if isinstance(target, dict) and target.get("path") and target.get("access") != "read"
    ]


def _label(action: dict, workspace: str) -> str:
    """The step in a hold's words: its command, cut, or its tool and file."""
    command = _command(action)
    if command:
        if len(command) <= LABEL_CHARACTERS:
            return command
        return command[:LABEL_CHARACTERS].rstrip() + " …"
    tool, _arguments = _call(action)
    changes = _changes(action, workspace)
    return f"{tool.title()} {changes[0]}" if changes else tool.replace("_", " ")


def _words(items: list[str]) -> str:
    return items[0] if len(items) == 1 else ", ".join(items[:-1]) + " and " + items[-1]


def _facts(counts) -> tuple:
    return tuple(getattr(counts, "facts", ()) or ())


def fence_checker(rule: dict, workspace: str = "") -> Callable:
    """A fence: a class in REACH_CLASSES, or the folders a path fence allows."""
    subject = rule.get("subject", "").strip()
    order = {name: index for index, name in enumerate(REACH_CLASSES)}
    if subject in order:
        limit = order[subject]

        def check_class(action, counts):
            if action is None:
                return None
            flags = flags_of(action, workspace)
            # An unknown command counts as outside, but a known network effect
            # still reaches the highest class even if the command is unfamiliar.
            if "network" in flags:
                reach = "network"
            else:
                reach = "outside" if "unknown" in flags else reach_of(action, workspace)
            if order[reach] <= limit:
                return None
            return f"held at your fence: {_label(action, workspace)} reaches {reach}"

        return check_class
    folders = [
        word.strip("/") + "/"
        for word in re.split(r"[,\s]+", subject)
        if word and word.lower() not in FENCE_WORDS
    ]

    def check_folders(action, counts):
        if action is None or not folders:
            return None
        unknown = "unknown" in flags_of(action, workspace)
        unknown = unknown or reach_of(action, workspace) in {"outside", "network"}
        outside = [
            path
            for path in _changes(action, workspace)
            if not any(path.startswith(folder) for folder in folders)
        ]
        if not unknown and not outside:
            return None
        return f"held at your fence: {_label(action, workspace)} reaches outside {_words(folders)}"

    return check_folders


def untested_checker(rule: dict, workspace: str = "") -> Callable:
    """Hold before a change to a further file once N code files wait for a passing
    test run; with "end" in the subject, also before the task ends."""
    limit = rule.get("value") or UNTESTED_FILES
    at_end = "end" in rule.get("subject", "").lower().split()

    def check(action, counts):
        waiting = untested_files(_facts(counts))
        if len(waiting) < limit:
            return None
        words = f"held: {len(waiting)} code files changed with no passing test run since"
        if action is None:
            return words if at_end and counts.point == "end" else None
        further = [path for path in _changes(action, workspace) if path not in waiting]
        code = [path for path in further if not path.lower().endswith((".md", ".rst", ".txt"))]
        return f"{words} · next: {code[0]}" if code else None

    return check


def sign_checker(rule: dict, workspace: str = "") -> Callable:
    """Hold once when the task starts slipping or going in circles."""
    wanted = rule.get("subject", "").strip()
    held: set[tuple[str, int]] = set()
    seen = [0]

    def check(action, counts):
        facts = _facts(counts)
        if len(facts) < seen[0]:
            held.clear()  # a new task: its steps start again
        seen[0] = len(facts)
        sign = sign_of(facts)
        if sign is None or (wanted and wanted != sign.kind):
            return None
        key = (sign.kind, sign.since_ms)
        if key in held:
            return None
        held.add(key)
        doing = "slipping" if sign.kind == "slipping" else "going in circles"
        return f"held: it is {doing}" + (f" · {sign.lines[0]}" if sign.lines else "")

    return check


def new_checker(rule: dict, workspace: str = "") -> Callable:
    """Hold before a change to a file the task never read, or a command new to the
    session."""
    subject = rule.get("subject", "").strip().lower()
    files, commands = subject in {"", "files"}, subject in {"", "commands"}

    def check(action, counts):
        if action is None:
            return None
        command = _command(action)
        if commands and command and command not in counts.commands:
            return f"held: a command new to this session: {_label(action, workspace)}"
        if not files:
            return None
        known = {relative(os.path.normpath(path), workspace) for path in counts.read}
        known |= {relative(os.path.normpath(path), workspace) for path in counts.changed}
        for path in _changes(action, workspace):
            if path not in known:
                return f"held: a change to {path}, which this task has not read"
        return None

    return check


def context_checker(rule: dict, workspace: str = "") -> Callable:
    """Hold once per task when the context is at least the rule's percentage."""
    limit = rule.get("value")
    state = {"calls": 0, "ms": 0, "held": False}

    def check(action, counts):
        if counts.model_calls < state["calls"] or counts.active_ms < state["ms"]:
            state["held"] = False  # a new task: its counts start again
        state["calls"], state["ms"] = counts.model_calls, counts.active_ms
        percent = counts.context_percent
        if limit is None or percent is None or percent < limit or state["held"]:
            return None
        state["held"] = True
        return f"held: the context is {percent}% full (your limit: {limit}%)"

    return check


CHECKERS: dict[str, Callable] = {
    "fence": fence_checker,
    "untested": untested_checker,
    "sign": sign_checker,
    "new": new_checker,
    "budget_context": context_checker,
}


def register(gate) -> None:
    """Give ``gate`` (core/holds.HoldGate) a checker factory for each kind above."""
    for kind, make in CHECKERS.items():
        gate.checkers[kind] = lambda rule, make=make: make(rule, gate.workspace)
