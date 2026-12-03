"""The app's controller against recorded protocol conversations, without a window.

Each test replays a conversation recorded from the real ``gearfifth.server`` (see
``app_record.py``) through ``ReplayClient`` and checks what the window would show
and what the app sends back.
"""

from pathlib import Path
from types import SimpleNamespace

import pytest
from app_replay import PROJECT, Loop, ReplayClient, recording

from gearfifth.app.controller import STARTUP_SECONDS, AppController
from gearfifth.app.view_model import (
    ApprovalCard,
    AssistantMessage,
    CommandResult,
    Notice,
    Problem,
    StepGroup,
    ToolStep,
    UserMessage,
    ViewModel,
    Welcome,
)

OPTIONS = {
    "workspace": Path(PROJECT),
    "session_id": None,
    "mode": "build",
    "provider": "openai-compatible",
    "model": "offline-fixture",
    "endpoint": "http://127.0.0.1:8000/v1",
}


class App:
    """A controller, its view model, the hand-run loop and the clients it started."""

    def __init__(self, *recordings, sessions=None, **options):
        self.loop = Loop()
        self.view = ViewModel()
        self.recordings = list(recordings)
        self.clients: list[ReplayClient] = []
        self.loaded = []

        def start_client(receive):
            if self.recordings:
                name = self.recordings.pop(0)
                # A recording's name, or its steps changed by the test.
                steps = recording(name) if isinstance(name, str) else name
                client = ReplayClient(receive, steps)
            else:
                client = ReplayClient(receive, [], silent=True)
            self.clients.append(client)
            return client

        def load_sessions(workspace, done):
            self.loaded.append(workspace)
            done(sessions or [], "")

        self.controller = AppController(
            self.view,
            SimpleNamespace(**{**OPTIONS, **options}),
            start_client=start_client,
            post=self.loop.post,
            schedule=self.loop.schedule,
            load_sessions=load_sessions,
            clock=self.loop.clock,
        )
        # The recordings name this folder; it does not exist here.
        self.controller.workspace = Path(PROJECT)

    @property
    def client(self) -> ReplayClient:
        return self.clients[-1]

    def start(self, session_id=None):
        self.controller.connect(session_id)
        self.loop.run()

    def type(self, text):
        self.view.draft = text
        taken = self.controller.submit()
        self.loop.run()
        return taken

    def items(self, kind):
        if kind == "tool":
            return self.view.steps()
        if kind == "approval":
            return [
                card
                for item in self.view.items
                if isinstance(item, StepGroup)
                for card in item.questions
            ]
        return [item for item in self.view.items if item.kind == kind]


def test_a_new_session_opens_with_the_launch_settings_and_shows_the_empty_start():
    app = App("edit_approved")
    app.start()
    opened = app.client.sent("open")[0]
    assert opened == {
        "workspace": PROJECT,
        "mode": "build",
        "provider": "openai-compatible",
        "model": "offline-fixture",
        "endpoint": "http://127.0.0.1:8000/v1",
    }
    assert app.client.methods() == ["open", "history", "command"]
    assert app.client.sent("command") == [{"text": "/mode"}]
    assert [item.kind for item in app.view.items] == ["welcome"]
    status, controls = app.view.status, app.view.controls
    assert (status.mode, status.model, status.approval) == ("build", "offline-fixture", "ask")
    assert status.context == "context: none yet" and status.activity == "Ready"
    assert controls.modes == ["plan", "build", "tdd"]
    assert controls.ready and controls.can_send and controls.can_switch
    assert app.loaded == [Path(PROJECT), Path(PROJECT)]


def opening_with(name, **fields):
    """The recording ``name`` with ``fields`` added to the open reply."""
    steps = recording(name)
    (reply,) = [packet for packet in steps[0]["packets"] if "result" in packet]
    reply["result"].update(fields)
    return steps


def test_a_new_session_shows_its_opening_lines_on_the_start_screen():
    notice = "From this project: AGENTS.md, text for the model that grants no permission"
    warning = "Project configuration was ignored because this folder is not trusted"
    app = App(opening_with("edit_approved", notices=[notice], warnings=[warning]))
    app.start()
    (welcome,) = app.view.items
    assert isinstance(welcome, Welcome)
    assert welcome.notes == [
        {"text": notice, "tone": "quiet"},
        {"text": warning, "tone": "warning"},
    ]


