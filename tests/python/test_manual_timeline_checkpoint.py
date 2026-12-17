"""Create a named checkpoint at an idle terminal and recover its exact workspace."""

import asyncio
import os
import threading
from types import SimpleNamespace

import pytest
from test_timelines import runtime

from gearfifth.commands import SessionCommands
from gearfifth.protocol import GearFifthError
from gearfifth.runtime_settings import session_open_elsewhere
from gearfifth.session import load, safe_checkpoint
from gearfifth.terminal import command_during_task


@pytest.fixture
def paths(tmp_path, monkeypatch):
    home = tmp_path / "home"
    project = home / "project"
    project.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    return home, project


def commands(app):
    notes = []
    shell = SessionCommands(
        app.agent,
        app.config,
        app.tools,
        app.session,
        SimpleNamespace(note=notes.append),
        SimpleNamespace(screen=None),
        None,
    )
    return shell, notes


async def test_named_terminal_checkpoint_fork_restores_current_external_edits(paths, monkeypatch):
    home, project = paths
    (project / "old").write_text("before")
    (project / "removed").write_text("delete")
    app = await runtime(home, project)
    rec = app.agent.timelines
    try:
        await rec.start(idle=True)
        baseline = rec.branch["head"]
        (project / "old").write_text("at checkpoint")
        (project / "external").write_text("untracked")
        (project / "removed").unlink()
        synced = []
        journal = app.session.path.stat()
        fsync = os.fsync

        def track(fd):
            if os.fstat(fd).st_ino == journal.st_ino:
                synced.append(True)
            return fsync(fd)

        monkeypatch.setattr(os, "fsync", track)
        shell, notes = commands(app)
        assert await shell.run("/checkpoint Before parser change")
        point = rec.branch["head"]
        assert notes == [f"Saved checkpoint {point}."]
        event = load(app.session.path)["events"][-1]
        assert event["kind"] == {
            "type": "timeline_checkpoint_requested",
            "label": "Before parser change",
        }
        assert point == f"{app.session.id}:{event['seq']}" and synced
        assert safe_checkpoint(app.session.events, event["seq"])
        node = rec.index.graph(app.session.id)["nodes"][0]
        assert (node["label"], node["parent"]) == ("Before parser change", baseline)
        (project / "old").write_text("after checkpoint")
        (project / "external").unlink()
        child = rec.index.fork(app.session.id, point)
        restored = rec.index.ensure_workspace(child)
        assert (restored / "old").read_text() == "at checkpoint"
        assert (restored / "external").read_text() == "untracked"
        assert not (restored / "removed").exists()
        assert (project / "old").read_text() == "after checkpoint"
        assert app.agent.provider.requests() == []
    finally:
        await app.close()


async def test_idle_and_outstanding_action_checks_run_before_writing(paths, monkeypatch):
    home, project = paths
    app = await runtime(home, project)
    rec = app.agent.timelines
    ready, finish = threading.Event(), threading.Event()
    original = rec.index.save

    def delayed(*args):
        ready.set()
        assert finish.wait(5)
        return original(*args)

    monkeypatch.setattr(rec.index, "save", delayed)
    try:
        before = app.session.last_seq
        for invalid in ("line\nbreak", "x" * 91, 42):
            with pytest.raises(GearFifthError, match="checkpoint name"):
                await app.agent.save_timeline_checkpoint(invalid)
        assert app.session.last_seq == before
        await app.agent._record(
            {
                "type": "tool_started",
                "call_id": "writing",
                "effects": ["write"],
                "fingerprint": "example",
                "tool": "edit",
                "summary": "changing files",
            }
        )
        before = app.session.last_seq
        with pytest.raises(GearFifthError, match="outstanding actions"):
            await app.agent.save_timeline_checkpoint()
        assert app.session.last_seq == before
        await app.agent._record(
            {
                "type": "tool_finished",
                "result": {"call_id": "writing", "status": "success", "output": "done"},
            }
        )
        saving = asyncio.create_task(app.agent.save_timeline_checkpoint())
        assert await asyncio.to_thread(ready.wait, 5)
        before = app.session.last_seq
        assert command_during_task("/checkpoint in progress")[0] == "refuse"
        with pytest.raises(GearFifthError, match="active task"):
            await app.agent.save_timeline_checkpoint("another")
        assert app.session.last_seq == before
        finish.set()
        point = await saving
        assert rec.index.graph(app.session.id)["nodes"][0]["label"] == "Manual checkpoint"
        assert point == rec.branch["head"]
    finally:
        finish.set()
        await app.close()


