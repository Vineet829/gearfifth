"""What passes between the app's page and Python, without Qt: the intents the page
may send, the data it is given, and the gate's rule for presses it reports."""

import json

from gearfifth.app.gate import AnswerGate, InputTracker
from gearfifth.app.settings import AppSettings, motion_allowed, system_reduces_motion
from gearfifth.app.text import approval_facts, review_label, step_sentence
from gearfifth.app.view_model import (
    ApprovalCard,
    AssistantMessage,
    StepGroup,
    ToolStep,
    ViewModel,
    job_rows,
)
from gearfifth.app.webstate import INTENTS, item_data, link_allowed, parse_intent, snapshot


def intent(**fields):
    return parse_intent(json.dumps(fields))


def test_every_intent_kind_is_taken_with_its_fields():
    examples = {
        "send": {"text": "hello"},
        "draft": {"text": ""},
        "answer": {"id": 3, "choice": "once", "by": "key", "key": "y"},
        "seen": {"id": 3, "visible": True},
        "mode": {"mode": "plan"},
        "approval": {"mode": "sandbox"},
        "model": {"name": "vllm/coder", "in_use": False},
        "fold": {"id": 4},
        "details": {"id": 5, "next": True},
        "link": {"href": "https://example.com"},
        "copy": {"text": "x"},
        "older": {"text": ""},
        "clear_draft": {"text": "a draft"},
        "open_session": {"id": "20261121T1608"},
        "work": {"view": "plan"},
        "setting": {"name": "appearance", "text": "dark"},
        "setting_on": {"name": "default_strict", "on": True},
        "sidebar": {"open": False},
        "change": {"path": "parser.py"},
        "job_output": {"id": "job-123456789abc", "stream": "stderr", "next": True},
        "job_stop": {"id": "job-123456789abc"},
        "fork": {"id": "20261121T1608"},
        "strict": {"on": True},
        "undo": {"list": False},
        "open_file": {"path": "parser.py", "reveal": True},
        "edit": {"action": "paste"},
        "work_width": {"width": 520},
        "docs": {"answer": "yes"},
        "zoom": {"to": "in"},
    }
    for kind in INTENTS:
        taken = intent(type=kind, **examples.get(kind, {}))
        assert taken is not None and taken.kind == kind, kind


def test_activity_opens_background_commands_without_restoring_a_jobs_tab():
    assert AppSettings(work_view="jobs").clean().work_view == "activity"
    job = "job-123456789abc"
    assert intent(type="work", view="jobs", job=job).fields["job"] == job
    assert intent(type="work", view="changes", job=job) is None
    assert intent(type="work", view="jobs", job="invalid") is None


def test_anything_else_from_the_page_is_refused():
    refused = [
        "not json",
        json.dumps(["send", "hello"]),
        json.dumps({"text": "no type"}),
        json.dumps({"type": "shell", "command": "rm -rf /"}),
        json.dumps({"type": "send"}),  # a field is missing
        json.dumps({"type": "send", "text": "x", "extra": 1}),  # an unknown field
        json.dumps({"type": "send", "text": 5}),
        json.dumps({"type": "fold", "id": True}),  # a bool is not a number here
        json.dumps({"type": "approval", "mode": 1}),
        json.dumps({"type": "approval", "mode": "always"}),
        json.dumps({"type": "auto", "on": True}),  # replaced by approval
        json.dumps({"type": "answer", "id": 1, "choice": "always", "by": "key", "key": "y"}),
        json.dumps({"type": "answer", "id": 1, "choice": "once", "by": "script"}),
        json.dumps({"type": "answer", "id": 1, "choice": "once", "by": "key", "key": "x"}),
        json.dumps({"type": "answer", "id": 1, "choice": "once", "by": "key"}),
        json.dumps({"type": "work", "view": "secrets"}),
        json.dumps({"type": "link", "href": "   "}),
        json.dumps({"type": "send", "text": "x" * 200_001}),
        json.dumps({"type": "setting", "name": "appearance", "text": "purple"}),
        json.dumps({"type": "setting", "name": "home", "text": "/"}),
        json.dumps({"type": "setting_on", "name": "sidebar_open", "on": True}),
        json.dumps({"type": "zoom", "to": "sideways"}),
        json.dumps({"type": "zoom", "to": 150}),
        json.dumps({"type": "setting", "name": "zoom", "text": "150"}),
    ]
    for text in refused:
        assert parse_intent(text) is None, text
    assert parse_intent("x" * 5_000_000) is None
    assert intent(type="answer", id=1, choice="deny", by="mouse").fields["by"] == "mouse"


def test_only_web_and_mail_addresses_open():
    for href in ("https://example.com/a", "http://x.test", "mailto:someone@example.com"):
        assert link_allowed(href)
    for href in (
        "javascript:alert(1)",
        "file:///etc/hosts",
        "data:text/html,hi",
        "gearfifth-app://app/index.html",
        "/relative",
        "example.com",
        "vbscript:x",
    ):
        assert not link_allowed(href), href


