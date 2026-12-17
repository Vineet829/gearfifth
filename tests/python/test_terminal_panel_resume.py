"""Open actual saved journals in the full-screen CLI and browse their task timelines."""

import os
import time

import pytest
from activity_fixtures import Recorder, at
from test_terminal_interactive import DRIVER, PtyClient
from test_terminal_panel import Controls, panel_for
from test_terminal_panel_screen import DOWN, F3, PANEL, click, quit_cleanly, row_of

from gearfifth.activity import ActivityModel
from gearfifth.session import Session
from gearfifth.terminal_panel import View, draw

FIRST = "20261101T100000Z-aaaaaaaa"
SECOND = "20261102T100000Z-bbbbbbbb"
WAIT_FOR_SESSIONS = """
import time
from pathlib import Path
while not Path("sessions-ready").exists():
    time.sleep(0.01)
"""


def save_session(client, identifier, tasks):
    directory = client.home / ".gearfifth/sessions"
    with Session(directory, identifier) as session:
        session.append(
            {
                "type": "session_started",
                "workspace": str(client.project.resolve()),
                "model": {"provider": "openai-compatible", "model": "terminal-test"},
                "mode": "plan",
                "approval": "always",
                "enforcement": {"kind": "host"},
                "limits": {},
                "instructions": [],
                "gearfifth_version": "0.3.0",
            }
        )
        for index, (title, path) in enumerate(tasks):
            call = {"id": f"r{index}", "name": "read", "arguments": {"path": path}}
            session.append({"type": "user_message", "text": title})
            session.append(
                {
                    "type": "assistant_message",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": call["id"],
                            "name": "read",
                            "input": call["arguments"],
                        }
                    ],
                    "stop": {"kind": "tool_use"},
                }
            )
            session.append({"type": "tool_call_requested", "call": call})
            session.append(
                {
                    "type": "tool_started",
                    "call_id": call["id"],
                    "tool": "read",
                    "fingerprint": path,
                    "effects": ["read"],
                    "summary": f"Read {path}",
                }
            )
            session.append(
                {
                    "type": "tool_finished",
                    "result": {
                        "call_id": call["id"],
                        "status": "success",
                        "output": "Saved file contents.",
                    },
                }
            )
            session.append(
                {
                    "type": "assistant_message",
                    "content": [{"type": "text", "text": "Done."}],
                    "stop": {"kind": "end_turn"},
                }
            )
            session.append({"type": "turn_ended", "stop": "completed"})
    return directory / f"{identifier}.jsonl"


def open_saved(tmp_path, args):
    client = PtyClient(tmp_path, args=args, driver=WAIT_FOR_SESSIONS + DRIVER)
    try:
        client.resize(160, 40)
        other = save_session(client, SECOND, [("Different session", "other.py")])
        save_session(
            client, FIRST, [("Earlier task", "archive.py"), ("Current task", "current.py")]
        )
        older = time.time() - 60
        os.utime(other, (older, older))
        (client.project / "sessions-ready").touch()
        client.until("Tab mode", timeout=10)
        return client
    except BaseException:
        client.close()
        raise


def panel(client):
    return "\n".join(row[-PANEL:] for row in client.screen())


def fold_tasks(client):
    client.send(F3 + "T")
    client.until_condition(lambda: "Export latest task" in panel(client))


def test_full_prompt_reader_keeps_multiline_text_and_returns_to_archived_steps(tmp_path):
    client = PtyClient(tmp_path, args=("--resume", FIRST), driver=WAIT_FOR_SESSIONS + DRIVER)
    try:
        client.resize(160, 36)
        body = "Earlier request\n" + "Inspect the notes carefully. " * 85 + "\nLast line of prompt"
        save_session(client, FIRST, [(body, "archive.py"), ("Current task", "current.py")])
        (client.project / "sessions-ready").touch()
        client.until_condition(lambda: "Read current.py" in panel(client))
        client.send(F3 + "P")
        client.until_condition(
            lambda: "Full prompt" in panel(client) and "Current task" in panel(client)
        )
        client.send("P")
        client.until_condition(lambda: "Read current.py" in panel(client))
        y = row_of(client, 160, "Earlier request")
        click(client, client.screen()[y].rindex("Earlier request"), y)
        client.until_condition(lambda: "Read archive.py" in panel(client))
        y = row_of(client, 160, "Shift+P Full prompt")
        click(client, client.screen()[y].rindex("Shift+P"), y)
        client.until_condition(
            lambda: "Full prompt" in panel(client) and "Inspect the notes" in panel(client)
        )
        client.send("\x1b[F")
        client.until_condition(lambda: "Last line of prompt" in panel(client))
        client.send("\x1b")
        client.until_condition(lambda: "Read archive.py" in panel(client))
        assert "Read current.py" not in panel(client)
    finally:
        client.close()


