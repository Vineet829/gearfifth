"""Phase 0 of the second spec: its pieces exist with defaults, nothing fills them yet,
and every snapshot reads as before."""

import asyncio
import dataclasses

from activity_fixtures import at, moment, snapshots

from gearfifth import activity, signs
from gearfifth.activity import (
    Activity,
    ActivityModel,
    AxisMark,
    Board,
    Budget,
    Chapter,
    Forecast,
    Hold,
    Line,
    Reach,
    Rule,
    Scores,
    Sign,
    TaskRow,
    Usual,
    You,
)
from gearfifth.panel_controls import NOT_YET, PanelControls, Result

NEW = (
    Forecast,
    Usual,
    You,
    AxisMark,
    Line,
    Sign,
    Reach,
    Chapter,
    Board,
    Rule,
    Hold,
    Budget,
    Scores,
)
NEW_ACTIVITY = {
    "line": Line(),
    "you": You(),
    "usual": None,
    "sign": None,
    "reach": Reach(),
    "chapters": (),
    "still_open": (),
    "board": Board(),
    "rules": (),
    "hold": None,
    "budgets": (),
    "scores": Scores(),
    "then_ms": None,
    "then_now": (),
}


def test_every_new_piece_builds_with_its_defaults_and_is_frozen():
    for kind in NEW:
        piece = kind()
        assert dataclasses.is_dataclass(piece) and hash(piece) is not None, kind
    assert (Forecast().sure, You().state, Reach().furthest, Rule().action) == (
        "guess",
        "idle",
        "look",
        "hold",
    )
    assert (Line().future_cell_ms, Hold().since_ms, Budget().action) == (4000, None, "hold")
    row = TaskRow("Read the notes", 1_000, 0, 0, 0, "done", 1)
    assert (row.cells, row.tokens) == ((), 0)
    fields = {field.name for field in dataclasses.fields(Activity)}
    assert set(NEW_ACTIVITY) <= fields


def test_today_s_snapshots_carry_the_new_fields_at_their_defaults():
    # The model's own snapshots: phase 1 fills the line, the You row, the usual and the
    # scores (activity_ahead), the sign and the reach (signs), the chapters, the board
    # and "Still open" (activity_chapters); the rest waits for later phases.
    filled = {"line", "you", "usual", "scores", "sign", "reach", "chapters", "board", "still_open"}
    later = {key: value for key, value in NEW_ACTIVITY.items() if key not in filled}
    for seconds in (0, 43, 70, 95):
        shot = moment(seconds)
        assert {key: getattr(shot, key) for key in later} == later, seconds
        assert all((row.cells, row.tokens) == ((), 0) for row in shot.earlier), seconds
    assert {"held", "slipping", "no_history"} <= set(snapshots())


def test_the_test_runners_live_in_signs_and_activity_re_exports_them():
    assert activity.TEST_RUNNERS is signs.TEST_RUNNERS
    assert activity.is_test_run is signs.is_test_run
    assert signs.is_test_run("pytest -q") and not signs.is_test_run("ls")
    # The real rules (signs.py) answer for an empty task.
    assert signs.sign_of(()) is None and signs.repeats(()) == []
    assert signs.reach_of({"call": {"name": "read"}, "effects": ["read"]}) == "look"


def test_the_model_s_new_calls_keep_to_their_contracts():
    model = ActivityModel()
    assert model.at(at(5)) == model.snapshot(at(5))
    model.history([{"title": "earlier"}])
    assert model.history_rows == ({"title": "earlier"},)
    # Watches live in the model (test_activity_watch.py); stop points are the runtime's.
    assert (
        model.watch({"id": "w1", "kind": "watch", "subject": "pytest -q", "value": "ends"}) == "w1"
    )
    assert model.watch({"id": "s1", "kind": "next_command", "action": "tell"}) == ""
    assert model.unwatch("w1") and not model.unwatch("w1")
    assert model.snapshot(at(5)) == ActivityModel().snapshot(at(5))


def test_the_panel_s_controls_never_raise_and_say_what_is_not_there_yet():
    # A runtime without the routes: each call answers quietly in words, never raises.
    controls = PanelControls(runtime=object(), commands=object())
    quiet = Result(False, NOT_YET, None)
    for result in (
        controls.hold(),
        controls.resume(),
        controls.step(),
        controls.set_rules([]),
        controls.note("s1", "use the old names"),
        controls.export_task(1),
        controls.agent_facts(),
    ):
        assert isinstance(result, Result) and not result.ok and result.words

    async def calls():
        return [
            await controls.compare(3),
            await controls.show_compare(3, "a.py"),
            await controls.restore_plan(3),
            await controls.restore_to(3),
        ]

    assert asyncio.run(calls()) == [quiet] * 4
