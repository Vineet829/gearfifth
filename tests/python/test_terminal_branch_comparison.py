"""Compare real saved fork workspaces from a fresh, offline terminal session."""

import os
import re
import stat

import pytest
from test_panel_timeline_graph import panel_with, source
from test_terminal_interactive import DRIVER, HomeClient, start_driver
from test_terminal_panel import press, texts
from test_terminal_panel_screen import click

from gearfifth.panel_controls import Result
from gearfifth.session import Session
from gearfifth.timelines import TimelineRecorder


async def seed_forks(client):
    home, project = client.home.resolve(), client.project.resolve()
    directory = home / ".gearfifth" / "sessions"
    (project / "palette.txt").write_text("header\ncolor = clay\nfooter\n")
    with Session(directory, "compare-main") as main:
        main.append(
            {
                "type": "session_started",
                "workspace": str(project),
                "model": {"provider": "anthropic", "model": "compare-fixture"},
                "mode": "build",
                "approval": "always",
                "enforcement": {"kind": "host"},
                "limits": {},
                "instructions": [],
                "gearfifth_version": "test",
            }
        )
        recorder = TimelineRecorder(main, project, home=home)
        await recorder.start(idle=True)
        index, checkpoint = recorder.index, recorder.branch["head"]
        children = [index.fork(main.id, checkpoint) for _ in range(2)]

    forks = []
    for child, color in zip(children, ("indigo", "amber"), strict=True):
        workspace = index.ensure_workspace(child)
        (workspace / "palette.txt").write_text(f"header\ncolor = {color}\nfooter\n")
        (workspace / f"{color}.txt").write_text(f"only in {color}\n")
        with Session(directory, child, resume=True) as session:
            history = TimelineRecorder(session, workspace, home=home)
            await history.manual(f"Use {color}", session.append)
        # A live-file diff would show these later words. Only the stored head has the color.
        (workspace / "palette.txt").write_text(f"unsaved local {color}\n")
        forks.append((index.branch(child)["name"], workspace, directory / f"{child}.jsonl"))
    (project / "palette.txt").write_text("unsaved local Main\n")
    return forks


def tree_state(workspace):
    state = {}
    for path in (workspace, *workspace.rglob("*")):
        metadata = path.lstat()
        content = None
        if stat.S_ISREG(metadata.st_mode):
            content = path.read_bytes()
        elif stat.S_ISLNK(metadata.st_mode):
            content = os.readlink(path)
        state[path.relative_to(workspace)] = metadata.st_mode, metadata.st_mtime_ns, content
    return state


def shows(client, *words):
    def onscreen():
        screen = "\n".join(client.screen())
        return all(word in screen for word in words)

    client.until_condition(onscreen, timeout=10)


