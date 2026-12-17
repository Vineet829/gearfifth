"""Exercise checkpoint capture and the historical steps drill through rendered controls."""

import asyncio
from copy import deepcopy
from pathlib import Path

import pytest
from test_panel_timeline_graph import node, panel_with, source
from test_terminal_panel import press, texts

from gearfifth.activity_timeline import TimelinePhase, TimelineStep
from gearfifth.panel_controls import Result


def click_action(panel, action):
    drawn = panel.drawn(42, 16)
    target = next(t for t in drawn.targets if t.action[0] == action)
    panel.click(drawn.targets.at(target.start, target.row).action)


def display(panel, width=42, height=16):
    return "\n".join(texts(panel.drawn(width, height)))


@pytest.mark.parametrize("columns", [100, 154])
def test_start_agent_here_from_a_visible_checkpoint_in_the_real_terminal(tmp_path, columns):
    from test_terminal_copy import click
    from test_terminal_interactive import DRIVER, HomeClient, start_driver
    from test_terminal_panel_screen import PANEL_DRIVER
    from test_terminal_panel_selection import visible

    from gearfifth.session import load
    from gearfifth.timelines import TimelineIndex

    driver = start_driver(folder="Path.cwd()").removesuffix(DRIVER) + PANEL_DRIVER
    client = HomeClient(tmp_path, driver=driver)
    try:
        client.resize(columns, 36)

        def shows(words):
            client.until_condition(lambda: any(words in row for row in client.screen()), timeout=12)

        shows("build ›")
        client.send("Keep my draft")
        client.send("\x1bOS")
        visible(client, "Starting workspace")
        sessions = client.home / ".gearfifth" / "sessions"
        (main,) = sessions.glob("*.jsonl")
        index = TimelineIndex(sessions)
        origin = index.branch(main.stem)["head"]
        (client.project / "value.txt").write_text("changed later on Main")
        client.send(click(*visible(client, "Start agent here")))
        shows("New agent ›")
        assert "/timelines start " not in "\n".join(client.screen())
        client.send("An idea I want to cancel\x1b")
        shows("Keep my draft")
        assert list(sessions.glob("*.jsonl")) == [main]

        client.send("\x1bOS")
        visible(client, "Start agent here")
        client.send("t")
        shows("New agent ›")
        task = "/try this edit\n  keep the interface stable"
        client.send("\x1b[200~" + task + "\x1b[201~\r")
        visible(client, "Branches")
        visible(client, "Completed")
        visible(client, "/try this edit")
        assert "/timelines start " not in "\n".join(client.screen())
        (child,) = [p for p in sessions.glob("*.jsonl") if p != main]
        branch = index.branch(child.stem)
        assert branch["base"] == origin
        assert (Path(branch["workspace"]) / "value.txt").read_text() == "fixed"
        assert (client.project / "value.txt").read_text() == "changed later on Main"
        assert [
            e["kind"]["text"] for e in load(child)["events"] if e["kind"]["type"] == "user_message"
        ] == [task]
        assert not any(e["kind"]["type"] == "user_message" for e in load(main)["events"])
    finally:
        client.close()


@pytest.mark.parametrize("mouse", [False, True])
async def test_save_action_waits_without_duplicates_then_selects_exact_node_from_async_refresh(
    mouse,
):
    panel, controls, clock = panel_with(source())
    entered, finish = asyncio.Event(), asyncio.Event()
    requests = []

    async def save():
        requests.append(True)
        entered.set()
        await finish.wait()
        return Result(True, "Checkpoint saved", "manual")

    controls.save_timeline_checkpoint = save
    assert "c Save checkpoint" in display(panel)
    assert "Save" in display(panel, height=5)
    if mouse:
        click_action(panel, "graph-save")
    else:
        press(panel, "c")
    await entered.wait()
    clock[0] += 20
    assert "Saving checkpoint" in display(panel)
    assert not any(t.action == ("graph-save",) for t in panel.last.targets)
    press(panel, "c")
    finish.set()
    await panel.view.graph_save_task
    await asyncio.sleep(0)
    assert requests == [True]
    assert "Checkpoint saved" in display(panel)
    assert panel.view.chosen == "checkpoint:fix"

    new = deepcopy(controls.data)
    new["nodes"] += [
        node("manual", "fix", "main", 10, 10, "Manual checkpoint"),
        node("later", "manual", "main", 12, 12, "Another tool finished"),
    ]
    new["heads"][0]["node"] = "later"
    controls.notify(Result(True, "", new))
    assert "Manual checkpoint" in display(panel)
    assert panel.view.chosen == "checkpoint:manual"


def test_blocked_scope_hides_save_and_ignores_the_shortcut():
    panel, controls, _ = panel_with(source())
    panel.view.graph_scope_blocked = True
    controls.save_timeline_checkpoint = lambda: pytest.fail("blocked workspace captured")
    assert "Save checkpoint" not in display(panel)
    assert not any(t.action == ("graph-save",) for t in panel.last.targets)
    press(panel, "c")


@pytest.mark.parametrize("mouse", [False, True])
def test_steps_follow_the_selected_sibling_and_return_to_it_without_live_controls(mouse):
    panel, controls, _ = panel_with(source())
    steps = (
        TimelineStep("file", 5, "read", "Read menu.py", 7, result_seq=7),
        TimelineStep(
            "format",
            10,
            "run",
            "Format menu",
            10,
            result_seq=10,
            phases=(TimelinePhase("Started", 6, 8), TimelinePhase("Finished", 10, 10)),
            detail=("Changed menu layout",),
        ),
    )
    requests = []

    def get_steps(node):
        requests.append(node)
        return Result(True, "", {"node": node, "steps": steps})

    controls.checkpoint_steps = get_steps
    press(panel, "down")
    assert panel.view.chosen == "checkpoint:keys"
    assert "v Checkpoint activity" in display(panel)
    if mouse:
        click_action(panel, "graph-steps")
    else:
        press(panel, "v")
    shown = display(panel)
    assert requests == ["keys"] and "Checkpoint activity" in shown and "Wire shortcuts" in shown
    assert "Read menu.py" in shown and "Format menu" in shown
    press(panel, "down", "enter")
    shown = display(panel)
    assert "Started" in shown and "Finished" in shown and "Changed menu layout" in shown
    assert "Show in chat" not in shown
    press(panel, "escape")
    assert panel.view.page == "timelines" and panel.view.chosen == "checkpoint:keys"


async def test_late_steps_do_not_open_after_the_selection_changes():
    panel, controls, _ = panel_with(source())
    ready = asyncio.get_running_loop().create_future()
    controls.checkpoint_steps = lambda node: ready
    press(panel, "v", "down")
    ready.set_result(Result(True, "", {"node": "fix", "steps": ()}))
    await asyncio.sleep(0)
    assert panel.view.page == "timelines" and panel.view.chosen == "checkpoint:keys"
    controls.checkpoint_steps = lambda node: Result(True, "", {"node": node, "steps": ()})
    press(panel, "v")
    assert "No completed steps" in display(panel)
    click_action(panel, "escape")
    assert panel.view.chosen == "checkpoint:keys"