def test_a_resumed_conversation_is_followed_by_its_opening_lines():
    notice = "From this project: AGENTS.md, text for the model that grants no permission"
    steps = opening_with("resume", notices=[notice], warnings=["A warning"])
    app = App(steps)
    app.start(steps[0]["request"]["params"]["session_id"])
    assert [item.kind for item in app.view.items] == [
        "user",
        "steps",
        "assistant",
        "notice",
        "notice",
    ]
    assert [(item.text, item.tone) for item in app.view.items[-2:]] == [
        (notice, "info"),
        ("A warning", "warning"),
    ]


def test_a_task_streams_shows_steps_asks_once_and_sends_only_the_chosen_answer():
    app = App("edit_approved")
    app.start()
    assert app.type("Change value.txt to new")
    assert app.view.draft == ""
    assert not isinstance(app.view.items[0], Welcome)
    user, group = app.view.items
    # The question joins the turn's timeline, after the step before it.
    assert isinstance(group, StepGroup) and len(group.steps) == 1
    read, card = group.entries
    # Folded to one quiet line from the start; the open question shows anyway.
    assert card.group == group.id and group.folded and group.state() == "waiting"
    assert isinstance(user, UserMessage) and user.text == "Change value.txt to new"
    assert isinstance(read, ToolStep) and (read.line, read.state) == ("Read value.txt", "done")
    assert isinstance(card, ApprovalCard) and card.state == "open"
    assert card.title == "Gear Fifth wants to change a file"
    assert card.session_covers.startswith("For this session allows this exact action again")
    assert card.line == "Edit value.txt (+1 −1)" and card.change
    assert card.summary.endswith("@@ -1 +1 @@\n-old\n+new\n")
    assert card.overview == ["Tool: edit · Effects: write", "modify: value.txt"]
    assert card.facts == [("File", "value.txt"), ("Effect", "Changes files")]
    assert (card.label, card.label_tone) == ("", "")
    assert card.scopes == ["once", "session"]
    assert '"path": "/work/project/value.txt"' in card.details
    controls = app.view.controls
    assert controls.question_open and not controls.can_send and controls.task_running
    assert app.view.status.activity == "Waiting for your answer"
    # Sending is refused while the question is open; the draft stays.
    app.view.draft = "also this"
    assert not app.controller.submit() and app.view.draft == "also this"
    assert app.controller.answer(card, "once")
    app.loop.run()
    approve = app.client.sent("approve")
    assert approve == [
        {"request_id": card.request_id, "response": {"decision": "approve", "scope": "once"}}
    ]
    assert card.state == "answered" and card.answer == "→ Yes"
    # A second answer to the same question is never sent.
    assert not app.controller.answer(card, "deny")
    assert len(app.client.sent("approve")) == 1
    edit = app.view.items[1].steps[1]
    assert isinstance(edit, ToolStep) and edit.line == "Edit value.txt (+1 −1)"
    assert edit.sentence == ("Edited", "value.txt (+1 −1)", False, "")
    assert edit.state == "done" and edit.seq == 13 and edit.output == "Updated value.txt"
    answers = app.items("assistant")
    assert len(answers) == 1 and not answers[0].streaming
    assert answers[0].text.startswith("## Changed\n\nThe file `value.txt` now holds **new**.")
    assert answers[0].text.endswith("- no commands ran\n")
    outcome = app.view.items[-1]
    assert isinstance(outcome, Notice) and outcome.tone == "outcome"
    assert outcome.text == "done · 1 file edited +1 −1 · 1.3k tokens"
    assert outcome.state == "done" and outcome.parts == [
        "done",
        "1 file edited +1 −1",
        "1.3k tokens",
    ]
    # The turn is over: its timeline folds into one line that opens again.
    assert group.done and group.folded and group.summary() == "Read 1 file and edited 1 file"
    app.view.toggle_fold(group)
    assert not group.folded
    app.view.toggle_fold(group)
    assert app.view.session_state == "done"
    assert app.view.status.context == "1.3k tokens"
    assert not app.view.controls.task_running and app.view.status.activity == "Ready"
    assert app.client.surprises() == []


