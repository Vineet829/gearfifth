"""The line ahead (SPEC-2, section 2): forecasts, the You row, the score and the meter,
from recorded event lists and this folder's history (activity_fixtures.HISTORY)."""

import time
from collections import Counter

from activity_fixtures import Recorder, at, example_events, moment

from gearfifth.activity import ActivityModel, Forecast, Line, Scores, Usual, You
from gearfifth.activity_ahead import (
    Running,
    Score,
    State,
    Tables,
    ahead,
    chain,
    keep_an_eye_after,
    rounded,
    span_words,
    upto_words,
    you_row,
)

BLANK = ("",) * 11


def events_until(seconds: float) -> Recorder:
    """A recorder holding the example's events before ``seconds``, to go on from."""
    events = [event for event in example_events() if event["ts_ms"] < at(seconds)]
    record = Recorder()
    record.seq, record.events = len(events), events
    return record


def tables(turns=(5_000, 6_000, 7_000), stretches=(), permission="auto") -> Tables:
    made = Tables()
    for turn in turns:
        made.model_turn("coder", turn)
    for stretch in stretches:
        made.stretch(permission, stretch)
    return made


# ------------------------------------------------------------------ forecasts


def test_a_running_test_run_is_measured_against_its_usual_and_the_end_follows():
    shot = moment(43)  # pytest -q runs since 0:38; earlier runs took 8, 6, 9, 8 and 7 s
    assert shot.usual == Usual("pytest -q", 5, 6_000, 9_000, 8_000)
    run, end = shot.line.forecast
    assert run == Forecast("run", "pytest -q", 43_000, 3_000, "sure", False, "usually 6–9s")
    assert (end.kind, end.sure, end.why) == (
        "end",
        "likely",
        "after a passing test run, usually the end",
    )
    assert shot.line.future == ("step", "think", "end", *BLANK[3:])
    assert shot.you == You("soon", "Needs you within about 15s", 0, 15_000, at(38), 2, 3)


def test_after_a_failed_run_the_edit_goes_to_the_file_the_output_names():
    shot = moment(50)  # the run failed at 0:46: "src/parser/names.py:15: AssertionError"
    edit, run = shot.line.forecast
    assert (edit.kind, edit.subject, edit.sure, edit.asks, edit.why) == (
        "edit",
        "src/parser/names.py",
        "likely",
        True,
        "after a failed test run, usually an edit",
    )
    # A test command followed 1 of the task's 2 edits: a guess, and the chain stops.
    assert (run.kind, run.subject, run.sure, run.why) == (
        "run",
        "pytest -q",
        "guess",
        "the tests ran after half the edits",
    )
    assert shot.line.future == ("think", "you", "think", "you", "you", *BLANK[5:])
    assert shot.usual is None


def test_a_question_shows_what_follows_a_yes_and_a_no():
    shot = moment(70)  # asked about pytest -q at 1:00
    assert shot.line.forecast == () and shot.line.if_no == "you say what to do instead"
    first = shot.line.if_yes[0]
    assert first == Forecast("run", "pytest -q", 70_000, 8_000, "sure", False, "usually 6–9s")
    assert shot.line.future[:2] == ("step", "step")
    assert shot.you == You("look_now", "Needs you now", None, None, at(60), 4, 5)


def test_a_done_task_has_no_line_ahead_and_it_is_your_turn():
    shot = moment(95)
    assert shot.line == Line(future=BLANK)
    assert shot.you == You("done", "Your turn", None, None, at(90), 5, 6)


def test_a_command_past_its_usual_raises_keep_an_eye_sooner():
    record = events_until(38.5)
    record.started(38, "s1", "shell", "Run: pytest -q", effects=("execute",))
    # Slowest 9 s: keep an eye from max(18 s, 39 s).
    assert keep_an_eye_after(Usual("pytest -q", 5, 6_000, 9_000, 8_000)) == 39_000
    assert keep_an_eye_after(Usual("pytest -q", 2, 6_000, 9_000, 8_000)) is None
    assert moment(68, record.events).now.level == "working"
    late = moment(83, record.events)
    assert late.now.level == "keep_an_eye"
    assert late.now.lines[0] == "pytest -q has run for 0:45, longer than usual."
    # With no record, today's 2 minute rule stands.
    assert moment(83, record.events, history=False).now.level == "working"


# ------------------------------------------------------------ no forecast


