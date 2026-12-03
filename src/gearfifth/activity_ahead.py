"""The line ahead (SPEC-2, section 2): what the agent will likely do next, when it will
need you, how its running step compares with its usual time, and how good these
guesses have been. Fixed rules over recorded steps; no model call, no clock (time
comes in as arguments), bounded work.

History tables, fed alike by this folder's saved sessions (``Tables.add`` with the
rows activity_history.py makes) and by the live session:

- D[key]: the last 5 durations of each action (key: the action's (tool, subject), the
  key "again" uses); per kind, the last 20, for an action never seen.
- M[model]: the last 10 model turns.
- T[after]: what came next after each outcome (start, answer, read, edit, run,
  run_failed, test_passed, test_failed), as (kind, subject) with counts.
- A[(key, permission)]: whether the action was asked, and the answers.
- S[permission]: stretches of agent time from one of your turns to the next need.
"""

from __future__ import annotations

from collections import Counter, deque
from dataclasses import dataclass, field, replace

from .activity import Forecast, Line, Scores, Usual, You

DURATIONS = 5  # D keeps this many per action
KIND_DURATIONS = 20
MODEL_TURNS = 10
STRETCHES = 20
KEYS = 2000  # D's actions at most; the oldest go first
CHAIN = 4  # hollow steps at most
FUTURE_CELLS = 11
FUTURE_CELL_MS = 4000
SAMPLES = 3  # fewer of the needed kind: no forecast
LIKELY = 0.6  # share of the cases for "likely" (3+ cases; 5+ for the plain next kind)
FREE_MS = 60_000  # the You row's low end from here on: free
# A hold's words, by what held it (core/holds.py).
HELD_WORDS = {
    "you": "Held by you",
    "rule": "Held by your rule",
    "fence": "Held at your fence",
    "budget": "Held by your budget",
    "untested": "Held: code is untested",
}
OUTCOMES = ("start", "answer", "read", "edit", "run", "run_failed", "test_passed", "test_failed")


def median(values) -> int:
    ordered = sorted(values)
    if not ordered:
        return 0
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) // 2


def percentile(values, share: float) -> int:
    ordered = sorted(values)
    if not ordered:
        return 0
    return ordered[min(len(ordered) - 1, max(0, round(share * (len(ordered) - 1))))]