def test_an_answer_travels_as_text_and_parsed_blocks_never_as_markup():
    text = (
        "## Head\n\n<img src=x onerror=alert(1)> **bold** and `code` "
        "[web](https://example.com)\n\n| A | B |\n| --- | --- |\n| x | 1.5 |\n| y | 20 |\n\n"
        "```python\nprint('<b>')\n```\n"
    )
    data = item_data(AssistantMessage(text=text, streaming=True))
    assert data["kind"] == "assistant" and data["streaming"] and data["text"] == text
    kinds = [block["kind"] for block in data["blocks"]]
    assert kinds == ["heading", "paragraph", "table", "code"]
    paragraph = data["blocks"][1]["spans"]
    assert paragraph[0]["text"].startswith("<img src=x")  # a string, shown as text
    assert {"text": "bold", "bold": True} in paragraph
    assert any(span.get("href") == "https://example.com" for span in paragraph)
    table = data["blocks"][2]
    assert table["numeric"] == [False, True]
    code = data["blocks"][3]
    assert code["language"] == "python" and code["text"] == "print('<b>')"
    assert all(isinstance(text, str) for line in code["lines"] for text, _role in line)


def test_a_turns_work_is_one_folded_line_with_its_steps_inside():
    view = ViewModel()
    read = ToolStep(tool="read", line="Read parser.py", state="done", started_ms=0, ended_ms=40)
    view.add(read)
    card = ApprovalCard(title="Gear Fifth wants to change a file", line="Edit parser.py (+1 −1)")
    view.add(card)
    (group,) = view.items
    assert isinstance(group, StepGroup) and group.folded and group.state() == "waiting"
    data = item_data(group, {card.id: {"ready": False, "early": True}})
    assert data["title"] == "Waiting for your answer" and data["folded"]
    step, question = data["entries"]
    assert (step["verb"], step["subject"], step["code"]) == ("Read", "parser.py", False)
    assert question["kind"] == "approval" and question["early"] and not question["ready"]
    card.state = "answered"
    view.finish_turn()
    assert item_data(group)["title"] == "Worked for less than a second"
    full = snapshot(view, version="0.3.0")
    assert full["type"] == "state" and full["items"][0]["id"] == group.id
    assert full["version"] == "0.3.0"


def test_ctrl_o_shows_every_task_s_steps_with_their_output_until_pressed_again():
    # As the terminal's Ctrl-O: a mode for every task, the ones to come included.
    view = ViewModel()
    view.add(ToolStep(tool="read", line="Read a.py", state="done"))
    view.finish_turn()
    (first,) = view.items
    assert first.folded and not item_data(first)["outputs_open"]
    assert view.toggle_steps() is True
    assert not first.folded and item_data(first)["outputs_open"]
    view.add(AssistantMessage(text="Done."))
    view.add(ToolStep(tool="shell", line="Run: ls", state="done"))
    second = view.items[-1]
    assert second is not first and not second.folded and second.outputs_open
    view.finish_turn()
    assert not second.folded
    assert view.toggle_steps() is False
    assert all(group.folded and not group.outputs_open for group in (first, second))
    view.add(ToolStep(tool="read", line="Read b.py", state="done"))
    assert view.items[-1].folded and not view.items[-1].outputs_open
    assert intent(type="steps") is not None


def test_plain_sentences_for_steps_and_quiet_facts_for_questions():
    # The words of the terminal's conversation and the Activity panel (step_words).
    assert step_sentence("shell", "Run: ls", {"command": "ls -1 tests"}, "running") == (
        "Running",
        "ls -1 tests",
        True,
        "",
    )
    assert step_sentence("grep", "Grep .", {"pattern": "def parse", "path": "src"}, "done") == (
        "Searched",
        '"def parse" in src',
        False,
        "",
    )
    server = {"command": "python3 dev_server.py"}
    assert step_sentence("background", "Run: python3 dev_server.py", server, "done") == (
        "Started in background:",
        "python3 dev_server.py",
        True,
        "",
    )
    subagent = {"description": "Find the callers of parse", "prompt": "Where?"}
    assert step_sentence("task", "Task", subagent, "done")[:2] == (
        "Ran a subagent:",
        "Find the callers of parse",
    )
    assert step_sentence("edit", "Edit a.py", {}, "not run")[0] == "Did not run"
    assert step_sentence("custom_tool", "thing", {}, "done") == (
        "Used",
        "custom tool: thing",
        False,
        "",
    )
    action = {
        "call": {"name": "shell", "arguments": {"command": "ls"}},
        "effects": ["execute"],
        "cwd": "/work/project",
        "targets": [],
    }
    from pathlib import Path

    assert approval_facts("shell", action, Path("/work/project")) == [
        ("In", "the project folder"),
        ("Effect", "Runs a program"),
    ]
    assert review_label({"label": {"text": "Cannot be undone", "tone": "warning"}}) == (
        "Cannot be undone",
        "warning",
    )
    assert review_label({"label": "Can be undone"}) == ("Can be undone", "ordinary")
    assert review_label({}) == ("", "")


