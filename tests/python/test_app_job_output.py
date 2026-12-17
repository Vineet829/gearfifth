"""The Jobs tab's readings: what is asked of the runtime, when, and what a reply changes."""

import json
import time

import pytest
from test_app_controller import App

from gearfifth.app import jobs as app_jobs
from gearfifth.app.webstate import parse_intent, work_data

A, B = "job-0123456789ab", "job-0123456789ac"
LOG = "cmd-0123456789ab"
NOW = 0  # the time at which each test starts


def record(identifier=A, state="running", **fields):
    running = state in {"starting", "running"}
    return {
        "id": identifier,
        "command": "check " + identifier,
        "state": state,
        "active": running,
        "log_id": LOG,
        "created_ms": NOW - 3000,
        "started_ms": NOW - 3000,
        "ended_ms": None if running else NOW - 1000,
        "exit_code": None if running else 0,
        **fields,
    }


class Jobs(App):
    """The app with a runtime that answers when the test says so."""

    def __init__(self):
        global NOW
        NOW = int(time.time() * 1000)
        super().__init__("edit_approved")
        self.start()
        self.client.silent = True
        # Readings wait for the test's reply instead of the replay's own.
        self.client._default = lambda *_: {"id": -1}
        self.view.set_draft("keep this draft")

    @property
    def jobs(self):
        return self.controller.jobs

    @property
    def work(self):
        return self.view.work

    def asked(self):
        """The jobs requests the runtime has not answered yet."""
        return [
            (number, params)
            for number, method, params in self.client.requests
            if method == "jobs" and number in self.controller.pending
        ]

    def sent(self):
        return self.client.sent("jobs")

    def answer(self, result=None, *, error=None, at=0):
        number, params = self.asked()[at]
        self.client.receive(
            {"id": number, "error": error} if error else {"id": number, "result": result}
        )
        self.loop.run()
        return params

    def list(self, *records, **fields):
        told = {"jobs": list(records), "truncated": False, "unreadable": 0, **fields}
        assert self.answer(told) == {"action": "list"}

    def open(self, *records):
        self.controller.open_work("jobs")
        self.list(*records)

    def page(self, text, following=None, job=None, **fields):
        stored = fields.pop("stored", 10_000)
        (number, params) = self.asked()[0]
        page = {
            "id": LOG,
            "stream": params["stream"],
            "offset": params["offset"],
            "text": text,
            "next_offset": following,
            "stored_bytes": stored,
            "observed_bytes": stored,
            "capture_complete": True,
            **fields,
        }
        self.answer({"job": job or record(params["id"], "exited"), "output": page})
        return params

    def shown(self):
        return work_data(self.view)["job_output"]


def test_the_output_follows_the_latest_selection_and_drops_late_replies():
    app = Jobs()
    app.open(record(A, "exited", exit_code=9), record(B, "exited"))
    app.jobs.open(A, "stderr")
    app.jobs.open(B, "stderr")
    app.jobs.open(B, "stdout")
    # One reading at a time: the next one is the latest selection.
    assert [params for _, params in app.asked()] == [
        {"action": "output", "id": A, "stream": "stderr", "offset": 0}
    ]
    app.page("wrong job")
    assert app.shown() == {
        "id": B,
        "stream": "stdout",
        "loading": True,
        "text": None,
        "more": False,
        "note": "",
    }
    app.page("one\x1b[31m red\x1b[0m\x07\n", 4)
    assert (app.shown()["text"], app.shown()["more"]) == ("one red\\x07\n", True)
    app.jobs.open(B, "stdout", more=True)
    app.jobs.open(B, "stdout", more=True)  # pressed twice: read once
    assert app.page("two\n", None, capture_complete=False)["offset"] == 4
    assert app.shown()["text"] == "one red\\x07\ntwo\n" and not app.shown()["more"]
    assert app.shown()["note"] == "The runtime captured only part of this stream."
    app.jobs.open(B, "stdout", more=True)  # there is no more
    assert not app.asked()
    # A reply for what was closed, for another stream or for another log shows nothing.
    app.jobs.open(A, "stderr")
    app.jobs.open(A, "")
    app.page("closed")
    assert app.work.job_output == {}
    app.jobs.open(A, "stderr")
    app.page("wrong stream", stream="stdout")
    assert app.shown()["note"] == "Recorded output is unavailable." and app.shown()["text"] is None
    app.jobs.open(B, "stdout")
    app.page("", id="cmd-000000000000")
    assert app.shown()["note"] == "Recorded output is unavailable."
    app.jobs.open(A, "stdout")
    app.controller.close_work()
    app.page("already left")
    assert app.work.job_output == {} and app.view.draft == "keep this draft"
    assert not app.client.sent("send") and len(app.client.sent("command")) == 1


