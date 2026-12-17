"""Watches (SPEC-2, section 4): the model judges each one against the events it receives,
never holds, and tells once in a quiet line for 10 s. Recorded events in, words out."""

from activity_fixtures import (
    EXAMPLE_KEYS,
    HISTORY,
    WINDOW,
    Recorder,
    at,
    example_events,
    helper_events,
)

from gearfifth.activity import ActivityModel, Rule

PASSES = {"kind": "watch", "subject": "pytest -q", "action": "tell", "value": "passes"}


def watched(events, seconds, watches=(), *, after=0.0, keys=EXAMPLE_KEYS, history=True):
    """A model fed ``events`` up to ``seconds``; the watches are set at ``after``."""
    model = ActivityModel(context_window=WINDOW)
    if history:
        model.history(HISTORY)
    pending = list(watches)
    for event in events:
        if event["ts_ms"] > at(seconds):
            break
        if pending and event["ts_ms"] > at(after):
            for rule in pending:
                model.watch(rule)
            pending = []
        for key in keys:
            if at(key) <= event["ts_ms"] and (model.last_key or 0) < at(key):
                model.key_pressed(at(key))
        model.feed(event)
    for rule in pending:
        model.watch(rule)
    model.tick(at(seconds))
    return model


def test_a_watch_gets_an_id_and_shows_with_the_rules():
    model = ActivityModel()
    assert model.watch(dict(PASSES)) == "w1"
    assert model.watch({"subject": "docs/parser.md"}) == "w2"  # a file read or changed
    assert model.watch(dict(PASSES, id="mine", value="ends")) == "mine"
    assert model.watch(dict(PASSES, id="mine")) == ""  # the id is taken
    assert model.watch({"kind": "next_command"}) == ""  # a stop point is the runtime's
    assert model.watch(dict(PASSES, value="sometimes")) == ""
    assert model.watch("pytest -q") == ""
    assert [rule.words for rule in model.snapshot(at(1)).rules] == [
        "when pytest -q passes",
        "when parser.md is read or changed",
        "when pytest -q ends",
    ]
    assert model.snapshot(at(1)).rules[0] == Rule(
        "w1", "watch", "pytest -q", "tell", None, "when pytest -q passes", True, None
    )
    assert model.unwatch("w2") and not model.unwatch("w2")
    assert [rule.id for rule in model.snapshot(at(1)).rules] == ["w1", "mine"]


def test_duplicate_watches_do_not_fire_twice():
    model = ActivityModel()
    assert model.watch(PASSES)
    assert not model.watch(dict(PASSES, subject=" pytest -q "))
    assert model.watch(dict(PASSES, value="fails"))
    assert len(model.snapshot(at(1)).rules) == 2


def test_background_notifications_use_job_result_even_if_first_poll_is_after_exit():
    for exit_code, result in ((0, "passed"), (1, "failed")):
        log = Recorder()
        log.ask(0, "Start a job")
        log.model(1, [("c", "background", {"command": "make"})])
        log.started(2, "c", "background", "Run: make", effects=("execute", "background"))
        log.finished(3, "c", output='{"id":"job-0123456789ab","state":"starting"}')
        model = ActivityModel()
        for event in ("ends", "passes", "fails"):
            assert model.watch({"subject": "make", "value": event})
        for entry in log.events:
            model.feed(entry)
        assert not model.fires
        job = dict(command="make", created_ms=at(2), id="job-0123456789ab", call_id="c")
        if exit_code:
            model.jobs([dict(job, state="running")])
        assert not model.fires
        final = dict(job, state="exited", exit_code=exit_code, ended_ms=at(5))
        model.jobs([final])
        model.jobs([final])
        assert list(model.fires) == [(at(5), "make ended"), (at(5), "make " + result)]
        assert not model.snapshot(at(6)).rules[0].on


def test_old_removal_cannot_end_a_new_watch():
    model = ActivityModel()
    first = model.watch(dict(PASSES))
    assert model.unwatch(first)
    second = model.watch({"subject": "notes.txt"})
    assert second != first and not model.unwatch(first)
    assert model.unwatch(second)


def test_a_command_watch_tells_when_it_passes_for_ten_seconds():
    model = watched(example_events(), 85, [PASSES])  # pytest -q fails at 0:46, passes at 1:24
    shot = model.snapshot(at(85))
    assert shot.rules[0].fired_ms == at(84)
    assert shot.told == "pytest -q passed"
    plain = watched(example_events(), 85).snapshot(at(85))
    assert shot.unseen == plain.unseen + 1  # the last key was at 0:40
    assert model.snapshot(at(93)).told == "pytest -q passed"
    assert model.snapshot(at(95)).told == ""
    assert model.snapshot(at(95)).rules[0].fired_ms == at(84)