def test_background_jobs_become_rows_with_their_state_and_times():
    record = {
        "id": "job-123456789abc",
        "command": "cd site\nnpm run \x1b[1mdev",
        "state": "running",
        "active": True,
        "exit_code": None,
        "created_ms": 1000,
        "started_ms": 1200,
        "stop_requested": True,
        "log_id": "cmd-123456789abc",
    }
    ended = {"id": "job-123456789abd", "state": "exited", "exit_code": 2, "ended_ms": 9000}
    long = {"id": "job-123456789abe", "command": "x" * 512, "stop_requested": True}
    first, second, third = job_rows([record, record, "not a record", {}, ended, long])
    assert first.command == "cd site\\nnpm run \\x1b[1mdev"  # one line, controls escaped
    assert first.text == "cd site\nnpm run \\x1b[1mdev"
    assert first.running and first.active and first.stopping and first.has_output
    assert (first.created_ms, first.started_ms, first.ended_ms) == (1000, 1200, None)
    assert (second.state, second.exit_code, second.ended_ms) == ("exited", 2, 9000)
    assert not second.running and not second.has_output
    assert third.state == "unknown" and not third.stopping and third.text.endswith("x…")
    assert job_rows(None) == job_rows("No background jobs.") == []


def test_motion_follows_the_setting_or_the_system():
    settings = AppSettings()
    assert motion_allowed(settings, lambda: True) is False
    settings.motion = "on"
    assert motion_allowed(settings, lambda: True) is True
    settings.motion = "off"
    assert motion_allowed(settings, lambda: False) is False

    class Done:
        returncode, stdout = 0, "1\n"

    assert system_reduces_motion("darwin", lambda *args, **kwargs: Done()) is True
    assert system_reduces_motion("win32", lambda *args, **kwargs: Done()) is False


def test_the_zoom_steps_as_a_browser_s_do_and_stays_put_at_either_end():
    from gearfifth.app.settings import ZOOM_STEPS, zoom_step

    assert ZOOM_STEPS == (67, 75, 80, 90, 100, 110, 125, 150, 175, 200)
    assert zoom_step(100, 1) == 110 and zoom_step(100, -1) == 90
    assert zoom_step(200, 1) == 200 and zoom_step(67, -1) == 67
    assert zoom_step(175, 0) == 100  # Actual Size
    up, percent = [], 67
    while zoom_step(percent, 1) != percent:
        percent = zoom_step(percent, 1)
        up.append(percent)
    assert up == list(ZOOM_STEPS[1:])
    # A value between the steps goes to the next step in that direction.
    assert zoom_step(130, 1) == 150 and zoom_step(130, -1) == 125


def test_the_zoom_is_kept_in_the_app_s_own_file_and_anything_odd_is_the_usual_size(tmp_path):
    from gearfifth.app.settings import load, save

    path = tmp_path / "app.json"
    assert AppSettings().zoom == 100
    settings = AppSettings()
    settings.zoom = 125
    assert save(path, settings)
    assert json.loads(path.read_text())["zoom"] == 125 and load(path).zoom == 125
    for odd in (130, "150", True, 0, 500, 1.5, None, [110]):
        path.write_text(json.dumps({"zoom": odd}))
        assert load(path).zoom == 100, odd


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


def test_a_press_the_page_reports_after_its_release_counts_only_if_it_began_late_enough():
    clock = Clock()
    tracker = InputTracker(clock)
    gate = AnswerGate(clock, tracker=tracker)
    gate.shown()
    # A click begun and ended before the card took answers does not count.
    tracker.down("mouse:1")
    clock.now += 0.1
    tracker.up("mouse:1")
    assert not gate.released_press("mouse:1") and gate.ignored
    clock.now += 0.7
    assert gate.ready()
    # The same old press, reported again later, still does not count.
    assert not gate.released_press("mouse:1")
    clock.now += 0.7
    tracker.down("mouse:1")
    clock.now += 0.05
    tracker.up("mouse:1")
    assert gate.released_press("mouse:1")


def test_a_key_held_from_before_the_card_never_counts_when_reported():
    clock = Clock()
    tracker = InputTracker(clock)
    gate = AnswerGate(clock, tracker=tracker)
    tracker.down("key:89")
    gate.shown()
    clock.now += 1.0
    tracker.down("key:89", repeat=True)
    assert not gate.released_press("key:89")
    tracker.up("key:89")
    tracker.down("key:89")
    assert gate.released_press("key:89")
    # A press that the page reports long after it happened is not taken.
    clock.now += 10
    assert not gate.released_press("key:89")


