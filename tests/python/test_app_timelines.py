"""Desktop timeline controls at the web intent, Work state and JSONL boundaries."""

import json

import pytest
from test_app_controller import App

from gearfifth.app.settings import AppSettings, load, save
from gearfifth.app.timelines import POLL_SECONDS
from gearfifth.app.view_model import ToolStep
from gearfifth.app.webstate import parse_intent, step, work_data

BRANCH = "fork-b"
OTHER = "fork-c"
INSTANCE = "c" * 32
TOKEN = "a" * 32


def intent(action, **fields):
    return parse_intent(json.dumps({"type": "timeline", "action": action, **fields}))


@pytest.mark.parametrize(
    ("action", "fields"),
    [
        ("graph", {}),
        ("save", {"label": "Before changing auth"}),
        ("fork", {"checkpoint": "main:12", "switch": True}),
        ("start", {"checkpoint": "main:12", "task": " \nfirst\nsecond "}),
        ("run", {"branch": BRANCH, "task": "Review the change"}),
        ("open", {"branch": BRANCH}),
        ("steps", {"checkpoint": "main:12"}),
        ("compare", {"before": "main:2", "after": "fork-b:4", "path": "code/a.py"}),
        ("compare", {"before": "main:2", "after": "fork-b:4", "path": "."}),
        ("control", {"branch": BRANCH, "command": "hold", "task_seq": 2, "instance": INSTANCE}),
        ("review", {"branch": BRANCH}),
        ("step_checkpoint", {"result_seq": 5, "task_seq": 4}),
    ],
)
def test_action_specific_intents(action, fields):
    taken = intent(action, **fields, source_session="main")
    assert taken and taken.fields == {"action": action, **fields, "source_session": "main"}


@pytest.mark.parametrize(
    ("action", "fields"),
    [
        ("save", {"label": "multi\nline"}),
        ("save", {"workspace": "/"}),
        ("start", {"checkpoint": "main:1", "task": " \n"}),
        ("fork", {"checkpoint": "main:01"}),
        ("run", {"branch": "../outside", "task": "test"}),
        ("open", {"branch": BRANCH, "activate": True}),
        ("steps", {"checkpoint": "main:0"}),
        ("compare", {"before": "main:1", "after": "main:2", "path": "../other"}),
        ("control", {"branch": BRANCH, "command": "hold", "task_seq": True, "instance": INSTANCE}),
        ("control", {"branch": BRANCH, "command": "stop", "task_seq": 2, "instance": "abc"}),
        ("step_checkpoint", {"result_seq": 2**53}),
        ("step_checkpoint", {"result_seq": 2, "source_session": "../old"}),
        ("review", {"branch": BRANCH, "decision": "deny"}),
        (
            "review",
            {
                "branch": BRANCH,
                "request_id": "x",
                "token": TOKEN,
                "task_seq": 2,
                "instance": INSTANCE,
                "decision": "approve",
                "scope": "once",
            },
        ),
    ],
)
def test_untrusted_page_cannot_supply_native_answers_or_unrelated_fields(action, fields):
    assert intent(action, **fields) is None


def test_removed_usage_tab_falls_back_to_activity(tmp_path):
    path = tmp_path / "desktop.json"
    path.write_text('{"work_view":"usage"}')
    assert load(path).work_view == "activity"
    assert parse_intent('{"type":"work","view":"usage"}') is None
    path.write_text('{"work_view":"plan"}')
    assert load(path).work_view == "activity"
    assert parse_intent('{"type":"work","view":"plan"}')


def test_settings_remember_timelines_and_steps_expose_their_record_identity(tmp_path):
    path = tmp_path / "desktop.json"
    assert save(path, AppSettings(work_view="timelines"))
    assert load(path).work_view == "timelines"
    assert parse_intent('{"type":"work","view":"timelines"}')
    assert step(ToolStep(seq=6, state="done"))["result_seq"] == 6
    assert step(ToolStep())["result_seq"] is None