def test_only_a_listed_command_s_streams_are_read_and_only_a_running_one_is_stopped():
    app = Jobs()
    app.open(record(A, "failed"), record(B, log_id=None))
    before = len(app.client.requests)
    for identifier, stream in [(A, "stop"), ("stop", "stderr"), ("job-987654321abc", "stderr")]:
        app.jobs.open(identifier, stream)
        for kind in ("job_output", "job_stop"):
            fields = {"type": kind, "id": identifier, "stream": stream}
            if kind == "job_stop":
                fields = {"type": kind, "id": identifier + "é"}
            elif identifier == "job-987654321abc":
                continue
            assert parse_intent(json.dumps(fields)) is None
    for identifier in (A, "job-987654321abc"):
        app.jobs.stop(identifier)
    app.jobs.open(B, "stdout")  # it has no log yet: the row opens, nothing is read
    assert len(app.client.requests) == before and app.shown()["id"] == B
    assert app.shown()["stream"] == ""
    app.loop.advance(app_jobs.POLL_SECONDS)
    app.list(record(A, "failed"), record(B, log_id=None))
    assert not app.asked()
    app.loop.advance(app_jobs.POLL_SECONDS)
    app.list(record(A, "failed"), record(B))
    assert app.asked()[0][1] == {"action": "output", "id": B, "stream": "stdout", "offset": 0}


def test_the_list_is_current_while_the_tab_is_open_and_asks_for_nothing_else():
    app = Jobs()
    app.controller.open_work("plan")
    app.loop.advance(60)
    assert not app.sent()  # another tab
    app.controller.show_work("jobs")
    app.list(record(A, "exited"))
    app.loop.advance(60)
    assert len(app.sent()) == 1  # nothing runs
    app.controller.refresh_work()
    app.controller.refresh_work()  # two at once: one now, one after it
    assert len(app.asked()) == 1
    app.list(record(A, "running"))
    app.list(record(A, "running"))
    assert len(app.sent()) == 3 and not app.asked()
    for _ in range(5):
        app.loop.advance(app_jobs.POLL_SECONDS)
        assert len(app.asked()) == 1  # every two seconds, one in flight
        app.loop.advance(app_jobs.POLL_SECONDS * 10)
        assert len(app.asked()) == 1
        app.list(record(A, "running"))
    posts = []
    app.view.listen(lambda name, _item: posts.append(name))
    app.loop.advance(app_jobs.POLL_SECONDS)
    app.list(record(A, "running"))
    assert "work" not in posts  # nothing changed, nothing is drawn
    app.controller.close_work()
    sent = len(app.sent())
    app.loop.advance(60)
    assert len(app.sent()) == sent  # closed


def test_the_events_that_can_start_end_or_change_a_command_are_followed_by_a_reading():
    app = Jobs()

    def finished(tool, call):
        for kind in (
            {"type": "tool_started", "call_id": call, "tool": tool, "summary": tool},
            {"type": "tool_finished", "result": {"call_id": call, "status": "success"}},
        ):
            app.client.receive({"event": {"kind": kind, "ts_ms": 1000}})
        app.loop.run()

    finished("background", "c0")
    assert not app.sent()  # the tab is closed
    app.open()
    for number, (tool, reads) in enumerate(
        [("background", 1), ("job_stop", 1), ("jobs", 1), ("read", 0), ("shell", 0)]
    ):
        finished(tool, f"c{number + 1}")
        assert len(app.asked()) == reads, tool
        if reads:
            app.list()
    app.client.receive({"event": {"kind": {"type": "turn_ended", "stop": "completed"}}})
    app.loop.run()
    app.list()
    # So is a /jobs the person types.
    app.type("/jobs stop " + A)
    number = app.client.requests[-1][0]
    app.client.receive({"id": number, "result": {"text": "{}", "continue": True}})
    app.loop.run()
    assert len(app.asked()) == 1