def test_streamed_deltas_build_one_answer_and_the_saved_message_does_not_repeat_it():
    app = App("edit_approved")
    app.start()
    app.type("Change value.txt to new")
    app.controller.answer(app.controller.approval, "once")
    deltas = [
        packet["event"]["text"]
        for step in recording("edit_approved")
        for packet in step["packets"]
        if packet.get("event", {}).get("type") == "assistant_delta"
    ]
    assert len(deltas) == 6
    seen = []
    app.view.listen(
        lambda name, item: (
            seen.append(item.text)
            if name == "changed" and isinstance(item, AssistantMessage)
            else None
        )
    )
    app.loop.run()
    assert seen[0] == deltas[0] and seen[5] == "".join(deltas)
    assert app.items("assistant")[0].text == "".join(deltas)


def test_answers_offer_only_what_the_request_offers_and_deny_is_sent_as_deny():
    app = App("edit_approved")
    app.start()
    app.type("Change value.txt to new")
    card = app.controller.approval
    card.scopes = ["once"]
    assert not app.controller.answer(card, "session")
    assert app.client.sent("approve") == []
    other = ApprovalCard(request_id="approval-other", state="open", scopes=["once"])
    assert not app.controller.answer(other, "once")
    assert app.controller.answer(card, "deny")
    assert app.client.sent("approve")[0]["response"] == {"decision": "deny", "scope": "once"}


def test_slash_commands_go_to_the_terminal_parser_and_a_key_after_connect_is_never_sent():
    app = App("edit_approved")
    app.start()
    assert app.type("/connect")
    result = app.items("command")[-1]
    assert isinstance(result, CommandResult)
    assert "run gearfifth connect in a terminal" in result.text
    sent_before = list(app.client.requests)
    assert app.type("/connect openrouter sk-made-up-0000000000")
    assert app.client.requests == sent_before
    assert app.view.draft == ""
    notice = app.view.items[-1]
    assert notice.tone == "error" and "sk-made-up" not in notice.text
    assert notice.text.startswith("A key is never given after /connect: type /connect openrouter")
    assert all("sk-made-up" not in getattr(item, "text", "") for item in app.view.items)


def test_a_multiline_message_that_starts_with_a_slash_is_a_task():
    app = App("edit_approved")
    app.start()
    app.view.draft = "/not a command\nbut a task"
    app.controller.submit()
    assert app.client.sent("send") == [{"text": "/not a command\nbut a task"}]


def test_a_correction_while_the_task_runs_is_a_steer_and_a_command_is_refused():
    app = App("edit_approved")
    app.start()
    app.type("Change value.txt to new")
    app.controller.answer(app.controller.approval, "once")
    # Hold the task open: forget the recorded reply to send.
    app.loop.queue.clear()
    assert app.view.controls.send_label == "Update task"
    app.view.draft = "/help"
    assert not app.controller.submit() and app.view.draft == "/help"
    app.view.draft = "Only change that file"
    assert app.controller.submit()
    assert app.client.sent("steer") == [{"text": "Only change that file"}]
    assert app.items("user")[-1].update