def test_no_record_draws_no_forecast():
    shot = moment(2, history=False)
    assert shot.line == Line(future=BLANK)
    assert shot.you.words == "Needs you soon: it asks before changes"
    steps, missing = chain(State(now_ms=0, permission="auto"), tables(turns=(5_000, 6_000)))
    assert (steps, missing) == ([], True)
    lone = ahead(State(now_ms=0, permission="auto"), Tables(), Scores(), question=False, done=False)
    assert lone.line.forecast == () and lone.you.words == "No record yet to say when"


def test_after_a_no_nothing_is_drawn_until_the_next_step_starts():
    record = events_until(38)
    record.answer(37, "approval-1", "fp-pytest", decision="reject")
    after_no = moment(39, record.events)
    assert after_no.line == Line(future=BLANK)
    record.model(42, [("r9", "read", {"path": "src/parser/core.py"})])
    record.read(42, 43, "r9", "src/parser/core.py")
    assert moment(44, record.events).line.forecast != ()


def test_while_held_nothing_is_drawn():
    state = State(now_ms=10_000, running=(Running(("shell", "pytest -q"), "run", "pytest -q", 0),))
    known = tables()
    known.step_time(("shell", "pytest -q"), "run", 8_000)
    assert ahead(state, known, Scores(), question=False, done=False).line.forecast != ()
    held = ahead(State(now_ms=10_000, held=True), known, Scores(), question=False, done=False)
    assert held.line == Line(future=BLANK)
    assert held.you == You("held", "Held by you")


def test_poor_step_guesses_keep_only_the_sure_rows():
    key = ("shell", "pytest -q")
    known = tables()
    for duration in (6_000, 7_000, 8_000):
        known.step_time(key, "run", duration)
    for _ in range(5):
        known.next_after("test_passed", "end", "")
    running = (Running(key, "run", "pytest -q", 0, True),)
    good = ahead(State(now_ms=2_000, running=running), known, Scores(), question=False, done=False)
    assert [step.sure for step in good.line.forecast] == ["sure", "likely"]
    poor = ahead(
        State(now_ms=2_000, running=running, guesses_poor=True),
        known,
        Scores(),
        question=False,
        done=False,
    )
    assert [step.sure for step in poor.line.forecast] == ["sure"]


def test_frequent_subjects_and_tied_kinds_follow_the_recorded_order():
    known = tables()
    for kind in ("read", "edit"):
        for _ in range(3):
            known.step_time((kind, ""), kind, 1_000)

    def next_kind():
        forecast = chain(State(now_ms=0), known)[0][0].forecast
        return forecast.kind, forecast.subject, forecast.sure

    for path, target in (("a", "a"), ("b", ""), ("b", "b"), ("a", ""), ("a", "a")):
        known.next_after("start", "read", path)
        assert next_kind()[0:2] == ("read", target)
    assert next_kind()[2] == "likely"  # Three of five reads named the same file.
    for _ in range(5):
        known.next_after("start", "edit", "c")
    assert next_kind() == ("read", "a", "guess")
    known.next_after("start", "edit", "c")
    assert next_kind() == ("edit", "c", "guess")


def test_seeded_and_replaced_transition_counts_stay_current():
    seeded = Counter({("read", "old"): 4, ("read", "new"): 1})
    known = tables()
    known.nexts["start"] = seeded
    for _ in range(3):
        known.step_time(("read", ""), "read", 100)
    state = State(now_ms=0)

    def target():
        return chain(state, known)[0][0].forecast.subject

    assert target() == "old"
    known.next_after("start", "read", "new")
    seeded["read", "new"] += 8
    assert target() == "new"
    del known.nexts["start"]
    assert chain(state, known) == ([], True)
    known.next_after("start", "read", "third")
    assert target() == "third"
    known.nexts["start"] = seeded
    del seeded["read", "new"]
    assert target() == "old"


def test_parallel_reused_ids_keep_tied_starts_in_order_until_finish_or_stop():
    record = Recorder()
    record.ask(0, "Read the files")
    record.model(1, [("a", "read", {"path": "first"})])
    record.read(1, 2, "a", "first")
    record.model(3, [("b", "read", {"path": "second"}), ("a", "read", {"path": "again"})])
    record.started(3, "b", "read", "Read second")
    record.started(3, "a", "read", "Read again")
    record.finished(4, "b")
    record.ended(5, stop="cancelled")
    record.ask(6, "A fresh task")
    model = ActivityModel()
    running = []
    for event in record.events:
        model.feed(event)
        task = model.task
        running.append([step.subject for step in model._state(task, event["ts_ms"]).running])
    assert running[-4:] == [["again", "second"], ["again"], [], []]


