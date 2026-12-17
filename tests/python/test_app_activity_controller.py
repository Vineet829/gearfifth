"""The Activity tab's requests, packets and controls at the controller, without a window."""

import json

import pytest
from test_app_controller import App

from gearfifth.app.activity import OLD_RUNTIME
from gearfifth.app.settings import AppSettings, load, save
from gearfifth.app.view_model import ViewModel
from gearfifth.app.webstate import parse_intent

JOB = "job-abcdefghijkl"


def active(view="activity", recordings=1):
    app = App(*["edit_approved"] * recordings)
    app.told = []
    app.view.listen(lambda name, item: app.told.append(item) if name == "activity" else None)
    app.start()
    app.client.silent = True
    if view:
        app.controller.open_work(view)
    app.told.clear()
    return app


def asked(app):
    return [params for _, method, params in app.client.requests if method == "activity"]


def last(app, method):
    return next(n for n, name, _ in reversed(app.client.requests) if name == method)


def receive(app, item):
    app.client.receive(item)
    app.loop.run()


def first(app, view=2, **fields):
    session = app.controller.session_id
    result = {"session": session, "view": view, "task": None, "count": 0, "rows": [], **fields}
    receive(app, {"id": last(app, "activity"), "result": result})
    return result


def push(app, view=2, session=None, **fields):
    packet = {"session": session or app.controller.session_id, "view": view, **fields}
    receive(app, {"activity": packet})
    return packet


def intent(action, **fields):
    return parse_intent(
        json.dumps({"type": "activity", "action": action, "session": "s", **fields})
    )


@pytest.mark.parametrize(
    ("action", "fields"),
    [
        ("hold", {"task_seq": 2}),
        ("step", {"task_seq": 2, "hold_seq": 9}),
        ("resume", {"task_seq": 2}),
        ("resume", {"task_seq": 2, "hold_seq": 9}),
        ("note", {"task_seq": 2, "about": "0:22, Edited a.py +1", "text": "Keep the name"}),
        ("note", {"task_seq": 2, "about": "a", "text": "b", "note_id": 1}),
        ("stop_job", {"job": JOB, "call": "call-1"}),
        ("output", {"result": 4}),
        ("output", {"result": 4, "next": True}),
    ],
)
def test_the_page_may_ask_for_exactly_these_actions(action, fields):
    taken = intent(action, **fields)
    assert taken and taken.fields == {"action": action, "session": "s", **fields}


@pytest.mark.parametrize(
    ("action", "fields"),
    [
        ("stop_task", {"task_seq": 2}),
        ("hold", {}),
        ("hold", {"task_seq": True}),
        ("hold", {"task_seq": 2, "by": "rule"}),
        ("step", {"task_seq": 2, "hold_seq": 0}),
        ("note", {"task_seq": 2, "about": "a", "text": "  \n"}),
        ("note", {"task_seq": 2, "about": "a" * 401, "text": "b"}),
        ("note", {"task_seq": 2, "about": "a", "text": "b" * 4001}),
        ("note", {"task_seq": 2, "about": "a", "text": "b", "note_id": True}),
        ("note", {"task_seq": 2, "about": "a", "text": "b", "note_id": 0}),
        ("stop_job", {"job": "job-1", "call": "call-1"}),
        ("stop_job", {"job": JOB, "call": ""}),
        ("output", {"result": 2**53}),
        ("output", {"result": 4, "next": 1}),
        ("output", {"result": 4, "session": ""}),
    ],
)
def test_anything_else_from_the_page_is_refused(action, fields):
    assert intent(action, **fields) is None


def test_new_installations_open_on_activity_and_a_saved_view_stays(tmp_path):
    path = tmp_path / "app.json"
    assert AppSettings().work_view == load(path).work_view == ViewModel().work.view == "activity"
    assert save(path, AppSettings(work_view="changes"))
    assert load(path).work_view == "changes"
    assert parse_intent('{"type": "work", "view": "activity"}')


def test_the_record_begins_with_the_session_and_is_followed_only_while_its_tab_is_shown():
    app = App("edit_approved")
    app.start()
    app.client.silent = True
    # Right after the session opens, with the panel closed: the record begins, unfollowed.
    assert asked(app) == [{"open": False}]
    app.controller.open_work()
    assert app.view.work.view == "activity" and asked(app)[1:] == [{"open": True}]
    app.controller.open_work("activity")
    app.controller.show_work("plan")
    app.controller.open_work("jobs")
    assert asked(app)[2:] == [{"open": False}]
    app.controller.open_work("activity")
    app.controller.close_work()
    app.controller.open_work("plan")
    assert asked(app)[3:] == [{"open": True}, {"open": False}]


def test_a_session_opened_again_is_asked_for_its_record_while_the_tab_stays_open():
    app = App("edit_approved", "edit_approved")
    app.start()
    app.controller.open_work("activity")
    app.controller.new()
    app.loop.run()
    # A new runtime starts with the panel closed, as before.
    assert not app.view.work.open and asked(app) == [{"open": False}]