def test_the_runtime_stopping_mid_task_keeps_the_draft_and_offers_to_start_again():
    app = App("runtime_stopped", "resume_unknown")
    app.start()
    app.type("Run the slow check")
    card = app.controller.approval
    assert card.line == "Run: sleep 5" and card.title == "Gear Fifth wants to run a command"
    app.view.draft = "my next idea"
    app.controller.answer(card, "once")
    app.loop.run()
    problem = app.view.items[-1]
    assert isinstance(problem, Problem) and problem.actions == ["restart"]
    assert problem.title == "The connection to Gear Fifth closed"
    assert "Your message is back in the box" in problem.text
    # Nothing typed is lost: the draft keeps its text and gets the sent message back.
    assert app.view.draft == "my next idea\n\nRun the slow check"
    step = app.items("tool")[-1]
    assert step.line == "Run: sleep 5" and step.state == "unknown"
    assert not app.view.controls.ready and app.view.status.activity == "Not connected"
    session = app.controller.session_id
    app.controller.restart()
    app.loop.run()
    reopened = app.clients[-1].sent("open")[0]
    assert reopened == {
        "workspace": PROJECT,
        "provider": "openai-compatible",
        "model": "offline-fixture",
        "endpoint": "http://127.0.0.1:8000/v1",
        "session_id": session,
    }
    assert app.view.draft == "my next idea\n\nRun the slow check"
    texts = [getattr(item, "text", "") for item in app.view.items]
    assert "Run the slow check" in texts
    assert "Action outcome unknown; not run again: Run: sleep 5" in texts
    assert app.clients[-1].sent("acknowledge") == [{"uncertain": ["call_0"]}]
    # Nothing is sent again by itself.
    assert app.clients[-1].sent("send") == []


def test_a_runtime_that_cannot_open_shows_why_and_can_start_again():
    app = App("no_model", "edit_approved")
    app.view.draft = "kept"
    app.start()
    problem = app.view.items[-1]
    assert isinstance(problem, Problem)
    assert problem.title == "Gear Fifth could not open this folder"
    assert problem.text.startswith("No model is set. Run: gearfifth connect")
    assert app.view.draft == "kept" and not app.view.controls.can_send
    app.controller.restart()
    app.loop.run()
    assert app.view.controls.ready and app.view.draft == "kept"


def test_resume_restores_the_conversation_the_session_settings_and_unknown_context():
    app = App("resume")
    session = recording("resume")[0]["request"]["params"]["session_id"]
    app.start(session)
    assert app.client.sent("open")[0] == {
        "workspace": PROJECT,
        "provider": "openai-compatible",
        "model": "offline-fixture",
        "endpoint": "http://127.0.0.1:8000/v1",
        "session_id": session,
    }
    kinds = [item.kind for item in app.view.items]
    assert kinds == ["user", "steps", "assistant"]
    assert len(app.view.items[1].steps) == 2
    status = app.view.status
    assert (status.mode, status.model, status.context) == (
        "plan",
        "other-model",
        "context: unknown",
    )
    assert app.view.current_session == session
    assert app.client.surprises() == []


def test_resumed_steps_are_named_from_their_saved_records_one_at_a_time():
    app = App("resume")
    app.start(recording("resume")[0]["request"]["params"]["session_id"])
    read, edit = app.items("tool")
    details = [params for params in app.client.sent("inspect") if params["view"] == "details"]
    assert details == [
        {"view": "details", "event_seq": 6},
        {"view": "details", "event_seq": 13},
    ]
    assert (read.line, read.tool, read.output) == (
        "Read value.txt",
        "read",
        "value.txt (1 lines)\n1: old\n",
    )
    assert edit.line == "Edit value.txt (+1 −1)" and edit.summary.endswith("-old\n+new\n")
    assert not read.loading and not edit.loading


def test_a_long_recorded_output_pages_on_request_and_its_text_is_made_safe():
    app = App("resume")
    app.start(recording("resume")[0]["request"]["params"]["session_id"])
    step = app.items("tool")[0]
    step.next_offset = 27
    app.client.steps.append(
        {
            "request": {"method": "inspect", "params": {"event_seq": 6, "offset": 27}},
            "used": False,
            "packets": [
                {
                    "id": "$self",
                    "result": {
                        "view": "details",
                        "data": {
                            "record": {"event_seq": 6, "tool": "read", "status": "success"},
                            "text": "more\x07\u202e",
                            "offset": 27,
                            "next_offset": None,
                        },
                    },
                }
            ],
        }
    )
    app.controller.load_details(step, next_page=True)
    app.loop.run()
    assert app.client.sent("inspect")[-1] == {"view": "details", "event_seq": 6, "offset": 27}
    assert step.output == "value.txt (1 lines)\n1: old\nmore\\x07\\u{202e}"
    assert step.next_offset is None