# ------------------------------------------------------------------ the score


def test_promises_kept_and_missed_and_the_wider_low_end():
    score = Score()
    for kept in (True, True, False, True):
        score.check(kept)
    assert (score.right, score.checked, score.marks, score.widen) == (3, 4, "✓✓✗✓", False)
    score.check(False)  # 2 of the last 5 missed
    assert score.widen
    for _ in range(4):
        score.check(True)
    assert score.widen  # 4 in a row are not enough
    score.check(True)
    assert (score.right, score.checked, score.marks, score.widen) == (8, 10, "✓✓✗✓✗✓✓✓✓✓", False)
    score.check(True)
    assert score.marks == "✓✗✓✗✓✓✓✓✓✓"  # the newest 10
    poor = Score()
    for kept in (True, False, False, True, False, False):
        poor.check(kept)
    assert poor.poor and not Score(3, 6).poor


def test_the_model_checks_each_promise_at_the_next_need():
    # Kept: the questions at 0:21, 0:30, 0:54 and 1:00 and the end at 1:30 came after
    # each low end. Missed: the write at 0:31 had no record of its time, so the promise
    # came from the stretches (at least 5 s), and the question at 0:34 came sooner.
    assert moment(95).scores == Scores(5, 6, "✓✓✗✓✓✓", 9, 9)
    # Missed: asked 2 s after the request, before the promised 5–15 s.
    record = Recorder()
    record.session_started()
    record.ask(0, "Fix it")
    assert moment(0.5, record.events).you.words == "Needs you in about 5–15s"
    call = {"id": "s1", "name": "shell", "arguments": {"command": "pytest -q"}}
    record.model(1, [("s1", "shell", {"command": "pytest -q"})])
    record.question(2, "approval-1", call, "Run: pytest -q", "fp-pytest")
    assert moment(3, record.events).scores == Scores(0, 1, "✗", 0, 0)


def test_a_stop_by_you_is_not_a_need():
    record = events_until(50)
    record.ended(50, stop="cancelled")
    assert moment(52, record.events).scores == moment(49, record.events).scores


def test_below_half_over_six_the_row_has_no_good_guess():
    state = State(now_ms=0, permission="auto")
    known = tables(stretches=(20_000,) * 5)
    assert you_row(state, known, [], Scores(3, 6), question=False, done=False).words == (
        "Needs you in about 20–25s"
    )
    worse = you_row(state, known, [], Scores(2, 6), question=False, done=False)
    assert worse == You("soon", "Needs you soon, no good guess", None, None, None, 2, 6)


# ------------------------------------------------------------- ranges, rounding


def test_ranges_round_outward():
    assert rounded(3_200, 11_800) == (0, 15_000)  # 5 s under a minute
    assert rounded(58_000, 61_000) == (55_000, 75_000)  # 15 s under 5 minutes
    assert rounded(62_000, 290_000) == (60_000, 300_000)
    assert rounded(301_000, 610_000) == (300_000, 660_000)  # whole minutes
    assert rounded(5_000, 5_000) == (5_000, 10_000)  # never a single point
    assert span_words(5_000, 15_000) == "5–15s"
    assert span_words(45_000, 120_000) == "45s–2 min"
    assert span_words(75_000, 150_000) == "1:15–2:30 min"
    assert span_words(120_000, 300_000) == "2–5 min"
    assert (upto_words(10_000), upto_words(75_000)) == ("10s", "1:15 min")


def test_the_you_row_from_the_stretches_soon_or_free():
    known = tables(stretches=(150_000,) * 5)
    state = State(now_ms=0, permission="auto")
    free = you_row(state, known, [], Scores(), question=False, done=False)
    assert free == You("free", "Free for about 2:30–2:45 min", 150_000, 165_000)
    later = State(now_ms=0, permission="auto", since_turn_ms=100_000)
    soon = you_row(later, known, [], Scores(), question=False, done=False)
    assert soon.words == "Needs you in about 50–55s"
    # 2 of the last 5 missed: the low end goes to the 10th percentile.
    mixed = tables(stretches=(10_000, 10_000, *(60_000,) * 8))
    plain = you_row(state, mixed, [], Scores(), question=False, done=False)
    wide = you_row(
        State(now_ms=0, permission="auto", widen=True),
        mixed,
        [],
        Scores(),
        question=False,
        done=False,
    )
    assert (plain.low_ms, wide.low_ms) == (60_000, 10_000)


# ------------------------------------------------------------------- bounded


