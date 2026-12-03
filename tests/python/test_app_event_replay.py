"""Journal identities on the desktop transport, including a history-based restart."""

from types import SimpleNamespace

from app_replay import recording
from test_app_controller import App

from gearfifth.app.controller import MAX_EVENT_RANGES
from gearfifth.server import visible_history


def deliver(app, seq, kind, *, session=None):
    app.client.receive(
        {"event": {"session": session or app.controller.session_id, "seq": seq, "kind": kind}}
    )
    app.loop.run()


def test_a_replayed_read_start_keeps_the_one_completed_step():
    app = App("edit_approved")
    app.start()
    app.type("Change value.txt to new")
    step = next(
        p for p in recording("edit_approved")[3]["packets"] if p.get("event", {}).get("seq") == 5
    )
    app.client.receive(step)
    app.loop.run()
    assert [(row.call_id, row.state) for row in app.items("tool")] == [("call_0", "done")]
    assert len(app.client.sent("send")) == 1 and not app.client.sent("approve")


def test_reordered_first_deliveries_are_distinct_and_transient_deltas_can_repeat():
    app = App("edit_approved")
    app.start()
    warning = {"type": "warning", "message": "Same words"}
    for seq in [103, 101, 102, 103, 101, 102]:
        deliver(app, seq, warning)
    deliver(app, 104, warning, session="another-session")
    deliver(app, 104, {})
    deliver(app, 104, warning)
    assert [item.text for item in app.items("notice")] == ["Same words"] * 4
    for _ in range(2):
        app.client.receive({"event": {"type": "assistant_delta", "text": "ha"}})
    app.loop.run()
    assert app.items("assistant")[0].text == "haha"


def test_reopening_history_rejects_late_packets_including_the_hidden_tail():
    replay = recording("resume")
    history = replay[1]["packets"][0]["result"]
    history["through_seq"] = 19
    app = App(replay)
    app.start("existing-session")
    prior = [(row.call_id, row.state) for row in app.items("tool")]
    assert len(prior) == 2
    old_start = {"type": "tool_started", "tool": "read", "call_id": prior[0][0], "summary": "read"}
    deliver(app, 5, old_start)
    deliver(app, 19, {"type": "warning", "message": "Old hidden event"})
    deliver(app, 20, {"type": "warning", "message": "Current warning"})
    assert [(row.call_id, row.state) for row in app.items("tool")] == prior
    assert [n.text for n in app.items("notice")] == ["Current warning"]


def test_sparse_sequences_use_bounded_storage_and_accept_a_late_first_delivery():
    app = App("edit_approved")
    app.start()
    for seq in range(4, 4 * MAX_EVENT_RANGES + 8, 2):
        deliver(app, seq, {"type": "model_usage"})
    assert len(app.controller._event_ranges) <= MAX_EVENT_RANGES
    deliver(app, 5, {"type": "warning", "message": "First delivery"})
    assert [n.text for n in app.items("notice")] == ["First delivery"]


def test_the_history_boundary_covers_hidden_events_and_omitted_rows():
    events = [
        {"seq": 1, "kind": {"type": "user_message", "text": "One"}},
        {"seq": 2, "kind": {"type": "user_message", "text": "Two"}},
        {"seq": 3, "kind": {"type": "mode_changed", "to": "plan"}},
    ]
    runtime = SimpleNamespace(session=SimpleNamespace(events=events))
    result = visible_history(runtime, 1, 512)
    assert result == {
        "items": [{"seq": 2, "role": "user", "text": "Two"}],
        "truncated": True,
        "total_visible": 2,
        "through_seq": 3,
    }
    events.clear()
    assert visible_history(runtime, 1, 512)["through_seq"] == 0