def test_models_are_listed_from_the_runtime_and_switched_through_the_terminal_command():
    app = App("edit_approved")
    app.start()
    app.type("Change value.txt to new")
    app.controller.answer(app.controller.approval, "once")
    app.loop.run()
    app.controller.open_models()
    assert app.view.models.open and app.view.models.loading
    assert app.client.sent("models") == [{"watch": True}]
    app.loop.run()
    menu = app.view.models.menu
    rows = [(row["reference"], row["in_use"]) for group in menu["groups"] for row in group["rows"]]
    assert rows == [("offline-fixture", True), ("other-model", False)]
    assert not app.view.models.loading and not app.view.models.failed
    count = len(app.client.requests)
    app.controller.choose_model("offline-fixture", in_use=True)
    assert len(app.client.requests) == count
    assert app.view.items[-1].text == "Model unchanged: offline-fixture."
    app.controller.open_models()
    app.loop.run()
    app.controller.choose_model("other-model")
    app.loop.run()
    assert {"text": "/model other-model"} in app.client.sent("command")
    assert app.view.status.model == "other-model" and not app.view.models.open
    assert any(
        getattr(item, "text", "").startswith("Switched to openai-compatible/other-model.")
        for item in app.view.items
    )


def test_a_list_that_cannot_be_read_says_so_in_plain_words_and_closing_it_cancels():
    app = App("edit_approved")
    app.start()
    app.client.steps = [step for step in app.client.steps if step["request"]["method"] != "models"]
    app.controller.open_models()
    app.loop.run()
    assert app.view.models.failed and app.view.models.message.endswith(".")
    app.controller.close_models()
    assert not app.view.models.open


def test_the_list_follows_the_runtime_as_servers_answer():
    app = App("edit_approved")
    app.start()
    app.client.silent = True
    app.client.steps = [step for step in app.client.steps if step["request"]["method"] != "models"]
    app.controller.open_models()
    app.loop.run()
    menu = {
        "groups": [
            {
                "name": "local",
                "state": "asking",
                "rows": [{"reference": "local/a", "in_use": True}],
            },
            {"name": "office", "state": "failed", "tone": "warning", "line": "office: no answer"},
        ],
        "filling": True,
    }
    app.client.receive({"event": {"type": "model_menu", "menu": menu}})
    app.loop.run()
    assert app.view.models.loading and app.view.models.menu["groups"][1]["state"] == "failed"
    app.client.receive({"event": {"type": "model_menu", "menu": {**menu, "filling": False}}})
    app.loop.run()
    assert not app.view.models.loading
    app.controller.close_models()
    assert app.client.sent("cancel")


def test_shift_tab_switches_between_ask_and_auto_and_never_turns_on_sandbox():
    import re

    from gearfifth import terminal
    from gearfifth.app import controller

    # One key that steps through the permissions must not reach Sandbox: from Auto it
    # goes back to Ask, as in the terminal, the window's menu and the page.
    expected = {"ask": "auto", "auto": "ask", "sandbox": "ask"}
    assert controller.NEXT_APPROVAL == terminal.NEXT_APPROVAL == expected
    page = (Path(controller.__file__).parent / "web" / "app.js").read_text()
    found = re.search(r"const NEXT_APPROVAL = \{([^}]*)\}", page).group(1)
    assert dict(re.findall(r"(\w+): \"(\w+)\"", found)) == expected


def test_ask_auto_and_sandbox_switch_with_the_terminal_commands_and_say_what_each_means():
    app = App("edit_approved")
    app.start()
    app.type("Change value.txt to new")
    app.controller.answer(app.controller.approval, "once")
    app.loop.run()
    app.controller.open_models()
    app.loop.run()
    app.controller.choose_model("other-model")
    app.loop.run()
    app.controller.set_approval("auto")
    app.loop.run()
    assert app.view.status.approval == "auto"
    assert app.view.items[-1].text.startswith("Auto: runs on this computer without asking")
    # Sandbox is chosen by name; from there Shift+Tab goes to Ask.
    app.controller.set_approval("sandbox")
    app.loop.run()
    assert app.view.status.approval == "sandbox"
    assert app.view.items[-1].text.startswith("Sandbox: runs without asking inside the")
    app.controller.cycle_approval()
    app.loop.run()
    assert app.view.status.approval == "ask"
    assert app.client.sent("command")[-3:] == [
        {"text": "/auto"},
        {"text": "/sandbox"},
        {"text": "/ask"},
    ]
    # A setting the page cannot name is not sent.
    app.controller.set_approval("always")
    assert app.client.sent("command")[-1] == {"text": "/ask"}