def test_resume_shows_a_manual_summary_failure_after_the_last_task(tmp_path):
    client = PtyClient(tmp_path, args=("--resume", FIRST), driver=WAIT_FOR_SESSIONS + DRIVER)
    try:
        client.resize(160, 40)
        saved = save_session(client, FIRST, [("Inspect the guide", "guide.md")])
        with Session(saved.parent, FIRST, resume=True) as session:
            session.append(
                {
                    "type": "compaction_failed",
                    "by": "user",
                    "error": {"code": "provider_network", "message": "Private address"},
                }
            )
        (client.project / "sessions-ready").touch()
        client.until_condition(lambda: "Resumed session" in "\n".join(client.screen()), timeout=10)
        screen = "\n".join(client.screen())
        assert screen.count("Conversation summary failed (connection problem).") == 1
        assert "Original messages were kept." in screen and "Private address" not in screen
        assert not (client.project / "requests.jsonl").exists()
        quit_cleanly(client)
    finally:
        client.close()


def test_opening_the_first_session_preserves_a_panel_already_focused_on_a_narrow_terminal():
    panel, app, _, _ = panel_for(ActivityModel().snapshot(at(0)), columns=100)
    panel.enter()
    assert panel.over() and app.focused is panel.window
    panel.restore_session("first", [])
    assert panel.over() and panel.browsing() and app.focused is panel.window
    panel.restore_session("next", [])
    assert not panel.over() and not panel.browsing()


def test_restored_panel_ignores_duplicate_prefix_and_other_sessions_but_accepts_live_events():
    record = Recorder()
    record.ask(0, "Saved task")
    record.model(1, text="Done")
    record.ended(1)
    controls = Controls()
    view, _, _, _ = panel_for(ActivityModel().snapshot(at(1)), controls=controls)
    view.lines["old"] = object()
    view.restore_session(record.session, record.events)
    assert not controls.calls and controls.notify is None
    assert not view.lines and view.task_seq == record.events[0]["seq"]
    for event in record.events:
        assert not view.feed(event)
    record.ask(2, "New live task")
    assert not view.feed({**record.events[-1], "session": "other"})
    assert view.feed(record.events[-1])
    state = view.model.snapshot(at(3))
    assert state.title == "New live task" and len(state.earlier) == 1
    assert [r.text for r in state.earlier[0].timeline] == [
        "Task started",
        "Model replied",
        "Task completed",
    ]


def test_session_distinguishes_repeated_prompts_by_number():
    record = Recorder()
    title = "Build the game"
    for i, body in enumerate(("First version", "Revised version", "Third version")):
        record.ask(4 * i, f"{title}\n\n{body}")
        record.read(4 * i + 1, 4 * i + 2, f"r{i}", f"scene{i}.py")
        record.ended(4 * i + 3)
    model = ActivityModel()
    for event in record.events:
        model.feed(event)
    state = model.snapshot(at(12))
    tasks = draw(state, 42, 40, at(12), View(page="track", browsing=True, opened="history"))
    labels = ["".join(text for _, text in row) for row in tasks.rows]
    for number in (1, 2, 3):
        assert any(f"▸ {number}  {title}" in row for row in labels)
    assert {item.key for item in tasks.choices} >= {"past:0", "past:1", "session:current"}
    for n, earlier in enumerate(state.earlier):
        view = View(page="track", browsing=True, past=n)
        shown = draw(state, 42, 40, at(12), view)
        rows = ["".join(text for _, text in row) for row in shown.rows]
        assert sum(title in row for row in rows) == 1
        assert any(f"Task {n + 1} of 3" in row and "All tasks" in row for row in rows)
        assert any(f"Read scene{n}.py" in row for row in rows)
        assert all(f"Read scene{1 - n}.py" not in row for row in rows)
        assert earlier.timeline[1].step_ids == (f"r{n}",)


