"""Holds, rules and budgets as the Activity model learns them from the runtime's events
(task_held, task_resumed, hold_rules_changed; core/holds.py)."""

from activity_fixtures import RULE, Recorder, at, held_events, moment

from gearfifth.activity import Budget, Hold, Now, Rule, You


def going_on(how: str, at_s: float = 60) -> list[dict]:
    record = Recorder()
    events = held_events()
    record.seq, record.events = len(events), events
    record.add(at_s, {"type": "task_resumed", "how": how})
    return record.events


def test_a_stop_point_that_holds_is_learned_from_its_events():
    shot = moment(58, held_events())
    rule = Rule(
        "r1", "change_file", "src/parser/names.py", "hold", None,
        "before any change to names.py", True, at(54),
    )  # fmt: skip
    assert shot.rules == (rule,)
    assert shot.hold == Hold("held", "rule", "r1", "Edit src/parser/names.py", at(54))
    assert shot.now == Now(
        "held",
        "Held by your rule",
        ("Waits: Edit src/parser/names.py", "Rule: before any change to names.py"),
        at(54),
    )
    # A hold is not a question: the tab and the bell say "held"; the You row says look.
    assert not shot.needs_you and shot.you.state == "look_now"
    assert (shot.you.words, shot.you.since_ms) == ("Held by your rule", at(54))
    assert shot.line.forecast == () and set(shot.line.future) == {""}


def test_go_on_ends_the_hold_and_one_step_is_stepping():
    assert moment(61, going_on("go_on")).hold is None
    stepping = moment(61, going_on("one_step"))
    assert stepping.hold == Hold("stepping", "rule", "r1", "Edit src/parser/names.py", at(60))
    # The rules stay for the session; the hold ends with its task.
    record = Recorder()
    events = going_on("one_step")
    record.seq, record.events = len(events), events
    record.ended(70)
    done = moment(71, record.events)
    assert done.hold is None and [rule.id for rule in done.rules] == ["r1"]


def test_a_hold_by_you_is_quiet_and_no_need():
    record = Recorder()
    events = [event for event in held_events() if event["kind"]["type"] != "task_held"]
    record.seq, record.events = len(events), events
    record.add(56, {"type": "task_held", "point": "turn", "by": "you", "rule": "", "next": ""})
    shot = moment(58, record.events)
    assert shot.hold == Hold("held", "you", "", "", at(56))
    assert shot.you == You("held", "Held by you", None, None, at(56), 2, 3)
    assert shot.now == Now("held", "Held by you", ("Held after: Ran pytest -q",), at(56))
    assert not shot.needs_you
    # A rule's hold is a need: the promise made at the answer (0:38) is checked there.
    assert moment(58, held_events()).scores.you_checked == 4


def test_budgets_count_the_task_against_their_limits():
    record = Recorder()
    events = held_events()
    record.seq, record.events = len(events), events
    rules = [
        RULE,
        {"id": "b1", "kind": "budget_steps", "subject": "", "action": "hold", "value": 20, "on": True},
        {"id": "b2", "kind": "budget_time", "subject": "", "action": "tell", "value": 600_000, "on": True},
        {"id": "b3", "kind": "budget_calls", "subject": "", "action": "hold", "value": 30, "on": False},
        {"id": "b4", "kind": "untested", "subject": "", "action": "hold", "value": 3, "on": True},
    ]  # fmt: skip
    record.add(56, {"type": "hold_rules_changed", "rules": rules, "revision": 2})
    shot = moment(58, record.events)
    # 8 calls ran (3 reads, a search, 2 edits, the plan, pytest -q); agent time is 58 s
    # less 6 s waiting for your answers and 4 s held; names.py is changed and untested.
    assert shot.budgets == (
        Budget("steps", 8, 20, "hold"),
        Budget("time", 48_000, 600_000, "tell"),
        Budget("untested", 1, 3, "hold"),
    )
    assert [rule.words for rule in shot.rules] == [
        "before any change to names.py",
        "20 steps",
        "agent time 10:00",
        "30 model calls",
        "untested: 3 files",
    ]