def test_modes_change_through_the_mode_method_and_tab_cycles_plan_build_tdd():
    app = App("edit_approved")
    app.start()
    app.controller.set_mode("plan")
    app.loop.run()
    assert app.client.sent("mode") == [{"mode": "plan"}]
    assert app.view.status.mode == "plan"
    app.controller.cycle_mode()
    assert app.client.sent("mode")[-1] == {"mode": "build"}


def test_switching_waits_while_a_task_runs():
    app = App("edit_approved")
    app.start()
    app.type("Change value.txt to new")
    count = len(app.client.requests)
    said = []
    app.view.listen(lambda name, item: said.append(item.text) if name == "notice" else None)
    app.controller.set_mode("plan")
    app.controller.set_approval("auto")
    app.controller.open_models()
    assert len(app.client.requests) == count
    assert said[0] == "The mode can change when the task ends."


def test_stop_cancels_the_task_and_stops_a_start_that_hangs():
    app = App("edit_approved")
    app.start()
    app.type("Change value.txt to new")
    app.controller.stop()
    assert app.client.methods()[-1] == "cancel"
    hanging = App()
    hanging.controller.connect(None)
    hanging.controller.stop()
    assert isinstance(hanging.view.items[-1], Problem)
    assert hanging.view.items[-1].title == "Starting was stopped"


def test_a_start_that_takes_too_long_says_so():
    app = App()
    app.controller.connect(None)
    app.loop.run()
    app.loop.advance(STARTUP_SECONDS + 1)
    problem = app.view.items[-1]
    assert isinstance(problem, Problem) and "took longer than 30 s" in problem.text
    assert app.client.closed


def test_closing_asks_only_while_a_task_runs():
    app = App("edit_approved")
    app.start()
    assert not app.controller.needs_confirmation_to_close()
    app.type("Change value.txt to new")
    assert app.controller.needs_confirmation_to_close()
    app.controller.close()
    assert app.client.closed


def test_text_from_the_runtime_is_shown_escaped():
    app = App("edit_approved")
    app.start()
    generation = app.controller.generation
    app.controller._handle(
        generation,
        {"event": {"kind": {"type": "warning", "message": "bad‮ name\x1b]0;title\x07"}}},
    )
    app.controller._handle(generation, {"event": {"type": "assistant_delta", "text": "a⁦b"}})
    warning = app.items("notice")[-1]
    assert warning.text == "bad\\u{202e} name\\x1b]0;title\\x07"
    from gearfifth.app.markdown import parse, plain_text

    assert plain_text(parse(app.items("assistant")[-1].text)) == "a\\u{2066}b"


def test_a_tool_call_that_could_not_be_read_is_the_terminal_s_line():
    app = App("edit_approved")
    app.start()
    feedback = "Your tool call could not be read: write it as JSON."  # for the model
    kind = {"type": "tdd_progress", "message": feedback, "model_feedback": True}
    app.controller._handle(app.controller.generation, {"event": {"kind": kind}})
    app.controller._handle(
        app.controller.generation, {"event": {"kind": {**kind, "reason": "text_call"}}}
    )
    notes = [(notice.text, notice.tone) for notice in app.items("notice")[-2:]]
    assert notes == [
        (feedback, "muted"),
        (
            "Gear Fifth could not read the model's tool call; it told the model what was "
            "wrong and asked again.",
            "muted",
        ),
    ]


def test_a_failed_step_says_why_in_the_terminal_s_words():
    from gearfifth.tools.web import FROM_SERVER

    app = App("edit_approved")
    app.start()
    started = {"type": "tool_started", "call_id": "w1", "tool": "web_fetch", "summary": "Fetch"}
    app.controller._event(started)
    error = {"code": "io", "message": f"{FROM_SERVER}\nThe page was not found."}
    result = {"call_id": "w1", "status": "failed", "output": "", "error": error}
    app.controller._event({"type": "tool_finished", "result": result})
    step = next(step for step in app.items("tool") if step.call_id == "w1")
    assert step.note == "[web server reply] The page was not found (the model was told)"


