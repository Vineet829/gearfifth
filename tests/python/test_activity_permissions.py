"""The permission the panel shows and judges by, and the Reach row: empty for an ordinary
task under Ask, Auto and Sandbox, shown only for a real exception. Recorded events in."""

from activity_fixtures import Recorder, example_events, moment, snapshots

from gearfifth.activity import ActivityModel

HOST, BOX = {"kind": "host"}, {"kind": "os", "fs": "workspace_write"}


def switch(record: Recorder, at_s: float, approval: str, enforcement: dict) -> None:
    record.add(
        at_s,
        {
            "type": "policy_changed",
            "revision": 1,
            "by": "user",
            "summary": "Switched",
            "approval": approval,
            "enforcement": enforcement,
            "previous": {},
        },
    )


def started(approval: str, enforcement: dict) -> Recorder:
    record = Recorder()
    record.add(
        -5,
        {
            "type": "session_started",
            "workspace": "/work/project",
            "model": {"provider": "openai-compatible", "model": "coder"},
            "mode": "build",
            "approval": approval,
            "enforcement": enforcement,
            "strict": False,
        },
    )
    return record


def shown(record: Recorder) -> tuple[str, str]:
    model = ActivityModel()
    for event in record.events:
        model.feed(event)
    return model.snapshot(record.events[-1]["ts_ms"]).footer.permissions, model.permission


def test_every_switch_of_permissions_is_shown_as_the_status_line_says_it():
    # /ask records the raw approval ("always", "remember"), Sandbox an OS enforcement.
    record = started("always", HOST)
    assert shown(record) == ("Ask", "ask")
    for at_s, approval, enforcement, expected in (
        (1, "auto", HOST, ("Auto", "auto")),
        (2, "always", HOST, ("Ask", "ask")),
        (3, "always", BOX, ("Sandbox", "sandbox")),
        (4, "remember", HOST, ("Ask", "ask")),
        (5, "auto", BOX, ("Sandbox", "sandbox")),
        (6, "auto", HOST, ("Auto", "auto")),
    ):
        switch(record, at_s, approval, enforcement)
        assert shown(record) == expected, (approval, enforcement)
    assert shown(started("auto", BOX)) == ("Sandbox", "sandbox")
    assert shown(started("remember", HOST)) == ("Ask", "ask")
    # A switch of strict checks says nothing about the permission.
    record.add(7, {"type": "policy_changed", "revision": 2, "by": "user", "strict": True})
    assert shown(record) == ("Auto", "auto")


def plain_task(record: Recorder, ask: bool) -> list[dict]:
    """Read, edit and run the tests; under Ask the edit and the run are asked first."""
    record.ask(0, "Fix the names")
    record.model(1, [("r1", "read", {"path": "src/parser/names.py"})])
    record.read(1, 2, "r1", "src/parser/names.py")
    edit = {"id": "e1", "name": "edit", "arguments": {"path": "src/parser/names.py"}}
    record.model(3, [("e1", "edit", edit["arguments"])])
    if ask:
        record.question(3, "q1", edit, "Edit src/parser/names.py", "fp-e1", effects=("write",))
        record.answer(4, "q1", "fp-e1")
    record.edit(4, 5, "e1", "src/parser/names.py", "")
    run = {"id": "s1", "name": "shell", "arguments": {"command": "pytest -q"}}
    record.model(6, [("s1", "shell", run["arguments"])])
    if ask:
        record.question(6, "q2", run, "Run: pytest -q", "fp-pytest")
        record.answer(7, "q2", "fp-pytest")
    record.run(7, 9, "s1", "pytest -q")
    record.model(10, text="Done.")
    record.ended(10)
    return record.events


def test_an_ordinary_task_has_no_reach_row_under_ask_auto_or_sandbox():
    for approval, enforcement, ask in (
        ("always", HOST, True),
        ("auto", HOST, False),
        ("auto", BOX, False),
    ):
        events = plain_task(started(approval, enforcement), ask)
        reach = moment(11, events).reach
        assert (reach.furthest, reach.past_fence, reach.cannot_undo) == ("project", 0, 0), approval


def test_the_example_task_is_asked_as_ask_asks_and_shows_no_reach_row():
    for name, shot in snapshots().items():
        assert (shot.reach.past_fence, shot.reach.cannot_undo) == (0, 0), name
    # Under Ask every edit and command was asked and answered (the reads were not).
    asked = [
        event["kind"]["request"]["action"]["call"]["id"]
        for event in example_events()
        if event["kind"]["type"] == "approval_requested"
    ]
    assert asked == ["e1", "w1", "s1", "e2", "s2"]


def test_a_yes_for_the_session_covers_the_later_runs_even_in_a_later_task():
    record = started("remember", HOST)
    plain_task(record, ask=True)
    # Asked once more, with "yes for this session"; the later runs are not asked again.
    record.events = [event for event in record.events if event["kind"]["type"] != "turn_ended"]
    run = {"id": "s0", "name": "shell", "arguments": {"command": "pytest -q"}}
    record.question(11, "q0", run, "Run: pytest -q", "fp-pytest")
    record.answer(12, "q0", "fp-pytest", scope="session")
    record.run(12, 14, "s0", "pytest -q")
    record.ended(15)
    record.ask(20, "Run them once more")
    record.model(21, [("s9", "shell", {"command": "pytest -q"})])
    record.run(21, 23, "s9", "pytest -q")
    record.ended(24)
    first = moment(16, record.events).reach
    assert first.rungs[2] == ("project", 2, "◉◉") and first.past_fence == 0
    later = moment(25, record.events).reach
    assert later.rungs[2] == ("project", 1, "◎") and later.past_fence == 0
    # A switch of permissions drops the session's answers, as the policy does.
    switch(record, 30, "remember", HOST)
    record.ask(31, "And again")
    record.model(32, [("s8", "shell", {"command": "pytest -q"})])
    record.run(32, 34, "s8", "pytest -q")
    assert moment(35, record.events).reach.past_fence == 1


def test_a_real_exception_still_shows():
    record = started("auto", HOST)
    record.ask(0, "Get the page")
    call = {"id": "n1", "name": "shell", "arguments": {"command": "curl https://example.com"}}
    record.model(1, [("n1", "shell", call["arguments"])])
    record.started(
        1, "n1", "shell", "Run: curl https://example.com", effects=("execute", "network")
    )
    record.finished(2, "n1", exit_code=0)
    reach = moment(3, record.events).reach
    assert reach.furthest == "network" and reach.past_fence == 1