def test_packets_of_another_session_or_an_earlier_request_are_dropped():
    app = active()
    push(app, view=1, count=1)
    assert app.told == []  # nothing before the reply
    reply = first(app, view=2)
    good = push(app, view=2, count=3)
    push(app, view=1, count=4)
    push(app, view=2, session="another", count=5)
    receive(app, {"activity": "words"})
    receive(app, {"activity": None})
    assert app.told == [{"packet": reply, "first": True}, {"packet": good}]
    app.controller.show_work("plan")
    push(app, view=2, count=6)
    # Back on the tab: the earlier request's packets stay dropped until the new reply.
    app.controller.show_work("activity")
    push(app, view=2, count=7)
    assert len(app.told) == 2
    again = first(app, view=3)
    assert app.told[-1] == {"packet": again, "first": True}


def test_a_reply_that_arrives_after_the_tab_closed_is_not_shown():
    app = active()
    waiting = last(app, "activity")
    app.controller.close_work()
    receive(
        app,
        {"id": waiting, "result": {"session": app.controller.session_id, "view": 2, "rows": []}},
    )
    assert app.told == []
    push(app, view=2, count=1)
    assert app.told == []


def test_packets_leave_the_rest_of_the_window_alone():
    app = active()
    first(app)
    names = []
    app.view.listen(lambda name, item: names.append(name))
    push(app, count=1)
    assert names == ["activity"]


def test_controls_go_out_for_this_session_and_their_words_come_back():
    app = active()
    first(app)
    session = app.controller.session_id
    submit = app.controller.activity.submit
    assert submit({"action": "hold", "session": session, "task_seq": 2})
    assert app.client.sent("control") == [{"action": "hold", "session": session, "task_seq": 2}]
    receive(app, {"id": last(app, "control"), "result": {"ok": False, "words": "Nothing\nhere"}})
    assert app.told[-1] == {"said": {"ok": False, "words": "Nothing\\nhere", "action": "hold"}}
    # The terminal holds a task; the app pauses it. Other words come as they are.
    for words, shown in (
        ("A hold is already active or requested", "The task is already paused or pausing"),
        ("That hold has already ended", "The task already went on"),
        ("The task is not waiting at a hold", "The task is not paused"),
        ("Nothing is held", "The task is not paused"),
        ("Holds once the running step ends.", "Pauses once the running step ends."),
        ("This hold was cut in two", "This hold was cut in two"),
    ):
        assert submit({"action": "hold", "session": session, "task_seq": 2})
        receive(app, {"id": last(app, "control"), "result": {"ok": False, "words": words}})
        assert app.told[-1]["said"]["words"] == shown
    # A protocol error is said in place too, and adds nothing to the conversation.
    items = list(app.view.items)
    assert submit({"action": "resume", "session": session, "task_seq": 2})
    receive(app, {"id": last(app, "control"), "error": {"code": "busy", "message": "Not now"}})
    assert app.told[-1] == {"said": {"ok": False, "words": "Not now", "action": "resume"}}
    assert app.view.items == items
    # Another session's control, a wrong one and one with the tab closed never go out.
    count = len(app.client.sent("control"))
    assert not submit({"action": "hold", "session": "another", "task_seq": 2})
    assert not submit({"action": "hold", "session": session, "task_seq": 0})
    app.controller.close_work()
    assert not submit({"action": "hold", "session": session, "task_seq": 2})
    assert len(app.client.sent("control")) == count


@pytest.mark.parametrize("code", ["method_not_found", "session_closed"])
def test_a_record_that_cannot_be_read_says_so_and_read_again_asks_again(code):
    app = active()
    receive(app, {"id": last(app, "activity"), "error": {"code": code, "message": "No record"}})
    told = app.told[-1]
    assert told["failed"] == (
        OLD_RUNTIME if code == "method_not_found" else "Gear Fifth could not read the activity."
    )
    assert told["detail"] == ("" if code == "method_not_found" else "No record")
    count = len(asked(app))
    app.controller.refresh_work()
    assert asked(app)[count:] == [{"open": True}]
    first(app)
    app.controller.refresh_work()
    assert len(asked(app)) == count + 1  # it follows by itself


def test_a_record_that_stopped_is_passed_on_and_asked_for_again():
    app = active()
    first(app)
    stopped = push(app, failed=True)
    assert app.told[-1] == {"packet": stopped}
    count = len(asked(app))
    app.controller.refresh_work()
    assert asked(app)[count:] == [{"open": True}]


