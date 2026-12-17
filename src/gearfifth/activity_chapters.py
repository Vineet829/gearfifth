"""Track's chapters, the files board and "Still open" (SPEC-2, section 3): pure functions
over a task's steps (signs.StepFact, oldest first), returning the Activity panel's
dataclasses and plain words. No Qt, no prompt_toolkit, no clock: the time comes in.

Chapters open and close by the kind of work (look, change, check, helper, the reply;
a question takes its step's kind, a model turn the work it sits in), each with a fixed
title. A chapter under 3 seconds joins its neighbour. A long task groups its chapters
into rounds (the changes and the check after them), and at most 12 rows are returned.
"""

from __future__ import annotations

# activity.py, which wires these in, imports this module: its names are read at call
# time through the module, so either may be imported first.
from . import activity as _activity
from .signs import NOT_STEPS, StepFact, failed_tests, passed_tests
from .step_words import step_sentence

# A closed chapter shorter than this joins its neighbour.
SHORT_MS = 3_000
# More chapters than this group into rounds; more rounds than ROUNDS_KEPT fold the
# oldest into one "Rounds 1–N" row.
GROUP_AFTER = 8
ROUNDS_KEPT = 3
MAX_ROWS = 12
# The open chapter lists at most this many of its newest steps.
OPEN_LINES = 8
# A shelf of the board with more names than this groups them by folder.
SHELF_NAMES = 8
# Files that settle without a test run.
DOC_SUFFIXES = (".md", ".rst", ".txt")

LOOK, CHANGE, CHECK, HELPER, REPLY = "look", "change", "check", "helper", "reply"
COMMAND_TOOLS = {"shell", "background"}


def _command(fact: StepFact) -> bool:
    if fact.kind in NOT_STEPS:
        return False
    return fact.tool in COMMAND_TOOLS or (
        fact.kind == "run" and fact.tool != "task" and "helper" not in fact.flags
    )


def _failed(fact: StepFact) -> bool:
    return _command(fact) and (
        fact.state == "failed" or (fact.state == "done" and fact.exit_code not in (None, 0))
    )


def _passed(fact: StepFact) -> bool:
    return _command(fact) and fact.state == "done" and fact.exit_code in (None, 0)


def _edit(fact: StepFact) -> bool:
    if fact.kind in NOT_STEPS:
        return False
    return (fact.kind == "edit" or fact.tool in {"edit", "write"}) and fact.state != "refused"


def _doc(path: str) -> bool:
    return path.lower().endswith(DOC_SUFFIXES)


def _phase(fact: StepFact) -> str | None:
    """The kind of work a step is, or None for one that takes its neighbour's."""
    if "reply" in fact.flags:
        return REPLY
    if fact.tool == "task" or "helper" in fact.flags:
        return HELPER
    if fact.kind == "you":
        return _phase(StepFact(fact.id, "", tool=fact.tool, flags=())) if fact.tool else None
    if fact.kind in {"think", "other"}:
        return None
    if fact.kind == "edit" or fact.tool in {"edit", "write"}:
        return CHANGE
    if _command(fact):
        return LOOK if "safe" in fact.flags else CHECK
    return LOOK


class _Part:
    """A chapter while it is built: its kind, its steps and, for a helper, its name."""

    def __init__(self, phase: str, name: str = ""):
        self.phase, self.name = phase, name
        self.facts: list[StepFact] = []

    def start(self) -> int:
        return self.facts[0].start_ms

    def end(self, now_ms: int) -> int:
        last = max((fact.end_ms if fact.end_ms is not None else now_ms) for fact in self.facts)
        return max(last, self.start())

    def running(self) -> bool:
        return any(fact.end_ms is None for fact in self.facts)