SANDBOX_NOTE = (
    "The sandbox blocked a file write outside the project folder: /etc/hosts\n"
    "Run it in the terminal yourself, or allow the path in [sandbox] write_paths."
)


def test_a_failed_command_keeps_the_sandbox_s_note_apart_from_its_output():
    from gearfifth.app.webstate import step as step_data

    app = App("edit_approved")
    app.start()
    started = {
        "type": "tool_started",
        "call_id": "s1",
        "tool": "shell",
        "summary": "Run: cp a /etc",
    }
    app.controller._event(started)
    result = {
        "call_id": "s1",
        "status": "failed",
        "output": "cp: /etc/a: Operation not permitted\nexit 1",
        "error": {"code": "io", "message": "Command exited with status 1"},
        "exit_code": 1,
        "sandbox_note": SANDBOX_NOTE + "\x1b[31m",
    }
    app.controller._event({"type": "tool_finished", "result": result})
    step = next(step for step in app.items("tool") if step.call_id == "s1")
    # The terminal's lines (presentation.sandbox_lines), made safe; the output unchanged.
    assert step.sandbox == [
        "The sandbox blocked a file write outside the project folder: /etc/hosts",
        "Run it in the terminal yourself, or allow the path in [sandbox] write_paths.\\x1b[31m",
    ]
    assert step.output.endswith("exit 1") and "sandbox" not in step.output
    assert step_data(step)["sandbox"] == step.sandbox
    # Reading the recorded output later keeps the note.
    app.controller._details(step, {"data": {"text": "cp: /etc/a: Operation not permitted"}})
    assert step.sandbox and step_data(step)["sandbox"] == step.sandbox
    # A command without one has none.
    app.controller._event({**started, "call_id": "s2"})
    app.controller._event(
        {"type": "tool_finished", "result": {**result, "call_id": "s2", "sandbox_note": None}}
    )
    assert next(step for step in app.items("tool") if step.call_id == "s2").sandbox == []


def test_a_packet_from_an_earlier_runtime_is_ignored():
    app = App("edit_approved", "edit_approved")
    app.start()
    old = app.clients[0]
    app.controller.new()
    app.loop.run()
    before = len(app.view.items)
    old.receive({"event": {"kind": {"type": "warning", "message": "late"}}})
    app.loop.run()
    assert len(app.view.items) == before and old.closed


@pytest.mark.parametrize("folder", ["home", "root"])
def test_a_broad_folder_from_the_current_directory_is_not_opened(tmp_path, folder):
    home = tmp_path / "home"
    home.mkdir()
    app = App(workspace=None)
    app.controller.home = home
    app.controller.workspace = home if folder == "home" else Path("/")
    app.controller.options.workspace = None
    app.controller.start()
    assert app.clients == []
    problem = app.view.items[-1]
    assert problem.title == "Choose a project folder" and problem.actions == ["choose_folder"]


def test_the_window_keeps_the_newest_items_and_says_that_earlier_ones_are_saved():
    from gearfifth.app.view_model import MAX_ITEMS

    view = ViewModel()
    removed = []
    view.listen(lambda name, item: removed.append(item) if name == "removed" else None)
    for number in range(MAX_ITEMS + 25):
        view.add(Notice(text=f"line {number}"))
    assert len(view.items) == MAX_ITEMS + 1
    assert view.items[0].tone == "trim" and view.items[-1].text == f"line {MAX_ITEMS + 24}"
    assert view.items[1].text == "line 25" and len(removed) >= 25


