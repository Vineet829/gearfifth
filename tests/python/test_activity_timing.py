"""Elapsed time attribution uses completed journal intervals, including after reopening."""

import pytest
from activity_fixtures import Recorder, at

from gearfifth.activity import ActivityModel, TimeSplit
from gearfifth.terminal_panel import draw


def render(events):
    model = ActivityModel()
    for event in events:
        model.feed(event)
    return model.snapshot_for_terminal(at(100))


def receipt(start, end):
    return {"number": 1, "requested_ms": at(start), "ended_ms": at(end), "state": "received"}


def test_completion_counts_overlapping_receipts_once_and_preserves_the_gap():
    record = Recorder()
    record.ask(0, "Measure this task")
    record.started(2, "parent", "task", "task")
    record.question(4, "q", {"id": "c", "name": "read"}, "Read file", "fp")
    record.answer(6, "q", "fp")
    record.add(
        7,
        {
            "type": "helper_tool_finished",
            "parent_call_id": "parent",
            "call": {"id": "child", "name": "read"},
            "result": {"call_id": "child", "status": "success", "output": ""},
            "activity": {"queued_ms": at(2), "started_ms": at(3), "ended_ms": at(7)},
        },
    )
    record.finished(8, "parent")
    record.add(9, {"type": "assistant_message", "content": [], "activity": receipt(1.5, 9)})
    record.ended(10)
    activity = render(record.events)
    assert activity.time_split == TimeSplit(1500, 4000, 2000, 2500)
    output = "\n".join(
        "".join(text for _, text in row) for row in draw(activity, 28, 32, at(10)).rows
    )
    for part in ("model 1.5s", "steps 4s", "you 2s", "unassigned 2.5s"):
        assert part in output


@pytest.mark.parametrize("start,end", [(6, 4), (-1, 5), (1, 12)])
def test_out_of_window_or_reversed_model_and_unfinished_tool_leave_time_unassigned(start, end):
    record = Recorder()
    record.ask(0, "Measure the wait")
    record.started(1, "open", "read", "Read file")
    record.add(7, {"type": "assistant_message", "content": [], "activity": receipt(start, end)})
    record.ended(10, stop="cancelled")
    assert render(record.events).time_split == TimeSplit(0, 0, 0, 10_000)


def test_partial_live_notice_never_supplies_a_missing_recorded_boundary():
    record = Recorder()
    record.ask(0, "Measure an older response")
    record.model(6, text="Older response")
    record.ended(8)
    live = {
        "ts_ms": at(1),
        "kind": {"type": "model_request_started", "number": 1, "requested_ms": at(1)},
    }
    expected = TimeSplit(0, 0, 0, 8000)
    assert render([record.events[0], live, *record.events[1:]]).time_split == expected
    assert render(record.events).time_split == expected


def test_an_unclocked_boundary_is_not_replaced_by_the_last_seen_time():
    record = Recorder()
    record.ask(0, "Inspect a partial clock")
    record.started(1, "r", "read", "Read file")
    record.model(3, text="Already recorded")
    record.finished(4, "r")
    record.events[-1].pop("ts_ms")
    record.ended(6)
    assert render(record.events).time_split == TimeSplit(0, 0, 0, 6000)
    record.events[-1].pop("ts_ms")
    activity = render(record.events)
    assert activity.time_split is None
    assert activity.now.headline == "Done"
    rows = ["".join(text for _, text in row).strip() for row in draw(activity, 42, 32, at(10)).rows]
    assert "Timing unavailable" in rows
    assert ":" not in next(line for line in rows if line.startswith("Activity"))