def _parts(facts: tuple[StepFact, ...]) -> list[_Part]:
    """The steps cut where the kind of work changes."""
    parts: list[_Part] = []
    waiting: list[StepFact] = []  # model turns and questions before the first kind
    for index, fact in enumerate(facts):
        phase = _phase(fact)
        if phase is None and fact.kind == "you":
            # A question without its step's tool takes the kind of the step after it.
            following = next((_phase(other) for other in facts[index + 1 :] if _phase(other)), None)
            phase = following
        name = ""
        if phase == HELPER:
            # The subagent's start names it; its own steps join its chapter.
            helping = parts and parts[-1].phase == HELPER
            name = fact.subject if fact.tool == "task" or not helping else parts[-1].name
        if phase is None or (parts and parts[-1].phase == phase and parts[-1].name == name):
            if parts:
                parts[-1].facts.append(fact)
            else:
                waiting.append(fact)
            continue
        part = _Part(phase, name)
        part.facts.extend(waiting)
        waiting = []
        part.facts.append(fact)
        parts.append(part)
    if waiting:
        part = _Part(LOOK)
        part.facts.extend(waiting)
        parts.append(part)
    return parts


def _joined(parts: list[_Part], now_ms: int) -> list[_Part]:
    """Parts under SHORT_MS join their neighbour: the one before, else the one after.
    The open part, which may have just begun, stays."""
    result: list[_Part] = []
    for index, part in enumerate(parts):
        last = index == len(parts) - 1
        short = part.end(now_ms) - part.start() < SHORT_MS and not (last and part.running())
        if short and result:
            result[-1].facts.extend(part.facts)
        elif short and not last:
            parts[index + 1].facts[:0] = part.facts
        else:
            result.append(part)
    # Neighbours of the same kind, met again once a short part left between them, join.
    merged: list[_Part] = []
    for part in result:
        if merged and merged[-1].phase == part.phase and merged[-1].name == part.name:
            merged[-1].facts.extend(part.facts)
        else:
            merged.append(part)
    return merged


def _check_outcome(part: _Part) -> str:
    """A check's outcome: failed, passed or "" (still running, or nothing to tell)."""
    commands = [fact for fact in part.facts if _command(fact) and fact.end_ms is not None]
    tests = [fact for fact in commands if fact.is_test]
    if tests:
        last = tests[-1]
        return "failed" if failed_tests(last) else "passed" if passed_tests(last) else ""
    return "" if not commands else "failed" if _failed(commands[-1]) else "passed"


def _titled(parts: list[_Part]) -> list[tuple[str, str]]:
    """Each part's (title, mark-to-be): the fixed titles of SPEC-2."""
    titles: list[tuple[str, str]] = []
    looked = changed = False
    failures = 0
    last_check = ""
    for part in parts:
        outcome = ""
        if part.phase == LOOK:
            title = "Looking again" if looked else "Looking around"
            looked = True
        elif part.phase == CHANGE:
            if last_check == "failed":
                title = "Fixing it"
            else:
                title = "More changes" if changed else "First change"
            changed = True
        elif part.phase == CHECK:
            outcome = _check_outcome(part)
            tests = any(fact.is_test for fact in part.facts)
            if outcome == "failed":
                failures += 1
                failed = "The test run failed" if tests else "A command failed"
                title = "Failed again" if failures > 1 else failed
            elif outcome == "passed" and failures and last_check == "failed":
                title = "The tests pass now" if tests else "It passes now"
            else:
                title = "Running the tests" if tests else "Running commands"
            if outcome == "passed":
                failures = 0
            last_check = outcome or last_check
        elif part.phase == HELPER:
            title = f"Helper: {part.name}" if part.name else "Helper"
        else:
            title = "Writing the reply"
        titles.append((title, outcome))
    return titles