def active():
    app = App("edit_approved")
    app.start()
    assert app.controller.ready
    app.client.silent = True
    return app


def requests(app, action):
    return [
        (n, args)
        for n, method, args in app.client.requests
        if method == "timelines" and args["action"] == action
    ]


def answer(app, identifier, result=None, *, error=""):
    packet = {"error": {"message": error}} if error else {"result": result or {}}
    app.client.receive({"id": identifier, **packet})
    app.loop.run()


def finish(app, action, result=None, *, error=""):
    answer(app, requests(app, action)[-1][0], result, error=error)


def graph(source, *, current=None, branch=None):
    return {
        "current": current or source,
        "heads": [
            {"session": source, "name": "Main", "node": source + ":20"},
            {
                "session": BRANCH,
                "name": "Branch 1",
                "node": BRANCH + ":23",
                "base": source + ":10",
                **(branch or {}),
            },
            {
                "session": OTHER,
                "name": "Branch 2",
                "node": source + ":10",
                "base": source + ":10",
                "live": {"state": "running", "task_seq": 5, "instance": INSTANCE},
            },
        ],
        "nodes": [{"id": n} for n in (source + ":10", source + ":20", BRANCH + ":23")],
    }


def visible():
    app = active()
    app.controller.open_work("timelines")
    main = app.controller.session_id
    finish(app, "graph", graph(main))
    return app, main


def test_graph_is_lazy_and_events_timers_and_refresh_clicks_coalesce():
    app = active()
    controller, main = app.controller, app.controller.session_id
    app.loop.advance(20)
    assert not requests(app, "graph")
    assert app.type("/timelines")
    assert app.view.work.view == "timelines" and app.view.work.open
    assert not app.client.sent("send")
    for _ in range(25):
        controller.refresh_work()
        app.client.receive({"event": {"type": "timelines_changed", "session": main}})
    app.loop.run()
    assert len(requests(app, "graph")) == 1
    finish(app, "graph", graph(main))
    assert work_data(app.view)["timelines"]["heads"][1]["session"] == BRANCH
    app.loop.advance(0.2)
    assert len(requests(app, "graph")) == 2
    finish(app, "graph", graph(main))
    # A different session's event cannot trigger a new read.
    app.client.receive({"event": {"type": "timelines_changed", "session": BRANCH}})
    app.loop.run()
    app.loop.advance(0.2)
    assert len(requests(app, "graph")) == 2
    app.loop.advance(POLL_SECONDS)
    assert len(requests(app, "graph")) == 3
    controller.close_work()
    finish(app, "graph", graph(main))
    app.loop.advance(20)
    assert len(requests(app, "graph")) == 3


def test_start_and_run_preserve_exact_task_and_own_only_this_supervisors_active_workers():
    app, main = visible()
    controller = app.controller
    assert not controller.has_running_timeline_agents()  # external live sibling
    assert app.type("Keep working in Main.")
    app.view.set_draft("Main's unsent correction")
    task = "  First line\n\nSecond line with a /command\n"
    assert controller.timeline({"action": "start", "checkpoint": main + ":10", "task": task})
    assert requests(app, "start")[-1][1] == {
        "action": "start",
        "source_session": main,
        "checkpoint": main + ":10",
        "task": task,
    }
    assert controller.has_running_timeline_agents()
    assert not controller.timeline({"action": "start", "checkpoint": main + ":10", "task": task})
    assert not controller.timeline({"action": "save"})
    finish(app, "start", {"branch": BRANCH, "message": "Started Branch 1."})
    assert app.view.draft == "Main's unsent correction"
    assert app.view.work.timelines["receipt"]["branch"] == BRANCH
    assert controller.timeline({"action": "run", "branch": OTHER, "task": "Proceed separately."})
    finish(app, "run", {"branch": OTHER, "message": "Starting Branch 2."})
    assert [p["text"] for p in app.client.sent("send")] == ["Keep working in Main."]
    controller.close_work()
    app.loop.advance(0.3)
    done = graph(main, branch={"run_state": "completed"})
    done["heads"][2]["run_state"] = "failed"
    finish(app, "graph", done)
    answer(app, next(n for n, m, _ in app.client.requests if m == "send"), {"stop": "completed"})
    assert not controller.has_running_timeline_agents()
    assert not controller.needs_confirmation_to_close()