def test_strict_mode_shows_both_questions_and_switches_with_the_runtimes_commands():
    app = App("edit_approved")
    app.start()
    app.controller._status_from({"strict": True})
    assert app.view.status.strict is True
    action = {"call": {"id": "c9", "name": "shell", "arguments": {"command": "rm -rf build"}}}
    classification = {"label": "destructive", "reason": "deletes files: rm -rf build"}
    app.controller._approval(
        {
            "id": "first",
            "action": {**action, "summary": "Run: rm -rf build", "effects": ["execute"]},
            "scopes": ["once"],
            "strict": True,
            "classification": classification,
            "notes": ["Cannot be undone: deletes files: rm -rf build"],
        }
    )
    first = app.controller.approval
    assert (first.label, first.label_tone, first.strict) == (
        "Cannot be undone: deletes files: rm -rf build",
        "warning",
        True,
    )
    assert first.notes == ["Strict: a second question follows your yes."]
    app.controller._approval(
        {
            "id": "second",
            "action": {**action, "summary": "Run: rm -rf build", "effects": ["execute"]},
            "scopes": ["once"],
            "confirm": True,
            "reason": "Are you sure? rm -rf build deletes files, and Gear Fifth cannot undo it.",
            "classification": classification,
            "notes": ["Are you sure? rm -rf build deletes files, and Gear Fifth cannot undo it."],
        }
    )
    second = app.controller.approval
    assert second.confirm and second.title == "Are you sure?" and second.notes == []
    app.controller.approval = None
    app.controller.set_strict(False)
    app.loop.run()
    app.controller.undo("list")
    app.loop.run()
    # /strict turns strict checks off as it turns them on.
    assert app.client.sent("command").count({"text": "/strict"}) >= 1
    assert {"text": "/normal"} not in app.client.sent("command")
    assert {"text": "/undo list"} in app.client.sent("command")


def test_a_call_the_model_wrote_as_text_shows_as_a_step_with_a_quiet_note():
    app = App("edit_approved")
    app.start()
    app.controller._event({"type": "assistant_delta", "text": '{"name": "read", "arguments": {}}'})
    assert app.items("assistant")
    app.controller._event(
        {
            "kind": {
                "type": "assistant_message",
                "content": [{"type": "tool_use", "id": "t1", "name": "read", "arguments": {}}],
            }
        }
    )
    assert app.items("assistant") == []
    app.controller._event(
        {
            "kind": {
                "type": "warning",
                "message": "The model wrote its tool call as text; Gear Fifth read it as a tool call,"
                " with the usual checks and approvals.",
            }
        }
    )
    assert app.items("notice")[-1].tone == "muted"


def test_a_message_sent_while_the_runtime_starts_goes_once_it_is_ready():
    app = App("edit_approved")
    app.controller.connect(None)
    # The runtime has not answered yet: the box says it is starting.
    assert app.view.controls.starting and not app.view.controls.ready
    assert "once Gear Fifth is ready" in app.view.controls.placeholder
    app.view.draft = "Change value.txt to new"
    assert app.controller.submit() is False
    assert app.view.controls.queued and app.view.draft == "Change value.txt to new"
    assert app.items("user") == []
    app.loop.run()
    assert not app.view.controls.starting and not app.view.controls.queued
    assert [item.text for item in app.items("user")] == ["Change value.txt to new"]
    assert app.client.sent("send") == [{"text": "Change value.txt to new"}]
    assert app.view.draft == ""


def test_a_correction_goes_below_the_answer_which_keeps_streaming_whole():
    app = App("edit_approved")
    app.start()
    app.client.silent = True
    app.type("Explain the parser")  # not in the recording: the task stays open
    feed = app.client.receive

    def delta(text):
        feed({"event": {"kind": {"type": "assistant_delta", "text": text}}})
        app.loop.run()

    delta("The parser drops blank lines ")
    app.type("Make it shorter")
    assert app.client.sent("steer") == [{"text": "Make it shorter"}]
    delta("before it splits words.")
    answers = app.items("assistant")
    assert [item.text for item in answers] == [
        "The parser drops blank lines before it splits words."
    ]
    kinds = [item.kind for item in app.view.items]
    assert kinds[-2:] == ["assistant", "user"] and app.view.items[-1].update


def test_switching_sessions_forgets_the_running_state_of_the_one_left():
    app = App("edit_approved", "resume")
    app.start()
    app.client.silent = True
    app.type("Explain the parser")
    assert app.view.session_state == "running"
    app.controller.connect(recording("resume")[0]["request"]["params"]["session_id"])
    assert app.view.session_state == ""