def test_a_running_command_s_output_grows_and_is_read_to_its_end():
    app = Jobs()
    app.open(record())
    app.jobs.open(A, "stdout")
    app.page("one\n", None, record(), stored=4, capture_complete=False)
    # A capture that still runs is not called incomplete.
    assert (app.shown()["text"], app.shown()["note"]) == ("one\n", "")
    app.loop.advance(app_jobs.POLL_SECONDS)
    app.list(record())
    assert app.page("one\ntwo\n", 8, record(), capture_complete=False)["offset"] == 0
    assert app.shown()["text"] == "one\ntwo\n" and app.shown()["more"]
    app.loop.advance(app_jobs.POLL_SECONDS)
    app.list(record())
    assert not app.asked()  # more waits for the person's Next part
    app.jobs.open(A, "stdout", more=True)
    assert app.page("thr", None, record(), capture_complete=False)["offset"] == 8
    # It ended between the list and the output: its last part is read once more.
    app.loop.advance(app_jobs.POLL_SECONDS)
    app.list(record(A, "exited", exit_code=2))
    assert app.page("three\n", None)["offset"] == 8
    assert app.shown()["text"] == "one\ntwo\nthree\n" and not app.asked()
    app.loop.advance(60)
    assert not app.asked()


def test_what_the_tab_keeps_of_one_output_is_bounded(monkeypatch):
    monkeypatch.setattr(app_jobs, "OUTPUT_CHARACTERS", 10)
    app = Jobs()
    app.open(record(A, "exited"))
    app.jobs.open(A, "stdout")
    app.page("12345678", 8)
    app.jobs.open(A, "stdout", more=True)
    app.page("90123456", 16)
    assert app.shown()["text"] == "1234567890123456" and not app.shown()["more"]
    assert app.shown()["note"] == f"Continue with /jobs {A} stdout 16"


def test_a_reading_for_the_count_says_nothing_in_another_tab():
    app = Jobs()
    app.controller.open_work("activity")
    app.view.set_work(loading=True, message="Reading…")
    app.controller._peek("jobs")
    app.answer(error={"code": "io", "message": "Storage file is damaged"})
    app.controller._peek("jobs")
    app.list(record())
    assert (app.work.loading, app.work.message, app.work.failed) == (True, "Reading…", "")
    assert len(app.work.job_rows) == 1


def test_a_log_that_is_gone_says_so_and_the_parts_read_stay():
    app = Jobs()
    app.open(record(A, "exited"))
    app.jobs.open(A, "stdout")
    app.page("first", 5)
    app.jobs.open(A, "stdout", more=True)
    gone = "Command log is unavailable or expired; no command was rerun"
    app.answer(error={"code": "invalid_arguments", "message": gone})
    shown = app.shown()
    assert (shown["text"], shown["note"], shown["loading"]) == ("first", gone, False)
    assert shown["more"]  # it can be asked for again


def test_a_list_that_cannot_be_read_says_so_and_never_takes_the_rows_away():
    app = Jobs()
    app.controller.open_work("jobs")
    assert app.work.loading
    app.answer(error={"code": "io", "message": "Storage file is damaged"})
    work = app.work
    assert (work.failed, work.failed_detail, work.loading) == (
        "Gear Fifth could not read the background commands.",
        "Storage file is damaged",
        False,
    )
    app.controller.refresh_work()  # Try again
    app.list(record(), unreadable=2, truncated=True)
    data = work_data(app.view)
    assert not work.failed and (data["jobs_unreadable"], data["jobs_truncated"]) == (2, True)
    app.loop.advance(app_jobs.POLL_SECONDS)
    app.answer(error={"code": "busy", "message": "A timeline is opening."})
    assert [row.id for row in work.job_rows] == [A] and not work.failed
    assert work.message == "Gear Fifth could not read the background commands."
    app.loop.advance(app_jobs.POLL_SECONDS)  # and it goes on trying
    app.list({"id": 7}, "junk", record(), None)
    assert [row.id for row in work.job_rows] == [A] and work.message == ""