def test_a_graph_started_before_assignment_cannot_mark_its_replacement_task_finished():
    app, main = visible()
    controller = app.controller
    controller.refresh_work()
    stale = requests(app, "graph")[-1][0]
    assert controller.timeline({"action": "run", "branch": BRANCH, "task": "Try again."})
    finish(app, "run", {"branch": BRANCH})
    answer(app, stale, graph(main, branch={"run_state": "completed"}))
    assert controller.has_running_timeline_agents()
    app.loop.advance(0.2)
    finish(app, "graph", graph(main, branch={"run_state": "approval"}))
    assert controller.needs_confirmation_to_close()
    controller.refresh_work()
    finish(app, "graph", graph(main, branch={"run_state": "stopped"}))
    assert not controller.needs_confirmation_to_close()


def test_scope_foreign_targets_out_of_order_details_and_closed_panel_are_guarded():
    app, main = visible()
    controller = app.controller
    for fields in (
        {"action": "open", "branch": "outside"},
        {"action": "save", "source_session": BRANCH},
        {"action": "steps", "checkpoint": "other:20"},
    ):
        assert not controller.timeline(fields)
    point, head = main + ":10", BRANCH + ":23"
    for path in ("a.txt", "b.txt"):
        assert controller.timeline(
            {"action": "compare", "before": point, "after": head, "path": path}
        )
    assert len(requests(app, "compare")) == 1
    # Selecting several more files during the first read only keeps the last.
    for path in ("c.txt", "d.txt", "b.txt"):
        assert controller.timeline(
            {"action": "compare", "before": point, "after": head, "path": path}
        )
    finish(
        app, "compare", {"before": point, "after": head, "path": "a.txt", "lines": [["+", "+old"]]}
    )
    assert app.view.work.timelines["comparison"] is None
    assert [p["path"] for _, p in requests(app, "compare")] == ["a.txt", "b.txt"]
    finish(
        app,
        "compare",
        {"before": point, "after": head, "path": "b.txt", "lines": [["+", "+second"]]},
    )
    assert app.view.work.timelines["comparison"]["path"] == "b.txt"
    assert controller.timeline({"action": "steps", "checkpoint": point})
    controller.show_work("plan")
    finish(app, "steps", {"node": point, "steps": [{"text": "Old background reply"}]})
    assert app.view.work.timelines["steps"] is None
    controller.open_work("timelines")
    finish(
        app, "graph", {**graph(main), "scope_blocked": True, "issue": "Choose a project folder."}
    )
    assert not controller.timeline({"action": "save"})
    assert app.view.work.timelines["notice"] == "Choose a project folder."
    assert not requests(app, "save")


def test_only_the_current_step_can_lookup_its_points_and_the_selected_live_task_its_controls():
    app, main = visible()
    controller = app.controller
    app.view.add(ToolStep(seq=6, state="done"))
    controller.close_work()
    assert not controller.timeline({"action": "step_checkpoint", "result_seq": 999})
    assert controller.timeline(
        {"action": "step_checkpoint", "result_seq": 6, "source_session": main}
    )
    assert app.view.work.open and app.view.work.view == "timelines"
    finish(app, "step_checkpoint", {"before": main + ":10", "after": main + ":20"})
    assert app.view.work.timelines["step_checkpoint"]["result_seq"] == 6
    first = app.view.work.timelines["step_checkpoint"]
    assert first["source_session"] == main
    assert controller.timeline({"action": "step_checkpoint", "result_seq": 6})
    finish(app, "step_checkpoint", {"before": main + ":10", "after": main + ":20"})
    assert app.view.work.timelines["step_checkpoint"]["serial"] > first["serial"]
    assert not controller.timeline(
        {
            "action": "control",
            "branch": OTHER,
            "command": "hold",
            "task_seq": 4,
            "instance": INSTANCE,
        }
    )
    assert controller.timeline(
        {
            "action": "control",
            "branch": OTHER,
            "command": "hold",
            "task_seq": 5,
            "instance": INSTANCE,
        }
    )
    finish(app, "control", {"message": "Hold requested"})
    assert app.view.work.timelines["notice"] == "Hold requested"