def test_a_saved_result_is_read_in_pages_after_the_inspection_that_runs():
    app = active()
    first(app)
    session = app.controller.session_id
    submit = app.controller.activity.submit
    app.controller._request("inspect", {"view": "plan"}, purpose="peek")
    running = last(app, "inspect")
    assert submit({"action": "output", "session": session, "result": 35})
    assert last(app, "inspect") == running  # the runtime runs one inspection at a time
    receive(app, {"id": running, "result": {"view": "plan", "data": {"steps": []}}})

    def details():
        return [p for p in app.client.sent("inspect") if p["view"] == "details"]

    assert details() == [{"view": "details", "event_seq": 35}]
    page = {"view": "details", "data": {"text": "one\x1b[31m\n", "next_offset": 9}}
    receive(app, {"id": last(app, "inspect"), "result": page})
    shown = app.told[-1]["output"]
    assert shown["result"] == 35 and shown["more"] and "\x1b" not in shown["text"]
    assert submit({"action": "output", "session": session, "result": 35, "next": True})
    assert details()[-1] == {"view": "details", "event_seq": 35, "offset": 9}
    receive(app, {"id": last(app, "inspect"), "error": {"code": "busy", "message": "Busy"}})
    assert app.told[-1]["output"] == {**shown, "note": "Busy"}
    assert submit({"action": "output", "session": session, "result": 35, "next": True})
    assert details()[-1] == {"view": "details", "event_seq": 35, "offset": 9}
    page = {"view": "details", "data": {"text": "two", "next_offset": None}}
    receive(app, {"id": last(app, "inspect"), "result": page})
    assert app.told[-1]["output"]["text"].endswith("two")
    assert not app.told[-1]["output"]["more"]
    # Another row's result was asked for meanwhile: the earlier one's reply is dropped.
    assert submit({"action": "output", "session": session, "result": 36})
    late = last(app, "inspect")
    assert submit({"action": "output", "session": session, "result": 37})
    told = len(app.told)
    receive(app, {"id": late, "result": page})
    assert len(app.told) == told and details()[-1]["event_seq"] == 37
    receive(app, {"id": last(app, "inspect"), "error": {"code": "busy", "message": "Busy"}})
    assert app.told[-1]["output"]["note"] == "Busy"


def test_a_runtime_that_stops_says_so_and_a_new_session_starts_from_nothing():
    app = active(recordings=2)
    first(app)
    app.client.receive({"transport_closed": True})
    app.loop.run()
    assert {"closed": True} in app.told and not app.controller.activity.following
    push(app, count=1)
    assert not any("packet" in told for told in app.told[1:])
    app.controller.restart()
    app.loop.run()
    assert {"reset": True} in app.told
    # The new runtime is asked for its record; the panel is closed again, as before.
    assert asked(app) == [{"open": False}] and not app.view.work.open


def test_a_branch_opened_while_the_tab_shows_is_followed_from_its_own_record():
    app = active()
    first(app, view=2)
    app.told.clear()
    status = {
        "protocol_version": 1,
        "session_id": "branch-b",
        "workspace": str(app.controller.workspace),
        "mode": "build",
    }
    app.controller._timeline_opened(status)
    app.loop.run()
    assert {"reset": True} in app.told
    push(app, view=2, session="branch-b", count=1)
    receive(app, {"id": last(app, "history"), "result": {"items": [], "through_seq": 0}})
    receive(app, {"id": last(app, "command"), "result": {"text": "/mode build"}})
    assert asked(app)[-1] == {"open": True}
    assert all("packet" not in told for told in app.told)
    reply = first(app, view=3)
    assert app.told[-1] == {"packet": reply, "first": True}


def test_every_start_that_fails_ends_the_tabs_loading(tmp_path):
    app = active()
    app.controller.start_client = lambda receive: (_ for _ in ()).throw(OSError("no file"))
    app.controller.restart()
    app.loop.run()
    assert app.told[-1] == {"closed": True}
    app.told.clear()
    app.controller.options.workspace = app.controller.session_id = None
    app.controller.workspace = app.controller.home = tmp_path
    app.controller.start()
    assert app.told == [{"closed": True}]


def test_an_output_that_cannot_be_asked_for_gets_a_reply():
    app = active()
    first(app)
    activity = app.controller.activity
    read = {"action": "output", "session": app.controller.session_id, "result": 12}
    unread = {"output": {"result": 12, "note": "The output could not be read."}}
    assert activity.submit(read) and last(app, "inspect")
    app.told.clear()
    receive(app, {"transport_closed": True})
    assert unread in app.told
    app.told.clear()
    assert not activity.submit(read)
    assert app.told == [unread]
    app.told.clear()
    assert not activity.submit({**read, "session": "other"})
    assert app.told == [unread]


@pytest.mark.parametrize(
    "response",
    [
        {"error": {"code": "busy", "message": "Old read failed"}},
        {"result": {"ok": False, "words": "Old read failed"}},
        {"result": {"ok": True, "page": "rules", "data": {"options": ["old"]}}},
    ],
)
def test_switching_activity_sections_ignores_a_late_read(response):
    app = active()
    first(app)
    fields = {"action": "section", "session": app.controller.session_id}
    assert app.controller.activity.submit({**fields, "page": "rules"})
    old = last(app, "control")
    for removed in ("agent", "session", "track"):
        assert not app.controller.activity.submit({**fields, "page": removed})
    assert app.controller.activity.submit({**fields, "page": "chapters"})
    current = last(app, "control")
    app.told.clear()
    result = {"ok": True, "page": "chapters", "data": {"chapters": []}}
    receive(app, {"id": current, "result": result})
    receive(app, {"id": old, **response})
    assert app.told == [{"section": result}]