def _counts_line(part: _Part) -> str:
    """A closed chapter's one line of counts."""
    if part.phase == CHANGE:
        files: dict[str, list] = {}
        for fact in part.facts:
            if _edit(fact):
                entry = files.setdefault(fact.subject, [0, 0, False])
                entry[0] += fact.added
                entry[1] += fact.removed
                entry[2] = entry[2] or fact.new_file
        shown = []
        for path, (added, removed, new) in list(files.items())[:3]:
            shown.append(
                " ".join(
                    part
                    for part in (
                        _activity.name_of(path),
                        "new" if new else "",
                        _activity.counts(added, removed),
                    )
                    if part
                )
            )
        more = len(files) - len(shown)
        return " · ".join(shown) + (f" · {more} more" if more > 0 else "")
    if part.phase == LOOK:
        reads = sum(fact.tool == "read" for fact in part.facts)
        searches = sum(fact.tool in {"grep", "glob"} for fact in part.facts)
        words = [f"read {reads} file{'s' if reads != 1 else ''}"] if reads else []
        words += [f"searched {searches} time{'s' if searches != 1 else ''}"] if searches else []
        return ", ".join(words).capitalize()
    if part.phase == CHECK:
        commands = [fact for fact in part.facts if _command(fact) and fact.end_ms is not None]
        if commands:
            last = commands[-1]
            return f"{last.subject}: " + ("failed ✗" if _failed(last) else "passed")
    return ""


def _step_line(fact: StepFact, now_ms: int):
    """One step of the open chapter, in the words of the conversation and the panel."""
    running = fact.end_ms is None
    length = (now_ms if running else fact.end_ms) - fact.start_ms
    if fact.kind == "you":
        answer = {
            "yes": "You said yes to",
            "session": "You said yes to",
            "no": "You said no to",
        }.get(fact.answer, "Asked about")
        return _activity.StepLine(
            fact.start_ms, "you", f"{answer} {fact.subject}".strip(), _activity.took(length), "",
            False, (fact.id,), running,
        )  # fmt: skip
    if fact.kind in {"think", "other"}:
        return None
    if fact.state == "refused":
        text, mark = f"Did not run {fact.subject or fact.tool}", "refused"
    else:
        text = step_sentence(fact.tool, fact.subject, running=running)
        mark = "failed" if _failed(fact) else ""
    right = _activity.counts(fact.added, fact.removed) if _edit(fact) else _activity.took(length)
    kind = fact.kind if fact.kind in {"read", "edit", "run"} else "run"
    return _activity.StepLine(fact.start_ms, kind, text, right, mark, False, (fact.id,), running)


def _chapter(part: _Part, title: str, mark: str, now_ms: int, lines=()):
    start = part.start()
    return _activity.Chapter(
        title=title,
        mark=mark,
        at_ms=start,
        duration_ms=part.end(now_ms) - start,
        open=part.running(),
        lines=tuple(lines),
        step_ids=tuple(fact.id for fact in part.facts),
        # Intermediate model turns propose the operations listed separately.
        source_seqs=tuple(
            fact.source_seq
            for fact in part.facts
            if fact.source_seq and (fact.kind != "think" or "reply" in fact.flags)
        ),
    )


def _rounds(parts: list[_Part], titles: list[tuple[str, str]], now_ms: int) -> list:
    """A long task's chapters: the first look stays; from the first change on, a round
    is the changes and the check after them; the oldest rounds fold into one row."""
    head = 0
    while head < len(parts) and parts[head].phase not in {CHANGE, CHECK}:
        head += 1
    rows = [
        _chapter(part, titles[index][0], "✓", now_ms) for index, part in enumerate(parts[:head])
    ]
    reply = parts[-1] if parts and parts[-1].phase == REPLY else None
    body = parts[head : len(parts) - (1 if reply else 0)]
    rounds: list[_Part] = []
    outcomes: list[str] = []
    current: _Part | None = None
    for part in body:
        if current is None:
            current = _Part("round")
        current.facts.extend(part.facts)
        if part.phase == CHECK and not part.running():
            rounds.append(current)
            outcomes.append(_check_outcome(part))
            current = None
    open_round = current
    if open_round is not None:
        rounds.append(open_round)
        outcomes.append("")
    numbered = list(enumerate(zip(rounds, outcomes, strict=True), 1))
    closed = [(n, part, outcome) for n, (part, outcome) in numbered if not part.running()]
    running = [(n, part) for n, (part, _outcome) in numbered if part.running()]
    if len(numbered) > 6 and len(closed) > ROUNDS_KEPT:
        folded, closed = closed[:-ROUNDS_KEPT], closed[-ROUNDS_KEPT:]
        passed = sum(outcome == "passed" for _n, _part, outcome in folded)
        group = _Part("round")
        for _n, part, _outcome in folded:
            group.facts.extend(part.facts)
        span = f"Rounds {folded[0][0]}–{folded[-1][0]}"
        if passed == 0:
            title, mark = f"{span} failed", "✗"
        elif passed == len(folded):
            title, mark = f"{span} passed", "✓"
        else:
            title, mark = f"{span} · {passed} passed", "✗"
        rows.append(_chapter(group, title, mark, now_ms))
    for n, part, outcome in closed:
        word = {"failed": " failed", "passed": " passed"}.get(outcome, "")
        rows.append(_chapter(part, f"Round {n}{word}", "✗" if outcome == "failed" else "✓", now_ms))
    for n, part in running:
        doing = {CHANGE: "changing", CHECK: "testing", LOOK: "looking", HELPER: "with a helper"}
        phase = next((p.phase for p in reversed(body) if p.running()), CHECK)
        lines = [line for fact in part.facts[-OPEN_LINES:] if (line := _step_line(fact, now_ms))]
        rows.append(
            _chapter(part, f"Round {n} · {doing.get(phase, 'working')}", "⚙", now_ms, lines)
        )
    if reply is not None:
        rows.append(_chapter(reply, "Writing the reply", "⚙" if reply.running() else "✓", now_ms))
    return rows