def test_expanding_a_complete_heading_reveals_metadata_without_echoing_the_reply():
    record = Recorder()
    record.ask(0, "Ask the question in chat")
    record.model(1, text="This is the public answer in chat.", tokens=2000)
    model = ActivityModel()
    for event in record.events:
        model.feed(event)
    state = model.snapshot(at(2))
    key = f"event:{state.timeline[-1].key}"
    view = View(browsing=True, opened=key, chosen=key)
    shown = draw(state, 42, 28, at(2), view)
    text = "\n".join("".join(word for _, word in row) for row in shown.rows)
    assert text.count("Model replied") == 1
    assert "2,000 input tokens" in text and "300 output tokens" in text
    assert "public answer" not in text and "question in chat" not in text


def test_enter_opens_chapters_and_the_saved_steps_in_a_resumed_session(tmp_path):
    client = open_saved(tmp_path, ("--resume", FIRST))
    try:
        client.until_condition(lambda: "Summary" in panel(client))
        y = row_of(client, 160, "Summary")
        click(client, client.screen()[y].rindex("Summary"), y)
        client.until_condition(lambda: "Show steps" in panel(client))
        client.send(DOWN + DOWN + "\r")
        client.until_condition(
            lambda: "1 chapter" in panel(client) and "Enter open" in panel(client)
        )
        client.send("\r")
        client.until_condition(
            lambda: "Enter close" in panel(client) and "Read current.py" in panel(client)
        )
        client.send("\r")
        client.until_condition(
            lambda: "Enter open" in panel(client) and "Read current.py" not in panel(client)
        )
        client.send("\r" + DOWN + "\r")
        client.until_condition(
            lambda: "Read current.py" in panel(client) and "Enter fold" in panel(client)
        )
        assert not (client.project / "requests.jsonl").exists()
    finally:
        client.close()


def test_steps_widens_immediately_on_resume_and_remembers_width_when_refocused(tmp_path):
    client = open_saved(tmp_path, ("--resume", FIRST))
    try:
        client.until_condition(lambda: "Read current.py" in panel(client))
        client.send("\x07w")  # Ctrl-G, then w without changing tabs
        client.until_condition(lambda: "w Narrow" in panel(client))
        client.send(F3)
        client.until_condition(lambda: "F3 Widen" in panel(client))
        client.send(F3)
        client.until_condition(lambda: "w Narrow" in panel(client))
        client.send("w")
        client.until_condition(lambda: "w Widen" in panel(client))
        assert "Read current.py" in panel(client)
    finally:
        client.close()


@pytest.mark.parametrize("args", [("--resume", FIRST), ("--continue",)])
def test_resumed_panel_opens_with_all_tasks_and_replaces_them_when_switching(tmp_path, args):
    client = open_saved(tmp_path, args)
    try:
        client.until_condition(lambda: "Read current.py" in panel(client))
        assert "▸ 1  Earlier task" in panel(client) and "▾ 2  Current task" in panel(client)
        assert "├ 0:00 · Read current.py" in panel(client)
        assert "Task history" not in panel(client) and "Guesses" not in panel(client)
        click(client, 160 - PANEL + 5, row_of(client, 160, "Earlier task"))
        client.until_condition(lambda: "Read archive.py" in panel(client))
        client.send(F3)
        client.send(f"/resume {SECOND}\r")
        client.until_condition(lambda: "Read other.py" in panel(client))
        assert "Earlier task" not in panel(client) and "Read current.py" not in panel(client)
        fold_tasks(client)
        assert "Earlier task" not in panel(client) and "Current task" not in panel(client)
        assert not (client.project / "requests.jsonl").exists()
        client.send(F3)
        quit_cleanly(client)
    finally:
        client.close()


def test_forked_panel_contains_only_the_copied_tasks(tmp_path):
    client = open_saved(tmp_path, ("--resume", FIRST, "--fork-session", "--after", "1"))
    try:
        client.until_condition(lambda: "Read archive.py" in panel(client))
        assert "current.py" not in panel(client)
        fold_tasks(client)
        assert (
            "Current task" not in panel(client) and not (client.project / "requests.jsonl").exists()
        )
        client.send(F3)
        quit_cleanly(client)
    finally:
        client.close()