def test_fails_and_ends_and_a_watch_fires_again_for_a_later_run():
    fails = dict(PASSES, value="fails")
    model = watched(example_events(), 50, [fails])
    assert (model.snapshot(at(50)).told, model.snapshot(at(50)).rules[0].fired_ms) == (
        "pytest -q failed",
        at(46),
    )
    ends = watched(example_events(), 85, [dict(PASSES, value="ends")])
    assert ends.snapshot(at(50)).rules[0].fired_ms == at(84)  # it fired at 0:46, then 1:24
    assert ends.snapshot(at(85)).told == "pytest -q ended"
    # Set after the first run, it tells only of the second.
    late = watched(example_events(), 85, [dict(PASSES, value="ends")], after=50)
    assert late.snapshot(at(85)).rules[0].fired_ms == at(84)
    early = watched(example_events(), 50, [dict(PASSES, value="ends")], after=50)
    assert early.snapshot(at(50)).rules[0].fired_ms is None


def test_a_file_watch_tells_when_the_file_is_read_or_changed():
    path = "src/parser/names.py"
    any_use = watched(example_events(), 6, [{"subject": path}])
    assert any_use.snapshot(at(6)).told == "names.py was read"  # read 0:04–0:05
    changed = watched(example_events(), 30, [{"subject": path, "value": "changed"}])
    shot = changed.snapshot(at(30))
    assert (shot.told, shot.rules[0].fired_ms) == ("names.py changed", at(23))
    assert shot.rules[0].words == "when names.py changes"


def test_a_step_past_its_usual_tells_at_the_keep_an_eye_bound():
    events = [event for event in example_events() if event["ts_ms"] < at(38.5)]
    record = Recorder()
    record.seq, record.events = len(events), events
    record.started(38, "s1", "shell", "Run: pytest -q", effects=("execute",))
    rule = {"subject": "pytest -q", "value": "past_usual"}
    model = watched(record.events, 39, [rule])
    # Earlier runs took 6–9 s: past max(18 s, 39 s), at 1:17.
    assert model.snapshot(at(76)).rules[0].fired_ms is None
    shot = model.snapshot(at(78))
    assert (shot.rules[0].fired_ms, shot.told) == (at(77), "pytest -q runs longer than usual")
    assert shot.rules[0].words == "when pytest -q runs past its usual"


def test_a_helper_or_a_background_command_ending_tells_once():
    helper = watched(helper_events(), 40, [{"subject": "check the docs", "value": "ends"}])
    shot = helper.snapshot(at(40))
    assert (shot.rules[0].fired_ms, shot.told) == (at(35), "check the docs finished")
    model = ActivityModel()
    model.watch({"subject": "npm run dev", "value": "ends"})
    job = {"command": "npm run dev", "state": "running", "created_ms": at(1)}
    model.tick(at(10))
    model.jobs([job])
    assert model.snapshot(at(10)).rules[0].fired_ms is None
    model.tick(at(20))
    model.jobs([dict(job, state="exited", exit_code=0)])
    shot = model.snapshot(at(21))
    assert (shot.rules[0].fired_ms, shot.told) == (at(20), "npm run dev ended")
    # One time: a later npm run dev ending tells nothing more.
    model.tick(at(40))
    model.jobs([dict(job, created_ms=at(30))])
    model.tick(at(50))
    model.jobs([dict(job, created_ms=at(30), state="exited", exit_code=0)])
    assert model.snapshot(at(50)).rules[0].fired_ms == at(20)


def test_watches_last_for_the_session():
    record = Recorder()
    events = example_events()
    record.seq, record.events = len(events), events
    record.ask(100, "Run the tests again")
    call = {"id": "s3", "name": "shell", "arguments": {"command": "pytest -q"}}
    record.model(101, [("s3", "shell", {"command": "pytest -q"})])
    record.question(101, "approval-3", call, "Run: pytest -q", "fp-pytest")
    record.answer(102, "approval-3", "fp-pytest")
    record.run(102, 110, "s3", "pytest -q", exit_code=0, save=3)
    model = watched(record.events, 111, [PASSES])
    shot = model.snapshot(at(111))
    assert (shot.rules[0].fired_ms, shot.told) == (at(110), "pytest -q passed")