@pytest.mark.parametrize("late", ["exited", "gone"])
def test_a_stop_is_asked_once_and_one_that_comes_too_late_says_how_it_ended(late):
    app = Jobs()
    app.open(record())
    app.jobs.stop(A)
    app.jobs.stop(A)
    assert [params for _, params in app.asked()] == [{"action": "stop", "id": A}]
    assert work_data(app.view)["jobs"][0]["stopping"]
    if late == "exited":
        app.answer({"job": record(A, "exited", exit_code=0)})
        (row,) = app.work.job_rows
        assert (row.state, row.exit_code) == ("exited", 0)
    else:
        words = "No background job with this ID in this folder"
        app.answer(error={"code": "invalid_arguments", "message": words})
        (row,) = work_data(app.view)["jobs"]
        assert row["refused"] == words and not row["stopping"]
        app.list()
        assert app.work.job_rows == []
    assert app.work.job_stops == {}


def test_a_stop_its_supervisor_has_not_carried_out_yet_goes_on_stopping():
    app = Jobs()
    app.open(record())
    # A stop does not wait for the reading in flight.
    app.loop.advance(app_jobs.POLL_SECONDS)
    app.jobs.stop(A)
    assert [params["action"] for _, params in app.asked()] == ["list", "stop"]
    app.answer({"job": record(A, stop_requested=True)}, at=1)
    assert work_data(app.view)["jobs"][0]["stopping"] and app.work.job_stops == {}
    app.list(record(A, stop_requested=True))
    app.list(record(A, "cancelled", stop_requested=True))
    (row,) = work_data(app.view)["jobs"]
    assert row["state"] == "cancelled" and not row["stopping"]


def test_a_runtime_that_stops_leaves_the_rows_and_nothing_pending():
    app = Jobs()
    app.open(record(), record(B, "exited"))
    app.jobs.open(A, "stdout")
    app.page("one\n", None, record(), capture_complete=False)
    app.jobs.stop(A)
    app.jobs.open(B, "stdout")
    app.client.stop()
    app.loop.run()
    assert [row.id for row in app.work.job_rows] == [A, B]
    data = work_data(app.view)
    assert not any(row["stopping"] or row["refused"] for row in data["jobs"])
    assert data["message"] == "Not connected."
    assert (data["job_output"]["note"], data["job_output"]["loading"]) == ("Not connected.", False)
    sent = len(app.sent())
    app.loop.advance(60)
    app.jobs.stop(A)
    app.jobs.open(A, "stdout")
    app.controller.refresh_work()
    assert len(app.sent()) == sent
    assert work_data(app.view)["jobs"][0]["refused"] == "Not connected."
    assert app.shown()["note"] == "Not connected."
    assert app.view.draft == "keep this draft"


def test_the_count_and_the_mark_are_read_when_a_task_that_started_one_ends():
    app = Jobs()
    app.client.steps = [step for step in app.client.steps if step["request"]["method"] != "send"]
    app.type("start the server")
    send = app.client.requests[-1][0]
    kind = {"type": "tool_started", "call_id": "c", "tool": "background", "summary": "Run: x"}
    app.client.receive({"event": {"kind": kind}})
    app.client.receive({"id": send, "result": {"stop": "completed", "usage": {}}})
    app.loop.run()
    app.list(record())
    data = work_data(app.view)
    assert [row["active"] for row in data["jobs"]] == [True] and not data["open"]
    assert not data["loading"] and not app.asked()
    assert app.jobs.timer is None
    app.loop.advance(60)
    assert len(app.sent()) == 1


def test_the_polls_of_a_long_command_are_few_and_read_nothing_that_cannot_change(monkeypatch):
    app = Jobs()
    app.open(record(started_ms=NOW - 301_000))
    sent = len(app.sent())
    for _ in range(4):
        app.loop.advance(2)
    assert len(app.sent()) == sent
    app.loop.advance(2)
    assert len(app.sent()) == sent + 1  # every ten seconds after five minutes
    app.list(record(started_ms=NOW - 301_000), record(B))
    app.loop.advance(app_jobs.POLL_SECONDS)
    app.list(record(started_ms=NOW - 301_000))  # a younger one ran beside it
    # One whose state has ended is not asked about, whatever its supervisor still does.
    app = Jobs()
    app.open(record(state="unknown", active=True), record(B, "exited", active=True))
    app.loop.advance(600)
    assert not app.asked() and not any(row.active for row in app.work.job_rows)
    # A part with another one after it cannot change, also where the tab stops reading on.
    monkeypatch.setattr(app_jobs, "OUTPUT_CHARACTERS", 10)
    app = Jobs()
    app.open(record())
    app.jobs.open(A, "stdout")
    app.page("123456789012", 12, record(), capture_complete=False)
    assert app.shown()["note"].startswith("Continue with /jobs")
    for _ in range(5):
        app.loop.advance(app_jobs.POLL_SECONDS)
        app.list(record())
        assert not app.asked()


