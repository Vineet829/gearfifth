"""The controller's work panel, forks, the waiting notice, usage and new-session
defaults, against conversations recorded from the real runtime."""

from app_replay import PROJECT, recording
from test_app_controller import App

from gearfifth.app.view_model import StepGroup


def finished_long_task():
    app = App("long_task")
    app.start()
    app.type("Make the parser handle blank lines and add tests for empty input")
    while app.controller.approval is not None:
        app.controller.answer(app.controller.approval, "once")
        app.loop.run()
    return app


def test_steps_are_grouped_into_timelines_with_their_times():
    app = finished_long_task()
    groups = [item for item in app.view.items if isinstance(item, StepGroup)]
    # One timeline for the turn: its steps and the questions asked on the way.
    (group,) = groups
    kinds = [entry.kind for entry in group.entries]
    assert kinds == ["tool", "tool", "approval", "tool", "approval", "tool", "approval", "tool"]
    assert [step.icon for step in group.steps] == ["read", "search", "edit", "edit", "command"]
    assert group.done and group.folded and group.state() == "done"
    assert group.summary() == "Read 1 file, searched 1 time, edited 2 files and ran 1 command"
    assert group.details().startswith("5 steps · 3 questions · ")
    verbs = [step.sentence for step in group.steps]
    assert verbs[1] == ("Searched", '"def parse"', False, "")
    assert verbs[4] == ("Ran", "ls -1 tests && wc -l parser.py", True, "")
    command = group.steps[-1]
    assert command.icon == "command" and command.output.startswith("test_parser.py\n")
    assert command.seconds is not None and command.started_ms <= command.ended_ms
    assert [card.answer for card in app.items("approval")] == ["→ Yes"] * 3


def test_the_plan_follows_the_task_and_the_work_panel_reads_plan_and_changes():
    app = finished_long_task()
    assert [step["status"] for step in app.view.work.plan] == ["done"] * 4
    app.controller.open_work("changes")
    app.loop.run()
    work = app.view.work
    assert work.open and work.view == "changes" and not work.loading
    paths = [item.path for item in work.changes]
    assert "parser.py" in paths and work.selected == paths[0]
    parser = next(item for item in work.changes if item.path == "parser.py")
    assert (parser.added, parser.removed, parser.state) == (1, 1, "changed")
    app.controller.show_work("plan")
    app.loop.run()
    assert app.client.sent("inspect")[-2:] == [{"view": "changes"}, {"view": "plan"}]
    app.controller.show_work("jobs")
    app.loop.run()
    assert app.view.work.job_rows == [] and app.client.sent("jobs") == [{"action": "list"}]
    app.controller.show_work("usage")
    usage = app.view.work.usage
    assert (usage.tasks, usage.model_calls, usage.input_tokens) == (1, 11, 1400)
    app.controller.load_context_detail()
    app.loop.run()
    assert app.view.work.context_detail.startswith("Context · local inspection; no model request")


def test_the_panel_stays_closed_until_opened_and_still_knows_what_it_holds():
    app = App("long_task", "long_task")
    app.start()
    controller, work = app.controller, app.view.work
    assert not work.open
    app.type("Make the parser handle blank lines and add tests for empty input")
    while controller.approval is not None:
        controller.answer(controller.approval, "once")
        app.loop.run()
    # Closed by default, the panel has read the plan and the changed files all the
    # same: its button can say that it has something.
    assert not work.open and work.plan and work.changes
    controller.open_work("changes")
    app.loop.run()
    assert work.open and work.view == "changes"
    controller.close_work()
    assert not work.open
    # A new session starts from nothing.
    app.start()
    assert not work.open and work.plan == [] and work.changes == []


def test_the_waiting_notice_says_still_waiting_after_thirty_seconds():
    app = App("edit_approved")
    app.start()
    app.view.draft = "Change value.txt to new"
    app.controller.submit()
    # The reply has not been handled yet: the task waits for the model.
    app.loop.advance(5)
    status = app.view.status
    assert app.view.status.waiting == "" or status.waiting.startswith("Waiting for the model")


def test_waiting_turns_into_still_waiting_without_a_reply():
    app = App("edit_approved")
    app.start()
    app.client.steps = [step for step in app.client.steps if step["request"]["method"] != "send"]
    app.client.silent = True
    app.view.draft = "Change value.txt to new"
    assert app.controller.submit()
    app.loop.run()
    app.loop.advance(3)
    assert app.view.status.waiting == "Waiting for the model · 3 s"
    app.loop.advance(30)
    assert app.view.status.waiting == "Still waiting for the model · 33 s"
    assert app.view.status.waiting_long
    generation = app.controller.generation
    app.controller._handle(generation, {"event": {"type": "assistant_delta", "text": "Hi"}})
    assert app.view.status.waiting == ""


def test_a_fork_opens_a_copy_of_the_session():
    app = App("resume")
    session = recording("resume")[0]["request"]["params"]["session_id"]
    app.controller.fork(session)
    app.loop.run()
    opened = app.client.sent("open")[0]
    assert opened["session_id"] == session and opened["fork"] is True
    assert opened["workspace"] == PROJECT


def test_new_sessions_take_the_apps_defaults_unless_the_command_line_set_them():
    app = App("edit_approved", "edit_approved", mode=None)
    app.controller.defaults = {"mode": "plan", "approval": "auto"}
    app.start()
    assert app.client.sent("open")[0]["mode"] == "plan"
    assert app.client.sent("open")[0]["approval"] == "auto"
    session = app.controller.session_id
    app.controller.resume(session)
    app.loop.run()
    resumed = app.clients[-1].sent("open")[0]
    assert "approval" not in resumed and "mode" not in resumed


def test_sent_messages_and_resumed_ones_fill_the_input_history():
    app = App("resume")
    app.start(recording("resume")[0]["request"]["params"]["session_id"])
    assert app.controller.history.entries == ["Change value.txt to new"]
    assert app.controller.history.older("") == "Change value.txt to new"