def test_branch_approval_checks_exact_identity_and_allowed_scope_without_touching_foreground():
    app, main = visible()
    controller = app.controller
    identity = {"token": TOKEN, "request_id": "approval-7", "task_seq": 15, "instance": INSTANCE}
    review = {
        "branch": BRANCH,
        "approval": {
            **identity,
            "display": {"overview": ["Write file"]},
            "scopes": ["once"],
            "confirm": False,
        },
    }
    assert controller.timeline({"action": "review", "branch": BRANCH})
    finish(app, "review", review)
    assert app.view.work.timelines["review"] == review
    correct = {
        "action": "review",
        "source_session": main,
        "branch": BRANCH,
        **identity,
        "decision": "approve",
        "scope": "once",
    }
    assert not controller.timeline({**correct, "scope": "session"})
    assert not controller.timeline({**correct, "token": "b" * 32})
    assert controller.timeline(correct)
    assert app.view.work.timelines["review"] is None
    assert requests(app, "review")[-1][1] == correct
    assert not app.client.sent("approve")
    finish(app, "review", {"branch": BRANCH, "accepted": True, "message": "Approval answer sent."})
    assert not controller.timeline(correct)
    assert controller.timeline({"action": "review", "branch": BRANCH})
    finish(app, "review", review)
    controller.refresh_work()
    finish(app, "graph", graph(main, branch={"run_state": "completed"}))
    assert app.view.work.timelines["review"] is None
    assert not controller.timeline(correct)


def hydrate_switch(app, main, target):
    finish(
        app,
        "open",
        {
            "branch": target,
            "workspace": "/project/" + target,
            "message": "Branch ready.",
            "status": {
                "protocol_version": 1,
                "session_id": target,
                "workspace": "/project/" + target,
                "mode": "build",
                "model": {"provider": "offline", "model": "fixture"},
            },
        },
    )

    def latest(method):
        return next(n for n, m, _ in reversed(app.client.requests) if m == method)

    answer(app, latest("history"), {"items": [{"role": "user", "text": "Only for " + target}]})
    answer(app, latest("command"), {"text": "build"})
    assert app.controller.ready and app.controller.session_id == target
    finish(app, "graph", graph(main, current=target, branch={"run_state": "running"}))


def test_in_place_open_keeps_workers_and_each_draft_while_dropping_late_replies():
    app, main = visible()
    controller, client = app.controller, app.client
    controller.refresh_work()
    finish(app, "graph", graph(main, branch={"run_state": "running"}))
    assert controller.has_running_timeline_agents()
    app.view.set_draft("Main draft, kept here")
    assert controller.timeline({"action": "steps", "checkpoint": main + ":10"})
    old_request = requests(app, "steps")[-1][0]
    assert controller.timeline({"action": "open", "branch": OTHER})
    assert requests(app, "open")[-1][1] == {
        "action": "open",
        "source_session": main,
        "branch": OTHER,
        "activate": True,
    }
    assert not controller.submit()
    hydrate_switch(app, main, OTHER)
    assert app.client is client and not client.closed and len(app.clients) == 1
    assert controller.has_running_timeline_agents()
    assert app.view.work.open and app.view.work.view == "timelines"
    assert app.view.draft == ""
    answer(app, old_request, {"node": main + ":10", "steps": [{"text": "From Main"}]})
    client.receive(
        {"event": {"session": main, "kind": {"type": "assistant_delta", "text": "late text"}}}
    )
    app.loop.run()
    assert app.view.work.timelines["steps"] is None
    assert not app.items("assistant")
    app.view.set_draft("Other branch draft")
    assert not controller.timeline({"action": "save", "source_session": main})
    assert controller.timeline({"action": "open", "branch": main, "source_session": OTHER})
    hydrate_switch(app, main, main)
    assert app.view.draft == "Main draft, kept here"
    assert controller.has_running_timeline_agents()