def choose(client, word):
    row, line = next((i, line) for i, line in enumerate(client.screen()) if word in line)
    click(client, line.index(word) + len(word) // 2, row)


def assert_diff(client, before, after):
    shows(client, "File changes", before, after)
    screen = "\n".join(client.screen())
    assert re.search(r"[-−]\s*" + re.escape(before), screen)
    assert re.search(r"\+\s*" + re.escape(after), screen)
    assert "unsaved local" not in screen


def assert_direction(client, baseline, target, files):
    screen = "\n".join(client.screen())
    for label, value in (("From", baseline), ("To", target), *files):
        assert re.search(r"\b" + re.escape(label) + r" +" + re.escape(value), screen)


@pytest.mark.parametrize("columns", [154, 84])
async def test_compare_start_then_sibling_from_branches_leaves_every_workspace_intact(
    tmp_path, columns
):
    driver = (
        start_driver(folder="Path.cwd()", wait=True).removesuffix(DRIVER)
        + """
import sys
from gearfifth import cli
from gearfifth.providers.scripted import ScriptedProvider
cli.create_provider = lambda *args, **kwargs: ScriptedProvider([])
sys.argv = ["gearfifth", "--resume", "compare-main"]
cli.main()
"""
    )
    client = HomeClient(tmp_path, driver=driver)
    try:
        left, right = await seed_forks(client)
        client.resize(columns, 36)
        (client.home / "go").touch()
        shows(client, "Tab mode")
        client.send("\x1bOS")  # F4 from Main's prompt
        shows(client, "Working on Main")
        client.send("l")
        shows(client, "Branches", left[0], right[0])
        client.send("\x1b[B")  # The first fork follows Main in the Branches list.
        shows(client, "Compare changes")
        workspaces = (client.project, left[1], right[1])
        before = [tree_state(path) for path in workspaces]
        journals = [p.read_bytes() for p in (left[2], right[2])]

        client.send("d")
        shows(client, "Compare changes", "Starting checkpoint", "palette.txt", "indigo.txt")
        assert_direction(
            client,
            "Starting checkpoint",
            left[0],
            [("Added", "indigo.txt"), ("Modified", "palette.txt")],
        )
        choose(client, "palette.txt")
        assert_diff(client, "color = clay", "color = indigo")
        client.send("\x1b")
        shows(client, "Compare changes", "palette.txt")
        client.send("b")
        shows(client, "Compare with", right[0])
        choose(client, right[0])
        shows(client, "Compare changes", "amber.txt", "indigo.txt", "palette.txt")
        assert_direction(
            client,
            right[0],
            left[0],
            [("Deleted", "amber.txt"), ("Added", "indigo.txt"), ("Modified", "palette.txt")],
        )
        choose(client, "palette.txt")
        assert_diff(client, "color = amber", "color = indigo")
        client.send("\x1b")
        shows(client, "Compare changes", "amber.txt")
        client.send("\x1b")
        shows(client, "Branches", left[0], right[0])
        client.send("d")  # Reopening review keeps the branch we were inspecting.
        shows(client, "Compare changes", "Starting checkpoint", "indigo.txt")
        assert_direction(client, "Starting checkpoint", left[0], [("Modified", "palette.txt")])
        client.send("\x1b")
        shows(client, "Branches", left[0], right[0])
        client.send("\x1bOS")  # Show the selected branch tip in its checkpoint graph.
        shows(client, "Use indigo", "Changes since parent")
        choose(client, "Changes since parent")
        shows(client, "Changes since parent", "indigo.txt", "palette.txt")
        assert_direction(client, "Starting workspace", "Use indigo", [("Modified", "palette.txt")])
        choose(client, "palette.txt")
        assert_diff(client, "color = clay", "color = indigo")
        client.send("\x1b")
        shows(client, "Changes since parent", "palette.txt")
        client.send("\x1b")
        shows(client, "Selected", "Use indigo", "Working on Main")
        assert [tree_state(path) for path in workspaces] == before
        assert [p.read_bytes() for p in (left[2], right[2])] == journals
    finally:
        client.close()


async def test_historical_checkpoint_pins_its_parent_and_omits_the_action_without_one():
    data = source()
    # The pink branch references an unavailable parent. Main also has a root and an
    # intermediate checkpoint, so the comparison must use neither tip nor graph order.
    next(n for n in data["nodes"] if n["id"] == "redo")["parent"] = "unavailable"
    panel, controls, _ = panel_with(data)
    calls = []

    def changes(before, after, path=None):
        calls.append((before, after, path))
        return Result(True, "", {"before": before, "after": after, "files": []})

    controls.timeline_changes = changes

    def select(point):
        target = next(
            t
            for t in panel.drawn(44, 20).targets
            if t.action[:2] == ("press", "checkpoint:" + point)
        )
        panel.click(target.action)

    select("read")
    press(panel, "d")
    await panel._comparison_task
    assert calls == [("root", "read", None)]
    assert "No file changes since parent." in "\n".join(texts(panel.drawn(44, 18)))
    press(panel, "b")
    assert panel.view.comparison.stage == "files"
    press(panel, "escape")
    assert panel.view.chosen == "checkpoint:read" and panel.view.graph_heads is None
    for point in ("root", "redo"):
        select(point)
        assert "Changes since parent" not in "\n".join(texts(panel.drawn(44, 18)))
        panel.click(("graph-parent-changes", "root", "read"))
        press(panel, "d")
        assert panel.view.comparison is None
    assert calls == [("root", "read", None)] and controls.actions == []