async def test_failed_manual_request_cannot_become_a_different_automatic_checkpoint(
    paths, monkeypatch
):
    home, project = paths
    app = await runtime(home, project)
    rec = app.agent.timelines
    try:
        with monkeypatch.context() as patch:

            def fail(*args):
                raise OSError("test disk error")

            patch.setattr(rec.index, "save", fail)
            with pytest.raises(GearFifthError, match="test disk error"):
                await app.agent.save_timeline_checkpoint("failed")
        failed = f"{app.session.id}:{app.session.last_seq}"
        (project / "new").write_text("saved later")
        await rec.start(idle=True)
        assert not rec.index.graph(app.session.id)["nodes"]
        with pytest.raises(GearFifthError, match="checkpoint"):
            rec.index.fork(app.session.id, failed)
        point = await app.agent.save_timeline_checkpoint("retry")
        nodes = rec.index.graph(app.session.id)["nodes"]
        assert [(n["id"], n["parent"], n["label"]) for n in nodes] == [(point, None, "retry")]
        assert point != failed
        copied = rec.index.ensure_workspace(rec.index.fork(app.session.id, point))
        assert (copied / "new").read_text() == "saved later"
    finally:
        await app.close()


async def test_checkpoint_from_home_requires_explicit_whole_workspace_flag(paths):
    home, _ = paths
    app = await runtime(home, home)
    try:
        shell, notes = commands(app)
        before = app.session.last_seq
        assert await shell.run("/checkpoint ordinary")
        assert "project" in notes[-1].lower()
        assert app.session.last_seq == before
        assert not app.agent.timelines.index.database.exists()
        assert await shell.run("/checkpoint --whole-workspace named home")
        assert notes[-1].startswith("Saved checkpoint ")
        assert app.agent.timelines.index.graph(app.session.id)["nodes"][0]["label"] == "named home"
    finally:
        await app.close()


@pytest.mark.parametrize("resume", [False, True])
async def test_desktop_history_does_not_trigger_a_snapshot_before_hi(paths, resume, monkeypatch):
    home, _ = paths
    desktop = home / "Desktop"
    desktop.mkdir()
    first = await runtime(home, desktop)
    try:
        point = await first.agent.save_timeline_checkpoint("Desktop", whole_workspace=True)
        session = first.session.id
    finally:
        await first.close()

    options = {"session_id": session, "action": "resume"} if resume else {}
    app = await runtime(home, desktop, ["Hello"], **options)
    try:
        recorder = app.agent.timelines

        def unexpected_save(*args):
            pytest.fail("A prompt must not capture the whole Desktop")

        monkeypatch.setattr(recorder.index, "save", unexpected_save)
        assert (await app.send("hi"))["stop"] == "completed"
        assert len(app.agent.provider.requests()) == 1
        assert recorder.index.branch(session)["head"] == point
        with pytest.raises(GearFifthError, match="whole-workspace"):
            await recorder.start(idle=True)
    finally:
        await app.close()


async def test_the_desktop_guard_applies_to_a_symlink(paths):
    from gearfifth.timelines import TimelineRecorder

    home, _ = paths
    desktop = home / "Desktop"
    desktop.mkdir()
    alias = home / "Desktop shortcut"
    alias.symlink_to(desktop, target_is_directory=True)
    app = await runtime(home, desktop)
    try:
        assert TimelineRecorder(app.session, alias, home=home).broad_scope == "your Desktop folder"
    finally:
        await app.close()


async def test_desktop_subproject_keeps_automatic_checkpoints(paths):
    home, _ = paths
    project = home / "Desktop" / "project"
    project.mkdir(parents=True)
    app = await runtime(home, project)
    try:
        await app.agent.timelines.start(idle=True)
    finally:
        await app.close()
    again = await runtime(home, project, ["Hello"])
    try:
        assert (await again.send("hi"))["stop"] == "completed"
        assert again.agent.timelines.tree
    finally:
        await again.close()


async def test_closing_runtime_retains_writer_until_manual_capture_finishes(paths, monkeypatch):
    home, project = paths
    app = await runtime(home, project)
    rec = app.agent.timelines
    ready, release = threading.Event(), threading.Event()
    save = rec.index.save

    def held(*args):
        ready.set()
        assert release.wait(5)
        return save(*args)

    monkeypatch.setattr(rec.index, "save", held)
    saving = asyncio.create_task(app.agent.save_timeline_checkpoint("before close"))
    try:
        assert await asyncio.to_thread(ready.wait, 5)
        closing = asyncio.create_task(app.close())
        await asyncio.sleep(0)
        assert not closing.done() and session_open_elsewhere(app.session.path)
        release.set()
        point = await saving
        await closing
        assert not session_open_elsewhere(app.session.path)
        assert rec.index.graph(app.session.id)["nodes"][0]["id"] == point
    finally:
        release.set()
        await asyncio.gather(saving, return_exceptions=True)
        await app.close()