def chapters(facts: tuple[StepFact, ...], *, now_ms: int) -> tuple:
    """Track's chapters, oldest first, at most MAX_ROWS: each with its fixed title, its
    mark (⚙ open, ✓ closed, ✗ a failed check), its start and length; the open chapter
    lists its newest steps, the newest closed one a line of counts."""
    parts = _joined(_parts(facts), now_ms)
    if not parts:
        return ()
    titles = _titled(parts)
    if len(parts) > GROUP_AFTER:
        rows = _rounds(parts, titles, now_ms)
    else:
        rows = []
        for part, (title, outcome) in zip(parts, titles, strict=True):
            mark = "⚙" if part.running() else "✗" if outcome == "failed" else "✓"
            lines = []
            if part.running():
                lines = [
                    line
                    for fact in part.facts[-OPEN_LINES:]
                    if (line := _step_line(fact, now_ms)) is not None
                ]
            rows.append(_chapter(part, title, mark, now_ms, lines))
        closed = [index for index, part in enumerate(parts) if not part.running()]
        if closed:
            newest = closed[-1]
            text = _counts_line(parts[newest])
            if text:
                line = _activity.StepLine(
                    rows[newest].at_ms, "", text, "", "", False, rows[newest].step_ids, False
                )
                rows[newest] = _activity.Chapter(**{**rows[newest].__dict__, "lines": (line,)})
    if len(rows) > MAX_ROWS:
        rows = rows[:1] + rows[-(MAX_ROWS - 1) :]
    return tuple(rows)


# The files board ------------------------------------------------------------------


def _shelf(names: list[tuple[str, str]]) -> tuple[str, ...]:
    """A shelf's names, each with its mark; past SHELF_NAMES grouped by folder."""
    if len(names) <= SHELF_NAMES:
        return tuple(
            f"{mark} {_activity.name_of(path)}" if mark else _activity.name_of(path)
            for path, mark in names
        )
    folders: dict[str, list[str]] = {}
    for path, mark in names:
        folder = path.split("/", 1)[0] + "/" if "/" in path else "./"
        folders.setdefault(folder, []).append(mark)
    shown = []
    for folder, marks in folders.items():
        mark = marks[0] if marks and all(other == marks[0] for other in marks) else ""
        shown.append(f"{mark} {folder} {len(marks)}".strip())
    return tuple(shown)


