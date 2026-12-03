"""An earlier user prompt selects the saved end on its own branch."""

import asyncio
from types import SimpleNamespace

from test_timelines import runtime

from gearfifth.commands import SessionCommands
from gearfifth.config import default_config
from gearfifth.providers.scripted import tool_reply
from gearfifth.terminal import command_during_task
from gearfifth.timeline_steps import prompt_checkpoints


def shell(app):
    notes = []
    commands = SessionCommands(
        app.agent,
        app.config,
        app.tools,
        app.session,
        SimpleNamespace(note=notes.append),
        SimpleNamespace(screen=None),
        None,
    )
    return commands, notes


def test_exact_ends_ignore_siblings_later_checkpoints_and_interrupted_turns():
    events = [
        {"seq": i, "kind": kind}
        for i, kind in enumerate(
            [
                {"type": "session_started"},
                {"type": "user_message", "text": "Old\nmigration"},
                {"type": "turn_ended"},
                {"type": "user_message", "text": "Interrupted"},
                {"type": "session_resumed"},
                {"type": "turn_ended"},
                {"type": "user_message", "text": "Later"},
                {"type": "turn_ended"},
                {"type": "user_message", "text": "Active"},
            ],
            1,
        )
    ]
    graph = {
        "current": "fork",
        "heads": [{"session": "fork", "node": "f8"}, {"session": "other", "node": "o3"}],
        "nodes": [
            {"id": "f8", "seq": 8, "parent": "f6"},
            {"id": "f6", "seq": 6, "parent": "a1"},
            {"id": "a1", "seq": 1, "parent": None},
            {"id": "o3", "seq": 3, "parent": "a1"},
        ],
    }
    assert prompt_checkpoints(graph, events) == [
        ("Old migration", None),
        ("Interrupted", None),
        ("Later", "f8"),
        ("Active", None),
    ]


async def test_ambiguous_prompt_needs_explicit_number_and_can_fork_while_approval_waits(
    tmp_path, monkeypatch
):
    home, workspace = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    workspace.mkdir()
    monkeypatch.setenv("HOME", str(home))
    ready = asyncio.Event()

    async def approval(_request):
        ready.set()
        await asyncio.Event().wait()

    app = await runtime(
        home,
        workspace,
        [
            "first answer",
            "second answer",
            tool_reply("write", "write", {"path": "never", "content": "pending"}),
        ],
        config={**default_config(), "mode": "build"},
        approver=approval,
    )
    commands, notes = shell(app)
    task = None
    try:
        await commands.run("/timelines")
        await app.send("Same prompt")
        point = app.agent.timelines.branch["head"]
        await app.send("Same prompt")
        await app.agent.save_timeline_checkpoint("Same prompt")
        task = asyncio.create_task(app.send("Proposed write"))
        await asyncio.wait_for(ready.wait(), 4)
        index = app.agent.timelines.index
        parent = app.session.id
        pending = set(app.agent.policy.pending)
        assert pending
        requests = app.agent.provider.requests()
        assert await commands.run("/timelines fork-after Same prompt")
        assert "#1  Same prompt" in notes[-1] and "#2  Same prompt" in notes[-1]
        assert await commands.run("/timelines fork-after Proposed write")
        assert "No saved checkpoint" in notes[-1]
        assert len(index.graph(parent)["heads"]) == 1
        assert await commands.run("/timelines fork-after #1")
        assert "Created timeline " in notes[-1], notes[-1]
        child = next(h for h in index.graph(parent)["heads"] if h["session"] != parent)
        assert child["base"] == point and child["session"] in notes[-1]
        assert not task.done() and set(app.agent.policy.pending) == pending
        assert app.agent.provider.requests() == requests
        assert not (workspace / "never").exists()
    finally:
        await app.close()
        if task is not None:
            await task


def test_pasted_multiline_prompt_selector_stays_a_command_during_a_task():
    assert command_during_task("/timelines fork-after historical\nprompt")[0] == "now"