def rounded(low: int, high: int) -> tuple[int, int]:
    """A range rounded outward: 5 s under a minute, 15 s under 5 minutes, then minutes."""

    def step(value):
        return 5_000 if value < 60_000 else 15_000 if value < 300_000 else 60_000

    low = max(0, low) // step(low) * step(low)
    high = -(-max(high, low) // step(high)) * step(high)
    return low, max(high, low + step(high) if high == low else high)


def _minutes(value: int) -> str:
    whole, rest = divmod(value // 1000, 60)
    return f"{whole}:{rest:02d}" if rest else f"{whole}"


def span_words(low: int, high: int) -> str:
    """A rounded range in words: "10–25s", "1:15–2:30 min", "45s–2 min"."""
    if high < 60_000:
        return f"{low // 1000}–{high // 1000}s"
    if low >= 60_000:
        return f"{_minutes(low)}–{_minutes(high)} min"
    return f"{low // 1000}s–{_minutes(high)} min"


def upto_words(high: int) -> str:
    """A range from 0 in words: "10s", "1:15 min"."""
    return f"{high // 1000}s" if high < 60_000 else f"{_minutes(high)} min"


def range_words(low: int, high: int) -> str:
    """'6–9s' for a step's usual time (no rounding)."""
    if high < 60_000:
        return f"{round(low / 1000)}–{round(high / 1000)}s"
    return f"{round(low / 60_000)}–{round(high / 60_000)} min"


@dataclass
class _TransitionsByKind:
    """Totals and the most frequent subject for each kind of next action."""

    source: Counter
    totals: Counter[str] = field(default_factory=Counter)
    leaders: dict[str, tuple[str, int]] = field(default_factory=dict)

    def record(self, kind: str, subject: str, added: int, count: int) -> None:
        self.totals[kind] += added
        leader = self.leaders.get(kind)
        if leader is None or count > leader[1]:
            self.leaders[kind] = subject, count


@dataclass
class Tables:
    """The history tables, bounded."""

    durations: dict[tuple[str, str], deque] = field(default_factory=dict)
    kinds: dict[str, deque] = field(default_factory=dict)
    model: dict[str, deque] = field(default_factory=dict)
    nexts: dict[str, Counter] = field(default_factory=dict)
    asked: dict[tuple[tuple[str, str], str], Counter] = field(default_factory=dict)
    stretches: dict[str, deque] = field(default_factory=dict)
    _by_kind: dict[str, _TransitionsByKind] = field(
        default_factory=dict, init=False, compare=False, repr=False
    )

    def add(self, row: dict) -> None:
        """One history row (see activity_history.py); rows of an unknown type are skipped."""
        if not isinstance(row, dict):
            return
        kind = row.get("type")
        duration = row.get("duration_ms")
        duration = duration if type(duration) is int and duration >= 0 else None
        if kind == "step":
            key = (str(row.get("tool") or ""), str(row.get("subject") or ""))
            step_kind = str(row.get("kind") or "other")
            if step_kind not in {"read", "edit", "run"}:
                return  # the model's bookkeeping (a plan update) is no step on the line
            if duration is not None and row.get("answer") != "no":
                self.step_time(key, step_kind, duration)  # a no never ran: no time
            self.next_after(str(row.get("after") or "start"), step_kind, key[1])
            self.was_asked(
                key,
                str(row.get("permission") or ""),
                bool(row.get("asked")),
                str(row.get("answer") or ""),
            )
        elif kind == "model" and duration is not None:
            self.model_turn(str(row.get("model") or ""), duration)
        elif kind == "end" and row.get("stop", "completed") == "completed":
            # Only the agent's own finish: a stop, a limit or a fault is no "end next".
            self.next_after(str(row.get("after") or "start"), "end", "")
        elif kind == "stretch" and duration is not None:
            self.stretch(str(row.get("permission") or ""), duration)

    def step_time(self, key, kind: str, duration: int) -> None:
        if key not in self.durations and len(self.durations) >= KEYS:
            self.durations.pop(next(iter(self.durations)))
        self.durations.setdefault(key, deque(maxlen=DURATIONS)).append(duration)
        self.kinds.setdefault(kind, deque(maxlen=KIND_DURATIONS)).append(duration)

    def model_turn(self, model: str, duration: int) -> None:
        self.model.setdefault(model, deque(maxlen=MODEL_TURNS)).append(duration)

    def next_after(self, after: str, kind: str, subject: str) -> None:
        counts = self.nexts.get(after)
        if counts is None:
            counts = self.nexts[after] = Counter()
            self._by_kind[after] = _TransitionsByKind(counts)
        counts[kind, subject] += 1
        groups = self._by_kind.get(after)
        if groups is not None and groups.source is counts:
            groups.record(kind, subject, 1, counts[kind, subject])

    def transitions_by_kind(self, after: str, counts: Counter) -> _TransitionsByKind:
        groups = self._by_kind.get(after)
        if groups is not None and groups.source is counts:
            return groups
        # Callers may seed or replace a raw counter and continue updating it themselves.
        groups = _TransitionsByKind(counts)
        for (kind, subject), count in counts.items():
            groups.record(kind, subject, count, count)
        return groups

    def was_asked(self, key, permission: str, asked: bool, answer: str) -> None:
        tally = self.asked.setdefault((key, permission), Counter())
        tally["asked" if asked else "not"] += 1
        if answer:
            tally[answer] += 1

    def stretch(self, permission: str, duration: int) -> None:
        self.stretches.setdefault(permission, deque(maxlen=STRETCHES)).append(duration)

    def turns(self, model: str) -> list[int]:
        """The model's turns; any model's when this one has too few."""
        own = list(self.model.get(model, ()))
        if len(own) >= SAMPLES:
            return own
        return [value for turns in self.model.values() for value in turns][-MODEL_TURNS:]


@dataclass
class Score:
    """Promises kept (the You row's ranges) or guesses right (the first hollow step),
    over the whole session; ``marks`` keeps the newest 10 (✓ kept, ✗ missed)."""

    right: int = 0
    checked: int = 0
    marks: str = ""
    widen: bool = False  # 2 of the last 5 missed: the low end uses the 10th percentile

    def check(self, kept: bool) -> None:
        self.checked += 1
        self.right += kept
        self.marks = (self.marks + ("✓" if kept else "✗"))[-10:]
        recent = self.marks[-5:]
        if recent.count("✗") >= 2:
            self.widen = True
        elif recent == "✓✓✓✓✓":
            self.widen = False

    @property
    def poor(self) -> bool:
        """Below half over 6+ checks: no good guess."""
        return self.checked >= 6 and 2 * self.right < self.checked


@dataclass(frozen=True)
class Running:
    """A step that runs now, as the line ahead needs it."""

    key: tuple[str, str]
    kind: str
    subject: str
    started_ms: int  # since the task started
    is_test: bool = False


@dataclass(frozen=True)
class Asked:
    """The open question: the step that would run after a yes."""

    key: tuple[str, str]
    kind: str
    subject: str
    is_test: bool = False


@dataclass(frozen=True)
class State:
    """The task as the line ahead reads it. Times: ms since the task started."""

    now_ms: int
    permission: str = "ask"  # ask, auto, sandbox
    model: str = ""
    running: tuple[Running, ...] = ()
    asked: Asked | None = None
    last: tuple[str, str] = ("start", "")  # the last outcome (OUTCOMES) and its subject
    last_test: str = ""  # the last test command run in the task
    last_test_failed: bool = False
    last_test_told: bool = True  # its exit status says how the tests went
    test_passed_after_edit: bool = False
    plan_open: bool = False
    plan_item: str = ""  # the plan item in progress, when no edit happened since it began
    last_edited: str = ""
    failing_paths: tuple[str, ...] = ()  # files a failing output names that the task touched
    read_paths: tuple[str, ...] = ()
    edits: int = 0
    edits_then_test: int = 0  # edits a test command followed
    session_yes: tuple[tuple[str, str], ...] = ()
    held: bool = False
    held_by: str = "you"  # you, rule, fence, budget, untested
    after_no: bool = False
    guesses_poor: bool = False  # step guesses fell below half over 6+ checks
    keep_an_eye: bool = False
    since_turn_ms: int = 0  # agent time since your last turn
    promise_high_at: int | None = None  # absolute: the current promise's high end
    now_abs: int = 0
    widen: bool = False


@dataclass(frozen=True)
class Ahead:
    line: Line
    you: You
    usual: Usual | None
    next_step: Forecast | None  # the first hollow step after any running one (for the score)


def _sure(durations) -> str:
    if len(durations) >= SAMPLES and max(durations) <= 2 * min(durations):
        return "sure"
    return "likely" if len(durations) >= 2 else "guess"


def _length(tables: Tables, key, kind: str) -> tuple[int, int, int] | None:
    """(median, fastest, slowest) of an action, else of its kind; None with too few."""
    own = list(tables.durations.get(key, ()))
    if own:
        return median(own), min(own), max(own)
    kinds = list(tables.kinds.get(kind, ()))
    if len(kinds) >= SAMPLES:
        return median(kinds), min(kinds), max(kinds)
    return None


def _asks(state: State, tables: Tables, kind: str, key) -> bool:
    if state.permission == "sandbox" or kind not in {"edit", "run"}:
        return False
    if state.permission == "auto":
        tally = tables.asked.get((key, "auto"), Counter())
        return tally["asked"] > tally["not"]
    return key not in state.session_yes


def _pick(counter: Counter | None, cases: int) -> tuple[tuple[str, str], str, int] | None:
    """The most common next, its certainty and how many cases there were."""
    if not counter:
        return None
    total = sum(counter.values())
    (kind, subject), count = counter.most_common(1)[0]
    sure = "likely" if total >= cases and count / total >= LIKELY else "guess"
    return (kind, subject), sure, total


def _next(state: State, tables: Tables, last: tuple[str, str], edited: bool):
    """The step after outcome ``last`` by the first rule that fits, as (kind, subject,
    sure, why); None when nothing can be said."""
    after, _subject = last
    if after in {"test_failed", "test_passed"}:
        picked = _pick(tables.nexts.get(after), SAMPLES)
        if picked is None:
            return None
        (kind, target), sure, _total = picked
        if kind == "edit" and after == "test_failed":
            target = (
                (state.failing_paths[0] if state.failing_paths else "")
                or state.last_edited
                or target
            )
        what = {"end": "the end", "edit": "an edit", "run": "a command"}.get(kind, "a look around")
        failed = "failed" if after == "test_failed" else "passing"
        return kind, target, sure, f"after a {failed} test run, usually {what}"
    if (
        after == "edit"
        and state.last_test
        and state.edits
        and 2 * state.edits_then_test >= state.edits
    ):
        sure = (
            "likely"
            if state.edits >= SAMPLES and state.edits_then_test / state.edits >= LIKELY
            else "guess"
        )
        return "run", state.last_test, sure, "the tests ran after half the edits"
    if state.plan_item and not edited:
        words = {word for word in _words(state.plan_item) if len(word) >= 4}
        for path in state.read_paths:
            if words & set(_words(path)):
                return "edit", path, "guess", f"plan: {state.plan_item}"
    counter = tables.nexts.get(after)
    if not counter:
        return None
    groups = tables.transitions_by_kind(after, counter)
    total = sum(groups.totals.values())
    kind, count = groups.totals.most_common(1)[0]
    sure = "likely" if total >= 5 and count / total >= LIKELY else "guess"
    # Tied subjects never meet the 60% threshold, so either leader gives the same result.
    top, number = groups.leaders[kind]
    target = top if number / count >= LIKELY else ""
    if kind == "edit" and state.last_edited:
        target = state.last_edited
    return kind, target, sure, "usually next"


def _words(text: str) -> list[str]:
    word, words = "", []
    for char in text.lower():
        if char.isalnum():
            word += char
        elif word:
            words.append(word)
            word = ""
    if word:
        words.append(word)
    return words


def _outcome(kind: str, subject: str, is_test: bool, failed: bool) -> tuple[str, str]:
    if kind == "run":
        if is_test:
            return ("test_failed" if failed else "test_passed"), subject
        return ("run_failed" if failed else "run"), subject
    if kind in {"edit", "read"}:
        return kind, subject
    return "answer", subject


def _tool(kind: str, subject: str) -> str:
    return {"edit": "edit", "run": "shell", "read": "read"}.get(kind, kind)


@dataclass(frozen=True)
class Hollow:
    """A forecast step with its model gap before it and its length, fastest and slowest."""

    forecast: Forecast
    gap_low: int = 0
    gap_high: int = 0
    low: int = 0
    high: int = 0


def chain(state: State, tables: Tables) -> tuple[list[Hollow], bool]:
    """At most CHAIN hollow steps (the first rule that fits, each one median model turn
    after the last; a guess ends it), and whether a record was missing."""
    turns = tables.turns(state.model)
    if len(turns) < SAMPLES:
        return [], True
    gap, gap_low, gap_high = median(turns), min(turns), max(turns)
    steps: list[Hollow] = []
    at, last = state.now_ms, state.last
    if state.running:
        run = state.running[-1]
        elapsed = state.now_ms - run.started_ms
        durations = list(tables.durations.get(run.key, ()))
        if not durations:
            return [
                Hollow(Forecast(run.kind, run.subject, at, 0, "guess", False, "first run here"))
            ], False
        middle, fastest, slowest = median(durations), min(durations), max(durations)
        sure = _sure(durations)
        rest = max(0, middle - elapsed)
        why = f"usually {range_words(fastest, slowest)}"
        steps.append(
            Hollow(
                Forecast(run.kind, run.subject, at, rest, sure, False, why),
                0,
                0,
                max(0, fastest - elapsed),
                max(0, slowest - elapsed),
            )
        )
        if sure == "guess":
            return steps, False
        at += rest
        if run.is_test:
            if state.last_test == run.subject:
                fails = state.last_test_failed
            else:
                fails = sum(tables.nexts.get("test_failed", Counter()).values()) > sum(
                    tables.nexts.get("test_passed", Counter()).values()
                )
            last = _outcome("run", run.subject, True, fails)
        else:
            last = _outcome(run.kind, run.subject, False, False)
    elif state.test_passed_after_edit and not state.plan_open:
        end = Forecast("end", "", at + gap, 0, "likely", False, "a passing test run ends it")
        return [Hollow(end, gap_low, gap_high)], False
    edited = False
    while len(steps) < CHAIN:
        guess = _next(state, tables, last, edited)
        if guess is None:
            return steps, not steps
        kind, subject, sure, why = guess
        at += gap
        if kind == "end":
            steps.append(Hollow(Forecast("end", "", at, 0, sure, False, why), gap_low, gap_high))
            break
        key = (_tool(kind, subject), subject)
        length = _length(tables, key, kind)
        if length is None:
            return steps, not steps
        middle, fastest, slowest = length
        asks = _asks(state, tables, kind, key)
        steps.append(
            Hollow(
                Forecast(kind, subject, at, middle, sure, asks, why),
                gap_low,
                gap_high,
                fastest,
                slowest,
            )
        )
        at += middle
        if sure == "guess":
            break
        is_test = kind == "run" and subject == state.last_test and state.last_test_told
        last = _outcome(kind, subject, is_test, is_test and state.last_test_failed)
        edited = edited or kind == "edit"
    return steps, False


def future(steps: list[Hollow], now_ms: int) -> tuple[str, ...]:
    """The 11 future cells of 4 s from now: think, step, you, end or "" (no forecast)."""
    spans, at = [], now_ms
    for hollow in steps:
        forecast = hollow.forecast
        if forecast.start_ms > at:
            spans.append((at, forecast.start_ms, "think"))
        if forecast.kind == "end":
            spans.append((forecast.start_ms, forecast.start_ms + 1, "end"))
            break
        stop = forecast.start_ms + max(1, forecast.length_ms)
        spans.append((forecast.start_ms, stop, "you" if forecast.asks else "step"))
        at = stop
    rank = {"you": 4, "end": 3, "step": 2, "think": 1, "": 0}
    cells = []
    for index in range(FUTURE_CELLS):
        low, high = now_ms + index * FUTURE_CELL_MS, now_ms + (index + 1) * FUTURE_CELL_MS
        best = ""
        for start, stop, kind in spans:
            if start < high and stop > low and rank[kind] > rank[best]:
                best = kind
        cells.append(best)
    return tuple(cells)


def need_range(steps: list[Hollow]) -> tuple[int, int] | None:
    """How long until the chain's first need (a step that asks, or the end): the
    fastest and slowest sums of what comes before it; None with no need in the chain."""
    low = high = 0
    for hollow in steps:
        low, high = low + hollow.gap_low, high + hollow.gap_high
        if hollow.forecast.asks or hollow.forecast.kind == "end":
            return low, high
        low, high = low + hollow.low, high + hollow.high
    return None


def you_row(
    state: State,
    tables: Tables,
    steps: list[Hollow],
    scores: Scores,
    *,
    question: bool,
    done: bool,
) -> You:
    """The You row: when you are needed next, in the calm view's words."""
    right, checked = scores.you_right, scores.you_checked
    if done:
        return You("done", "Your turn", None, None, None, right, checked)
    if question:
        return You("look_now", "Needs you now", None, None, None, right, checked)
    if state.held:
        if state.held_by == "you":
            return You("held", "Held by you", None, None, None, right, checked)
        words = HELD_WORDS.get(state.held_by, HELD_WORDS["rule"])
        return You("look_now", words, None, None, None, right, checked)
    if checked >= 6 and right * 2 < checked:
        return You("soon", "Needs you soon, no good guess", None, None, None, right, checked)
    span = need_range(steps)
    if span is None:
        stretches = list(tables.stretches.get(state.permission, ()))
        if len(stretches) >= SAMPLES:
            low = percentile(stretches, 0.10 if state.widen else 0.25) - state.since_turn_ms
            high = percentile(stretches, 0.75) - state.since_turn_ms
            span = (low, high)
    if span is None:
        if state.permission == "ask":
            return You(
                "soon", "Needs you soon: it asks before changes", None, None, None, right, checked
            )
        return You("soon", "No record yet to say when", None, None, None, right, checked)
    if state.promise_high_at is not None and state.now_abs > state.promise_high_at:
        return You(
            "soon", "Needs you any moment, later than usual", None, None, None, right, checked
        )
    low, high = rounded(max(0, span[0]), max(0, span[1]))
    if state.keep_an_eye or low < FREE_MS:
        words = (
            f"Needs you within about {upto_words(high)}"
            if low == 0
            else f"Needs you in about {span_words(low, high)}"
        )
        return You("soon", words, low, high, None, right, checked)
    return You("free", f"Free for about {span_words(low, high)}", low, high, None, right, checked)


def usual_of(tables: Tables, running: Running | None) -> Usual | None:
    """The running step's usual time, once it has run 3 times before."""
    if running is None:
        return None
    durations = list(tables.durations.get(running.key, ()))
    if len(durations) < SAMPLES:
        return None
    return Usual(running.subject, len(durations), min(durations), max(durations), median(durations))


def ahead(state: State, tables: Tables, scores: Scores, *, question: bool, done: bool) -> Ahead:
    """The line, the You row and the usual for one moment."""
    blank = state.held or state.after_no or done
    steps = [] if blank else _kept(state, chain(state, tables)[0])
    shown, if_yes = steps, ()
    if question and state.asked is not None and not state.held:
        asked = state.asked
        yes = replace(
            state,
            running=(Running(asked.key, asked.kind, asked.subject, state.now_ms, asked.is_test),),
        )
        shown = _kept(state, chain(yes, tables)[0])
        if_yes = tuple(hollow.forecast for hollow in shown)
    cells = future(shown, state.now_ms)
    line = Line(
        cells,
        FUTURE_CELL_MS,
        (),
        () if question else tuple(hollow.forecast for hollow in steps),
        if_yes,
        "you say what to do instead" if question else "",
        next((cell for cell, kind in enumerate(cells) if kind == "you"), None),
    )
    you = you_row(state, tables, steps, scores, question=question, done=done)
    running = state.running[-1] if state.running else None
    hollow_next = next(
        (hollow.forecast for hollow in steps if running is None or hollow is not steps[0]), None
    )
    return Ahead(line, you, usual_of(tables, running), hollow_next)


def _kept(state: State, steps: list[Hollow]) -> list[Hollow]:
    """Once step guesses fell below half over 6+ checks, only the "sure" rows stay."""
    if state.guesses_poor:
        return [hollow for hollow in steps if hollow.forecast.sure == "sure"]
    return steps


def keep_an_eye_after(usual: Usual | None) -> int | None:
    """When a command running past its usual raises Keep an eye: max(2 × slowest,
    slowest + 30 s), with 3+ runs; None means the plain 2 min / 60 s rules."""
    if usual is None or usual.runs < SAMPLES:
        return None
    return max(2 * usual.high_ms, usual.high_ms + 30_000)