def test_nothing_is_asked_for_while_the_window_is_hidden():
    app = Jobs()
    app.open(record())
    app.jobs.window_shown = lambda: False
    sent = len(app.sent())
    for _ in range(50):
        app.loop.advance(app_jobs.POLL_SECONDS)
    app.client.receive({"event": {"kind": {"type": "turn_ended", "stop": "completed"}}})
    app.controller._peek("jobs")
    app.loop.run()
    assert len(app.sent()) == sent
    app.jobs.window_shown = lambda: True
    app.jobs.shown_again()
    app.list(record(A, "exited"))
    assert len(app.sent()) == sent + 1
    # Covered and shown again without an event, it is read at the next look.
    app.controller.refresh_work()
    app.list(record())
    app.jobs.window_shown = lambda: False
    app.loop.advance(app_jobs.POLL_SECONDS)
    assert not app.asked()
    app.jobs.window_shown = lambda: True
    app.loop.advance(app_jobs.POLL_SECONDS)
    assert len(app.asked()) == 1


def test_a_list_asked_for_before_a_stop_s_reply_does_not_undo_it():
    app = Jobs()
    app.open(record())
    app.loop.advance(app_jobs.POLL_SECONDS)
    app.jobs.stop(A)
    app.answer({"job": record(A, "cancelled", stop_requested=True)}, at=1)
    app.list(record())  # what the store said before the stop
    assert [row.state for row in app.work.job_rows] == ["cancelled"]
    app.list(record(A, "cancelled", stop_requested=True))  # it was read again
    assert [row.state for row in app.work.job_rows] == ["cancelled"] and not app.asked()


def test_readings_draw_no_control_again():
    app = Jobs()
    app.open(record())
    posts = []
    app.view.listen(lambda name, _item: posts.append(name))
    for _ in range(10):
        app.loop.advance(app_jobs.POLL_SECONDS)
        app.list(record())
    assert posts == []


def test_the_replay_excuses_only_the_list():
    app = App("edit_approved")
    app.start()
    client = app.client
    for params in (
        {"action": "list"},
        {"action": "stop", "id": A},
        {"action": "output", "id": A, "stream": "stdout", "offset": 0},
    ):
        client.request("jobs", params)
    assert client.surprises() == [
        ("jobs", params)
        for params in (
            {"action": "stop", "id": A},
            {"action": "output", "id": A, "stream": "stdout", "offset": 0},
        )
    ]
    # A recorded list is no answer to a stop.
    app = App("long_task")
    app.start()
    app.client.request("jobs", {"action": "stop", "id": A})
    assert app.client.surprises() == [("jobs", {"action": "stop", "id": A})]


def test_command_output_from_activity_opens_the_chosen_command_after_listing():
    app = Jobs()
    app.controller.open_work("jobs", job=B)
    assert app.work.remembered_view == "activity"
    assert [params for _, params in app.asked()] == [{"action": "list"}]
    app.list(record(A), record(B, "exited", exit_code=1))
    assert app.page("failure") == {"action": "output", "id": B, "stream": "stderr", "offset": 0}
    assert app.work.job_output["id"] == B


@pytest.mark.parametrize("reading", [False, True])
def test_stop_reply_with_final_state_still_reads_the_tail_of_the_open_log(reading):
    app = Jobs()
    app.open(record())
    app.jobs.open(A, "stdout")
    app.page("working", None, record(), capture_complete=False)
    if reading:
        app.loop.advance(app_jobs.POLL_SECONDS)
        app.list(record())
    app.jobs.stop(A)
    stopped = record(A, "cancelled", stop_requested=True)
    app.answer({"job": stopped}, at=-1)
    if reading:
        app.page("working...", None, record(), capture_complete=False)
    app.list(stopped)
    assert [params["action"] for _, params in app.asked()] == ["output"]
    app.page("working...\nfinished", None, stopped)
    assert app.shown()["text"].endswith("finished")
    app.loop.advance(60)
    assert not app.asked()