def test_fork_can_rewind_and_reports_a_retained_branch_if_activation_fails():
    app, main = visible()
    controller = app.controller
    app.view.set_draft("Keep my original draft")
    assert controller.timeline({"action": "fork", "checkpoint": main + ":10", "switch": True})
    assert "switch" not in requests(app, "fork")[-1][1]
    finish(app, "fork", {"branch": BRANCH, "message": "Branch saved."})
    assert requests(app, "open")[-1][1]["branch"] == BRANCH
    finish(app, "open", error="This branch is already open.")
    assert app.view.work.timelines["notice"] == "This branch is already open."
    receipt = app.view.work.timelines["receipt"]
    assert not receipt["ok"] and receipt["action"] == "open" and receipt["branch"] == BRANCH
    assert controller.session_id == main and app.view.draft == "Keep my original draft"


def test_unsuccessful_assignments_publish_fresh_retryable_receipts_and_keep_the_composer():
    app, main = visible()
    controller = app.controller
    app.view.set_draft("An unrelated Main draft.")
    args = {"action": "start", "checkpoint": main + ":10", "task": "Retry this task."}
    for attempt in (1, 2):
        assert controller.timeline(args)
        finish(app, "start", error="Could not launch the saved agent.")
        receipt = app.view.work.timelines["receipt"]
        assert not receipt["ok"] and receipt["serial"] == attempt
        assert receipt["action"] == "start" and receipt["checkpoint"] == args["checkpoint"]
        assert receipt["message"] == "Could not launch the saved agent."
        assert not app.view.work.timelines["busy"]
    assert app.view.draft == "An unrelated Main draft."
    assert not controller.has_running_timeline_agents()


@pytest.mark.parametrize(
    "command,action",
    [
        ("start", "start"),
        ("run", "run"),
        ("fork", "fork"),
        ("rewind", "fork"),
        ("review", "review"),
        ("status", "graph"),
    ],
)
def test_composer_subcommands_use_the_desktop_supervisor(command, action):
    app, main = visible()
    task = "  Test one\n\n/test two  "
    point = main + ":10"
    target = point if command in ("start", "fork", "rewind") else BRANCH
    command_text = "/timelines " + command + " " + target
    if command in ("run", "start"):
        assert app.type("Work on Main.")
        command_text += " " + task
    app.controller.close_work()
    assert app.type(command_text)
    assert app.view.work.open and app.view.work.view == "timelines"
    assert app.view.draft == ""
    assert not any(params["text"].startswith("/timelines") for params in app.client.sent("command"))
    sent = requests(app, action)[-1][1]
    assert sent["source_session"] == main
    if command in ("run", "start"):
        assert sent["task"] == task
        finish(app, action, {"branch": BRANCH})
        assert app.view.work.timelines["navigation"]["branch"] == BRANCH
        assert not app.client.sent("steer")
    elif command in ("fork", "rewind"):
        assert sent["checkpoint"] == point
        finish(app, "fork", {"branch": BRANCH})
        assert bool(requests(app, "open")) == (command == "rewind")
    else:
        assert app.view.work.timelines["navigation"]["view"] == (
            "review" if command == "review" else "branches"
        )
        assert app.view.work.timelines["navigation"]["branch"] == BRANCH