def test_a_question_says_what_this_action_can_do():
    from gearfifth.app.webstate import question

    edit = ApprovalCard(
        line="Edit parser.py (+1 −1)",
        facts=[("File", "parser.py"), ("Effect", "Changes files")],
        change=True,
    )
    assert question(edit)["facts"] == ["Changes 1 file"]
    write = ApprovalCard(
        line="Write tests/test_parser.py (+13 −0)",
        facts=[("New file", "tests/test_parser.py"), ("Effect", "Changes files")],
        change=True,
    )
    assert question(write)["facts"] == ["Creates 1 file"]
    command = ApprovalCard(
        tool="shell",
        summary="Run: ls",
        facts=[("In", "the project folder"), ("Effect", "Runs a program")],
    )
    data = question(command)
    assert data["facts"] == ["Runs a program in the project folder"]
    assert data["command"] == "ls" and data["command_kind"] == "Command"


def test_the_runtimes_checks_give_the_question_its_label_line():
    destructive = {
        "classification": {"label": "destructive", "reason": "deletes files: rm -rf build"}
    }
    assert review_label(destructive) == ("Cannot be undone: deletes files: rm -rf build", "warning")
    undoable = {
        "classification": {
            "label": "change",
            "reason": "deletes files that /undo can put back: rm notes.txt",
        }
    }
    assert review_label(undoable) == (
        "Can be put back with undo: deletes files: rm notes.txt",
        "undo",
    )
    unknown = {"classification": {"label": "unknown", "reason": "runs ./build.sh"}}
    assert review_label(unknown) == ("Could not be checked: runs ./build.sh", "ordinary")


def test_a_session_without_a_task_is_listed_only_while_open_under_its_first_message():
    from gearfifth.app.sessions import SessionRow
    from gearfifth.app.view_model import UserMessage
    from gearfifth.app.webstate import sessions_data

    view = ViewModel()
    view.sessions = [
        SessionRow("old-empty", "(no tasks yet)", "Yesterday", 0, 1),
        SessionRow("open", "(no tasks yet)", "now", 0, 3),
        SessionRow("done", "Fix the parser", "now", 2, 2),
    ]
    view.current_session = "open"
    rows = sessions_data(view)["rows"]
    assert [(row["id"], row["title"]) for row in rows] == [
        ("open", "New session"),
        ("done", "Fix the parser"),
    ]
    view.add(UserMessage(text="Explain how the session log is written\nand locked"))
    # As the runtime names a session: the first line of its first task.
    assert sessions_data(view)["rows"][0]["title"] == "Explain how the session log is written"


def test_the_open_session_is_listed_and_selected_before_the_folder_s_list_has_it():
    from gearfifth.app.sessions import SessionRow
    from gearfifth.app.view_model import UserMessage
    from gearfifth.app.webstate import sessions_data

    view = ViewModel()
    view.sessions = [SessionRow("older", "Fix the parser", "Yesterday", 2, 1_000)]
    view.current_session = "open"
    # Opened a moment ago: the list was read before the runtime saved it.
    data = sessions_data(view)
    assert data["current"] == "open"
    assert [(row["id"], row["title"]) for row in data["rows"]] == [
        ("open", "New session"),
        ("older", "Fix the parser"),
    ]
    assert data["rows"][0]["modified"] > 1_000  # newest: at the top of Today
    view.add(UserMessage(text="Make the parser handle blank lines\nplease"))
    assert sessions_data(view)["rows"][0]["title"] == "Make the parser handle blank lines"
    # The open session's title, for the top bar and the window: the same words.
    assert sessions_data(view)["title"] == "Make the parser handle blank lines"
    # Once the list has it, it is listed once, with the list's own facts.
    view.sessions.insert(
        0, SessionRow("open", "Make the parser handle blank lines", "now", 1, 5_000)
    )
    rows = sessions_data(view)["rows"]
    assert [row["id"] for row in rows] == ["open", "older"] and rows[0]["modified"] == 5_000
    # No open session (a folder that could not be opened): nothing is added.
    view.current_session = None
    assert [row["id"] for row in sessions_data(view)["rows"]] == ["open", "older"]


def test_a_file_put_back_is_not_called_too_large():
    from gearfifth.app.view_model import ChangedFile
    from gearfifth.app.webstate import diff_note

    restored = ChangedFile(path="parser.py", state="restored", diff="")
    assert diff_note(restored) == "Put back as it was before the task: no difference to show."
    cut = ChangedFile(path="big.txt", state="changed", diff="", truncated=True)
    assert diff_note(cut) == "This diff is too large to show here."
