"""Starting competing proposals from the same saved state in the terminal."""

from copy import deepcopy

import pytest
from test_panel_timeline_graph import node, panel_with, source
from test_terminal_copy import click
from test_terminal_interactive import HomeClient, start_driver
from test_terminal_panel import press, texts
from test_terminal_panel_selection import visible

from gearfifth.panel_controls import Result
from gearfifth.session import load
from gearfifth.timelines import TimelineIndex


def test_saved_origin_is_receipted_and_stale_or_legacy_actions_cannot_start_an_agent():
    data = source()
    branch = next(h for h in data["heads"] if h["session"] == "blue")
    branch.update(
        base="root",
        title="Add fast lookup",
        display_name="Timeline 2 · Add fast lookup",
        run_task="Add fast lookup",
        run_state="running",
        status="open",
    )
    panel, controls, _ = panel_with(data)
    calls = []
    controls.prepare_timeline_task = lambda point, action: (
        calls.append((point, action)) or Result(True, "")
    )
    press(panel, "l")
    main = panel.drawn(42, 14)
    assert not any(t.action[0] == "graph-another" for t in main.targets)
    assert "t Start agent here" in "\n".join(texts(main))
    assert "Latest checkpoint main #8" in "\n".join(texts(main))
    assert panel.view.graph.nodes["fix"].label in "\n".join(texts(main))
    press(panel, "t")
    assert calls.pop() == ("fix", "start")
    panel.view.chosen = "head:blue"
    frame = panel.drawn(42, 14)
    shown = "\n".join(texts(frame))
    assert (
        "Working on main" in shown
        and "Starts at main #1 · " + panel.view.graph.nodes["root"].label in shown
    )
    assert "Timeline 2 · Add fast lookup" in shown and "Task  Add fast lookup" not in shown
    again = next(t.action for t in frame.targets if t.action[0] == "graph-another")
    assert again == ("graph-another", "blue", "root")
    panel.click(again)
    assert calls.pop() == ("root", "start")
    assert (
        panel.timeline_task_context("root", "start")
        == "From main #1 · Plan work · Another approach to Timeline 2 · Add fast lookup"
    )
    panel.view.chosen = "head:main"
    panel.click(again)
    assert not calls
    panel.view.chosen = "head:blue"
    current = deepcopy(data)
    next(h for h in current["heads"] if h["session"] == "blue").pop("base")
    controls.data = current
    controls.notify(Result(True, "", current))
    panel.click(again)
    assert not calls
    drawn = panel.drawn(26, 10)
    assert not any(t.action[0] == "graph-another" for t in drawn.targets)
    assert "Starts at" not in "\n".join(texts(drawn))
    # The First Steps hint only consumes space after all controls and the graph fit.
    intro = {
        "current": "main",
        "heads": [{"session": "main", "name": "Main", "node": "root", "status": "current"}],
        "nodes": [node("root", None, "main", 1, 1, "Starting workspace")],
    }
    first, _, _ = panel_with(intro)
    assert "A checkpoint saves your files and conversation." in " ".join(
        s.strip() for s in texts(first.drawn(65, 12))
    )
    narrow = first.drawn(26, 5)
    assert not any("A checkpoint saves" in line for line in texts(narrow))
    assert any(t.action[0] == "graph-start" for t in narrow.targets)


@pytest.mark.parametrize("columns", [84, 154])
def test_two_proposals_share_the_original_start_while_the_first_keeps_running(tmp_path, columns):
    client = HomeClient(tmp_path, driver=start_driver(folder="Path.cwd()"))
    try:
        client.resize(columns, 36)

        def shows(text):
            client.until_condition(lambda: any(text in row for row in client.screen()), timeout=12)

        def choose(text):
            client.send(click(*visible(client, text)))

        shows("Tab mode")
        draft = "Main draft to finish later"
        client.send(draft + "\x1bOS")
        visible(client, "Starting workspace")
        client.send("l")
        visible(client, "Start agent here")
        client.send("t")
        shows("New agent ›")
        client.send("Discard this first idea\x1b")
        shows("plan ›")
        visible(client, "Start agent here")
        client.send("d")
        visible(client, "Starting checkpoint")
        client.send("\x1b")
        visible(client, "Start agent here")
        client.send("t")
        shows("New agent ›")
        first_task = "Compare index lookups"
        client.send(first_task + "\r")
        visible(client, "Completed")
        visible(client, first_task)
        sessions = client.home / ".gearfifth" / "sessions"
        index = TimelineIndex(sessions)
        main, first = sorted(
            sessions.glob("*.jsonl"), key=lambda f: bool(index.branch(f.stem)["base"])
        )
        origin = index.branch(first.stem)["base"]
        assert index.branch(first.stem)["head"] != origin
        assert index.branch(main.stem)["head"] == origin
        visible(client, "Try another approach")
        # First exercise cancel from the rendered, mouse-accessible action.
        choose("Try another approach")
        shows("New agent ›")
        shows("From Main #1 · Starting workspace")
        client.send("Cancelled proposal\x1b")
        shows("plan ›")
        visible(client, "Try another approach")
        # The immediate next key operates on the selected branch, also in a narrow overlay.
        client.send("d")
        visible(client, "Starting checkpoint")
        visible(client, "To    " + first_task)
        assert len(list(sessions.glob("*.jsonl"))) == 2
        client.send("\x1b")
        visible(client, "Assign task")
        client.send("t")
        shows("Assign task ›")
        shows("Task for " + first_task)
        assert "/timelines run " not in "\n".join(client.screen())
        client.send("slow index experiment\r")
        shows(draft)
        client.send("\x1bOS")
        visible(client, "Selected")
        client.send("l\x1b[B")
        visible(client, "Running")
        visible(client, "Try another approach")
        client.send("b")
        shows("New agent ›")
        second_task = "Compare table scans"
        client.send(second_task + "\r")
        visible(client, "Completed")
        client.until_condition(lambda: len(list(sessions.glob("*.jsonl"))) == 3, timeout=10)
        second = next(p for p in sessions.glob("*.jsonl") if p not in (main, first))
        assert index.branch(second.stem)["base"] == origin
        assert [
            event["kind"]["text"]
            for event in load(second)["events"]
            if event["kind"]["type"] == "user_message"
        ] == [second_task]
        assert [
            event["kind"]["text"]
            for event in load(first)["events"]
            if event["kind"]["type"] == "user_message"
        ] == [first_task, "slow index experiment"]
        assert not any(event["kind"]["type"] == "user_message" for event in load(main)["events"])
        visible(client, "Running")
        visible(client, first_task)
        visible(client, second_task)
    finally:
        client.close()
