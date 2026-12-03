import asyncio
import io
from types import SimpleNamespace

import pytest
from test_undo import Guard, answer, call, events, shell

from gearfifth.commands import SessionCommands
from gearfifth.presentation import Presenter
from gearfifth.protocol import GearFifthError
from gearfifth.session import Session

pytest_plugins = ("test_undo",)


def edit(path, old, new, call_id):
    return [
        call("read", {"path": path}, "read-" + call_id),
        call("edit", {"path": path, "old": old, "new": new}, call_id),
    ]


async def select(agent, command):
    stream = io.StringIO()
    runner = SessionCommands(
        agent,
        {"workspace": str(agent.workspace), "mode": "build"},
        agent.session,
        None,
        Presenter(output=stream),
        SimpleNamespace(mode="build", active_cancel=None),
        None,
    )
    await runner.run(command)
    return stream.getvalue()


async def test_single_file_and_remaining_task_after_reopen(lab):
    target, sibling = lab.work / "two words", lab.work / "keep"
    target.write_text("starting")
    sibling.write_text("before")
    agent = lab.agent(
        [
            *edit("two words", "starting", "first", "first"),
            *edit("keep", "before", "sibling", "sibling"),
            *edit("two words", "first", "second", "second"),
            answer(),
        ]
    )
    await agent.run_task("Change both files")
    agent.session.close()
    session = Session(lab.home / "sessions", agent.session.id, resume=True)
    again = lab.agent([], session=session)
    try:
        output = await select(again, "/undo 1 file two words")
        assert "Restored files: two words" in output
        assert target.read_text() == "starting" and sibling.read_text() == "sibling"
        assert events(session, "files_restored")[-1]["files"] == [str(target)]
        assert not (await again.undo_choices())[1]["undone"]
        await select(again, "/undo")
        assert sibling.read_text() == "before"
    finally:
        session.close()


async def test_selected_file_cannot_discard_later_or_manual_work(lab):
    selected, sibling = lab.work / "a", lab.work / "b"
    selected.write_text("old")
    sibling.write_text("old")
    agent = lab.agent(
        [
            *edit("a", "old", "A", "first"),
            *edit("b", "old", "B", "sibling"),
            answer(),
            *edit("a", "manual", "newer", "later"),
            answer(),
        ]
    )
    try:
        await agent.run_task("Edit a and b")
        selected.write_text("manual")
        assert "nothing was restored" in await select(agent, "/undo 1 file a")
        assert selected.read_text() == "manual" and sibling.read_text() == "B"
        await agent.run_task("Override a")
        assert "Later work" in await select(agent, "/undo 2 file a")
        assert selected.read_text() == "newer" and sibling.read_text() == "B"
        assert not events(agent.session, "files_restored")
    finally:
        agent.session.close()


async def test_selected_file_does_not_split_move_over_existing_destination(lab):
    previous, destination = lab.work / "old", lab.work / "destination"
    previous.write_text("moving")
    destination.write_text("overwritten")
    agent = lab.agent([shell("mv old destination", "move"), answer()])
    try:
        await agent.run_task("Move the source over destination")
        for path in ("old", "destination"):
            assert "whole-task" in await select(agent, f"/undo 1 file {path}")
        assert not previous.exists() and destination.read_text() == "moving"
        assert not events(agent.session, "files_restored")
    finally:
        agent.session.close()


async def test_selected_file_rejects_cancelled_operation(lab):
    target = lab.work / "file"
    target.write_text("old")
    agent = lab.agent([shell("printf changed > file", "change"), answer()])
    try:
        await agent.run_task("Update file")
        cancel = asyncio.Event()
        cancel.set()
        with pytest.raises(GearFifthError, match="Undo stopped"):
            await agent.undo(cancel, choice=1, selected_file="file")
        assert target.read_text() == "changed"
        assert not events(agent.session, "files_restored")
    finally:
        agent.session.close()


async def test_already_original_is_a_noop_without_a_restore_event(lab):
    target = lab.work / "file"
    target.write_text("old")
    agent = lab.agent([*edit("file", "old", "updated", "first"), answer()])
    try:
        await agent.run_task("Edit file")
        target.write_text("old")
        assert "No files needed restoring" in await select(agent, "/undo 1 file file")
        assert target.read_text() == "old" and not events(agent.session, "files_restored")
    finally:
        agent.session.close()


@pytest.mark.parametrize(
    "command",
    [
        "mv left holding && mv right left && mv holding right",
        "printf R > left && printf L > right",
    ],
)
async def test_selected_file_never_splits_a_multi_path_shell_action(lab, command):
    left, right = lab.work / "left", lab.work / "right"
    left.write_text("L")
    right.write_text("R")
    agent = lab.agent([shell(command, "two_paths"), answer()])
    try:
        await agent.run_task("Change both names")
        assert "whole-task" in await select(agent, "/undo 1 file left")
        assert left.read_text() == "R" and right.read_text() == "L"
        assert not events(agent.session, "files_restored")
    finally:
        agent.session.close()


async def test_intervening_user_edit_is_preserved_after_reopen(lab):
    path = lab.work / "target"
    path.write_text("start\n")
    steps = [
        call("read", {"path": "target"}, "first_read"),
        call("edit", {"path": "target", "old": "start", "new": "one"}, "first_edit"),
        call("read", {"path": "target"}, "second_read"),
        call("edit", {"path": "target", "old": "one", "new": "two"}, "second_edit"),
        answer(),
    ]
    agent = lab.agent(steps)

    def after_edit(event):
        kind = event.get("kind", {})
        if kind.get("type") == "tool_finished" and kind["result"]["call_id"] == "first_edit":
            path.write_text(path.read_text() + "another person's line\n")

    agent.event_sink = after_edit
    await agent.run_task("Edit the first line twice")
    assert path.read_text() == "two\nanother person's line\n"
    agent.session.close()
    session = Session(lab.home / "sessions", agent.session.id, resume=True)
    guard = Guard(restore=False)
    again = lab.agent([], guard, session=session)
    try:
        assert "intervened" in await select(again, "/undo 1 file target")
        assert "nothing was restored" in await select(again, "/undo 1 both")
        assert any(
            "target · the file changed between Gear Fifth edits" in q for q in guard.questions
        )
        assert path.read_text() == "two\nanother person's line\n"
        assert not events(session, "files_restored")
        assert not events(session, "conversation_rewound")

        guard.restore = True
        assert "Restored files: target" in await select(again, "/undo 1 files")
        assert path.read_text() == "start\n"
        await select(again, "/undo 1 files")
        assert path.read_text() == "two\nanother person's line\n"
    finally:
        session.close()


@pytest.mark.parametrize("shell_edits", [1, 2])
async def test_saved_command_changes_between_direct_edits_need_no_extra_approval(lab, shell_edits):
    target = lab.work / "target"
    target.write_text("start\n")
    commands = [shell("printf 'saved\\n' >> target", f"shell-{i}") for i in range(shell_edits)]
    guard = Guard(restore=False)
    agent = lab.agent(
        [
            *edit("target", "start", "one", "first"),
            *commands,
            *edit("target", "one", "two", "second"),
            answer(),
        ],
        guard,
    )
    try:
        await agent.run_task("Edit the first line and append each saved command result")
        assert target.read_text() == "two\n" + "saved\n" * shell_edits
        assert "Restored files: target" in await select(agent, "/undo 1 files")
        assert target.read_text() == "start\n" and not guard.questions
    finally:
        agent.session.close()