def test_first_composer_request_waits_for_its_family_and_drops_an_edited_or_abandoned_draft():
    app = active()
    main = app.controller.session_id
    line = "/timelines start " + main + ":10 Explain this diff."
    assert not app.type(line) and app.view.draft == line
    assert not requests(app, "start")
    app.view.set_draft("This draft replaced the command.")
    finish(app, "graph", graph(main))
    assert not requests(app, "start")
    assert app.view.draft == "This draft replaced the command."

    app = active()
    assert not app.type(line)
    finish(app, "graph", graph(main))
    assert len(requests(app, "start")) == 1
    assert not app.view.draft
    finish(app, "start", error="The branch could not be opened.")
    assert app.view.draft == line  # exactly ready to retry

    app = active()
    assert not app.type(line)
    app.controller.close_work()
    finish(app, "graph", graph(main))
    assert not requests(app, "start")
    assert app.view.draft == line


def test_a_typed_rewind_while_running_leaves_the_original_workspace_and_forks_alone():
    app, main = visible()
    assert app.type("Work on Main.")
    line = "/timelines rewind " + main + ":10"
    assert not app.type(line)
    assert app.view.draft == line
    assert not requests(app, "fork") and not requests(app, "open")


def test_worker_events_replace_strict_stage_without_disarming_an_unchanged_question():
    app, main = visible()
    controller = app.controller
    head = {
        "can_review": True,
        "run_state": "approval",
        "live": {"task_seq": 15, "instance": INSTANCE},
    }
    identity = {"token": TOKEN, "request_id": "first", "task_seq": 15, "instance": INSTANCE}
    approval = {
        **identity,
        "display": {"overview": "Write file", "details": "{}"},
        "scopes": ["once"],
        "strict": True,
        "confirm": False,
    }
    controller.refresh_work()
    finish(app, "graph", graph(main, branch=head))
    assert controller.timeline({"action": "review", "branch": BRANCH})
    finish(app, "review", {"branch": BRANCH, "approval": approval})
    app.client.receive({"event": {"type": "timelines_changed", "session": main}})
    app.loop.run()
    app.loop.advance(0.2)
    finish(app, "graph", graph(main, branch=head))
    assert app.view.work.timelines["review"]["approval"] == approval
    assert len(requests(app, "review")) == 2
    second = {**approval, "request_id": "second", "token": "b" * 32, "confirm": True}
    finish(app, "review", {"branch": BRANCH, "approval": second})
    assert app.view.work.timelines["review"]["approval"] == second
    assert not controller.timeline(
        {"action": "review", "branch": BRANCH, **identity, "decision": "approve", "scope": "once"}
    )


def test_accepting_the_first_strict_stage_fetches_a_fresh_confirmation_after_the_gap():
    app, main = visible()
    controller = app.controller
    identity = {"token": TOKEN, "request_id": "first", "task_seq": 15, "instance": INSTANCE}
    approval = {
        **identity,
        "display": {"overview": "Write file"},
        "scopes": ["once"],
        "strict": True,
        "confirm": False,
    }
    assert controller.timeline({"action": "review", "branch": BRANCH})
    finish(app, "review", {"branch": BRANCH, "approval": approval})
    assert controller.timeline(
        {"action": "review", "branch": BRANCH, **identity, "decision": "approve", "scope": "once"}
    )
    assert app.view.work.timelines["review"] is None
    finish(app, "review", {"branch": BRANCH, "accepted": True})
    assert app.view.work.timelines["receipt"]["awaiting_confirmation"]
    controller.refresh_work()
    finish(app, "graph", graph(main, branch={"run_state": "running", "can_review": False}))
    assert len(requests(app, "review")) == 2
    controller.refresh_work()
    finish(app, "graph", graph(main, branch={"run_state": "approval", "can_review": True}))
    assert requests(app, "review")[-1][1] == {
        "action": "review",
        "branch": BRANCH,
        "source_session": main,
    }
    second = {**approval, "request_id": "next", "token": "b" * 32, "confirm": True}
    finish(app, "review", {"branch": BRANCH, "approval": second})
    assert app.view.work.timelines["review"]["approval"] == second
    assert not controller.timeline(
        {"action": "review", "branch": BRANCH, **identity, "decision": "approve", "scope": "once"}
    )