def test_a_300_step_task_stays_fast():
    record = Recorder()
    record.session_started()
    record.ask(0, "A long task")
    at_s = 1.0
    for number in range(100):
        path = f"src/module_{number % 20}.py"
        record.model(at_s, [(f"r{number}", "read", {"path": path})])
        record.read(at_s, at_s + 0.5, f"r{number}", path)
        record.model(at_s + 1, [(f"e{number}", "edit", {"path": path})])
        record.edit(at_s + 1, at_s + 1.5, f"e{number}", path, f"--- a/{path}\n+++ b/{path}\n")
        record.model(at_s + 2, [(f"s{number}", "shell", {"command": "pytest -q"})])
        record.run(at_s + 2, at_s + 4, f"s{number}", "pytest -q", exit_code=number % 3 and 1)
        at_s += 5
    model = ActivityModel()
    for event in record.events:
        model.feed(event)
    started = time.perf_counter()
    shot = model.snapshot(at(at_s))
    spent = time.perf_counter() - started
    assert len(shot.steps) == 300 and shot.chapters
    assert spent < 0.25, spent


# ------------------------------------------------------- one source of rows


def table_lists(made: Tables) -> dict:
    return {
        name: {key: list(value) for key, value in getattr(made, name).items()}
        for name in ("durations", "kinds", "model", "nexts", "asked", "stretches")
    }


def test_the_live_session_learns_from_the_same_rows_as_saved_ones():
    from gearfifth.activity_history import RowMaker

    events = example_events()
    model = ActivityModel()
    maker, expected = RowMaker(), Tables()
    for event in events:
        model.feed(event)
        for row in maker.feed(event):
            expected.add(row)
    assert table_lists(model.tables) == table_lists(expected)
    # Both asked runs follow the edit before their question, not your answer.
    assert expected.nexts["edit"][("run", "pytest -q")] == 2 and "answer" not in expected.nexts


def test_a_step_is_named_by_the_first_line_everywhere():
    from gearfifth.activity import _Step
    from gearfifth.activity_history import RowMaker

    step = _Step("c1", "docs", "Search the docs: lower\nin 3 files", ("read",), 0, {})
    assert step.key == ("docs", "Search the docs: lower")
    record = Recorder()
    record.session_started()
    record.ask(0, "Look it up")
    record.model(1, [("c1", "docs", {"query": "lower"})])
    record.started(1, "c1", "docs", "Search the docs: lower\nin 3 files")
    record.finished(2, "c1")
    maker = RowMaker()
    rows = [row for event in record.events for row in maker.feed(event)]
    assert [row["subject"] for row in rows if row["type"] == "step"] == ["Search the docs: lower"]


def test_a_no_a_bookkeeping_step_and_your_stop_teach_no_times():
    made = Tables()
    no = {"type": "step", "tool": "shell", "subject": "rm -r build", "kind": "run"}
    made.add(no | {"duration_ms": 0, "asked": True, "answer": "no", "after": "start"})
    assert made.durations == {} and made.kinds == {}
    assert made.nexts["start"] == {("run", "rm -r build"): 1}
    assert made.asked[(("shell", "rm -r build"), "")] == {"asked": 1, "no": 1}
    plan = {"type": "step", "tool": "update_plan", "subject": "update_plan", "kind": "other"}
    made.add(plan | {"duration_ms": 0, "after": "edit"})
    made.add({"type": "end", "after": "run", "stop": "cancelled"})
    assert "edit" not in made.nexts and "run" not in made.nexts
    made.add({"type": "end", "after": "test_passed", "stop": "completed"})
    assert made.nexts["test_passed"] == {("end", ""): 1}


def test_after_a_yes_the_promise_counts_the_asked_step_running():
    # The yes at 0:38 starts pytest -q (6–9 s): the promise is made with it running,
    # so at 0:50 the next need is still ahead, not "later than usual".
    shot = moment(50)
    assert shot.you.words == "Needs you within about 10s"
    assert moment(45).you.words != "Needs you any moment, later than usual"


def test_the_line_marks_where_you_are_needed_first():
    # Line.future keeps a "you" for every step that would ask; next_need is the first.
    for seconds in (2, 13, 25, 43, 50, 70, 80, 95):
        line = moment(seconds).line
        first = next((cell for cell, kind in enumerate(line.future) if kind == "you"), None)
        assert line.next_need == first, seconds
    assert moment(50).line.next_need == 1
    assert moment(43).line.next_need is None  # only the end ahead: it keeps its ◇
    assert Line().next_need is None