def board(facts: tuple[StepFact, ...], *, done: bool = False):
    """The files board: a read puts a file on *looked*, an edit on *changed*, a test run
    started after its last change on *checked* (⚙ while it runs), a pass with a plan
    item done (or the task's end, ``done``) on *settled*; a failed run sends its files
    back to *changed* with ✗. Documents (.md .rst .txt) settle without a test (◦)."""
    shelf: dict[str, str] = {}  # path: looked, changed, checked, settled
    mark: dict[str, str] = {}
    changed_at: dict[str, int] = {}  # a file's last change
    untested_since: dict[str, int] = {}  # its first change since a test run passed it
    passed: set[str] = set()  # checked files whose last test run passed
    for fact in facts:
        path = fact.subject
        if fact.tool == "read" and path and fact.kind not in NOT_STEPS:
            if shelf.get(path) in (None, "looked"):
                shelf[path], mark[path] = "looked", ""
        elif _edit(fact) and path:
            changed_at[path] = fact.start_ms
            passed.discard(path)
            if not _doc(path):
                untested_since.setdefault(path, fact.start_ms)
            if _doc(path):
                shelf[path], mark[path] = "settled", "◦"
            else:
                shelf[path], mark[path] = "changed", ""
        elif _command(fact) and fact.is_test:
            if fact.end_ms is None or passed_tests(fact) or failed_tests(fact):
                checked = [
                    file
                    for file, where in shelf.items()
                    if where in {"changed", "checked"} and changed_at.get(file, 0) <= fact.start_ms
                ]
                for file in checked:
                    if fact.end_ms is None:
                        shelf[file], mark[file] = "checked", "⚙"
                    elif _failed(fact):
                        shelf[file], mark[file] = "changed", "✗"
                        passed.discard(file)
                    else:
                        shelf[file], mark[file] = "checked", ""
                        passed.add(file)
                        untested_since.pop(file, None)
        elif "plan_done" in fact.flags:
            for file in list(passed):
                shelf[file], mark[file] = "settled", ""
            passed.clear()
    if done:
        for file in passed:
            shelf[file], mark[file] = "settled", ""

    def on(where: str) -> tuple[str, ...]:
        return _shelf([(path, mark[path]) for path, place in shelf.items() if place == where])

    untested = [
        untested_since[path]
        for path, place in shelf.items()
        if path in untested_since and (place == "changed" or (place == "checked" and mark[path]))
    ]
    return _activity.Board(
        looked=on("looked"),
        changed=on("changed"),
        checked=on("checked"),
        settled=on("settled"),
        oldest_change_ms=min(untested) if untested else None,
    )


# Still open -------------------------------------------------------------------------


def still_open(facts: tuple[StepFact, ...], *, jobs: tuple[str, ...] = ()) -> tuple[str, ...]:
    """What the task leaves open, one line each: a failed run not passed since, code
    files changed since the last passing test run, background commands still running
    (``jobs``), changes that cannot be undone."""
    lines: list[str] = []
    # A failed run not passed since: per command, the first failure after its last pass.
    first_failure: dict[str, StepFact] = {}
    for fact in facts:
        if _passed(fact):
            first_failure.pop(fact.key, None)
        elif _failed(fact):
            first_failure.setdefault(fact.key, fact)
    for fact in first_failure.values():
        lines.append(f"✗ {fact.subject}: no pass since {_activity.clock(fact.start_ms)}")
    # Code files changed since the last passing test run.
    last_pass = max((fact.start_ms for fact in facts if passed_tests(fact)), default=-1)
    untested: dict[str, int] = {}
    for fact in facts:
        if _edit(fact) and fact.subject and not _doc(fact.subject):
            if fact.start_ms > last_pass:
                untested.setdefault(fact.subject, fact.start_ms)
    if len(untested) == 1:
        ((path, at),) = untested.items()
        lines.append(f"▓ {_activity.name_of(path)} untested since {_activity.clock(at)}")
    elif untested:
        oldest = min(untested.values())
        lines.append(f"▓ {len(untested)} code files untested · oldest {_activity.clock(oldest)}")
    lines += [f"█ {command} runs in the background" for command in jobs]
    for fact in facts:
        if fact.can_undo is False and fact.state != "refused":
            lines.append(f"! {fact.subject or fact.tool} cannot be undone")
    return tuple(lines)
