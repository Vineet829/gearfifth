"""Control one explicitly opened branch through a real local socket."""

import asyncio
import multiprocessing
from pathlib import Path

import pytest
from test_timelines import runtime, writing

from gearfifth.config import default_config
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider
from gearfifth.runtime import RuntimeFactories, open_runtime


class WaitingProvider(ScriptedProvider):
    def __init__(self, ready, release, replies):
        super().__init__(replies)
        self.ready, self.release = ready, release

    async def stream(self, request, cancel=None):
        self.ready.set()
        while not self.release.is_set() and not (cancel and cancel.is_set()):
            await asyncio.sleep(0.01)
        async for event in super().stream(request, cancel):
            yield event


async def gating_runtime(home, project, ready, release, *, child=None):
    provider = WaitingProvider(
        ready, release, [writing("write-test", "only-here", "selected"), "Finished"]
    )
    return await open_runtime(
        {**default_config(), "mode": "build", "approval": "auto"},
        project,
        home=home,
        factories=RuntimeFactories(provider=lambda *args, **kwargs: provider),
        **({"session_id": child, "action": "resume"} if child else {}),
    )


def remote(home, project, child, ready, release, finished, exit_now):
    async def run():
        live = await gating_runtime(Path(home), Path(project), ready, release, child=child)
        try:
            result = await live.send("Write the file in this timeline.")
            assert result["stop"] == "completed"
            finished.set()
            while not exit_now.is_set():
                await asyncio.sleep(0.01)
        finally:
            await live.close()

    asyncio.run(run())


async def live_heads(rec):
    graph = await asyncio.to_thread(rec.index.graph, rec.session.id)
    return {h["session"]: h.get("live") for h in (await rec.live_heads(graph))["heads"]}


async def wait_for_state(rec, session, state):
    async with asyncio.timeout(8):
        while True:
            live = (await live_heads(rec)).get(session)
            if live and live["state"] == state:
                return live
            await asyncio.sleep(0.015)


async def test_parallel_process_can_hold_step_and_resume_only_the_selected_timeline(
    tmp_path, monkeypatch
):
    home = tmp_path / "h"
    project = home / ("project-with-a-long-path-" * 3)
    project.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    started, release_parent = asyncio.Event(), asyncio.Event()
    primary = await gating_runtime(home, project, started, release_parent)
    rec = primary.agent.timelines
    ctx = multiprocessing.get_context("spawn")
    ready, release, finished, exit_now = [ctx.Event() for _ in range(4)]
    worker = parent_task = None
    try:
        assert rec.control is None
        checkpoint = await primary.agent.save_timeline_checkpoint("Start")
        child = rec.index.fork(primary.session.id, checkpoint)
        assert (await live_heads(rec))[child] is None
        parent_task = asyncio.create_task(primary.send("Wait in the original timeline."))
        await asyncio.wait_for(started.wait(), 5)
        worker = ctx.Process(
            target=remote, args=(home, project, child, ready, release, finished, exit_now)
        )
        worker.start()
        assert await asyncio.to_thread(ready.wait, 10)
        child_state = await wait_for_state(rec, child, "running")
        task, instance = child_state["task_seq"], child_state["instance"]
        parent_state = (await live_heads(rec))[primary.session.id]
        assert parent_state["state"] == "running" and parent_state["instance"] != instance
        assert rec.control._path(child).stat().st_mode & 0o077 == 0
        for wrong, old in [(task + 10, instance), (task, "0" * 32)]:
            with pytest.raises(GearFifthError, match="changed"):
                await rec.control_timeline(child, "hold", wrong, old)
        assert (await wait_for_state(rec, child, "running")) == child_state
        ack = await rec.control_timeline(child, "hold", task, instance)
        assert ack["state"] == "holding" and ack["message"]
        release.set()
        await wait_for_state(rec, child, "held")
        workspace = Path(rec.index.branch(child)["workspace"])
        assert not (workspace / "only-here").exists()
        assert (await rec.control_timeline(child, "step", task, instance))["message"]
        await wait_for_state(rec, child, "held")
        assert (workspace / "only-here").read_text() == "selected"
        assert not (project / "only-here").exists()
        assert (await live_heads(rec))[primary.session.id] == parent_state
        assert not primary.agent.holds.requested
        assert (await rec.control_timeline(child, "resume", task, instance))["message"]
        assert await asyncio.to_thread(finished.wait, 5)
        await wait_for_state(rec, child, "idle")
        with pytest.raises(GearFifthError, match="changed"):
            await rec.control_timeline(child, "hold", task, instance)
        exit_now.set()
        await asyncio.to_thread(worker.join, 5)
        assert worker.exitcode == 0
        assert (await live_heads(rec))[child] is None
        assert not rec.control._path(child).exists()
    finally:
        release_parent.set()
        release.set()
        exit_now.set()
        if worker is not None and worker.is_alive():
            worker.terminate()
            await asyncio.to_thread(worker.join, 5)
        if parent_task is not None:
            await asyncio.gather(parent_task, return_exceptions=True)
        await primary.close()


async def test_cross_family_requests_and_all_commands_during_approval_are_refused(
    paths_for_control,
):
    home, project = paths_for_control
    root = await runtime(home, project)
    rec = root.agent.timelines
    target = outsider = task = None
    opened, answer = asyncio.Event(), asyncio.Event()

    async def approver(_):
        opened.set()
        await answer.wait()
        return {"decision": "reject"}

    try:
        point = await root.agent.save_timeline_checkpoint()
        child = rec.index.fork(root.session.id, point)
        target = await runtime(
            home,
            project,
            [writing("edit", "unapproved", "no"), "Done"],
            session_id=child,
            action="resume",
            approver=approver,
            config={**default_config(), "mode": "build", "approval": "always"},
        )
        outsider = await runtime(home, project)
        await outsider.agent.save_timeline_checkpoint("Other family")
        task = asyncio.create_task(target.send("Write a file after confirmation."))
        await asyncio.wait_for(opened.wait(), 5)
        waiting = await wait_for_state(rec, child, "waiting")
        seq, nonce = waiting["task_seq"], waiting["instance"]
        for command in ("hold", "resume", "step", "stop"):
            with pytest.raises(GearFifthError, match="approval"):
                await rec.control_timeline(child, command, seq, nonce)
        with pytest.raises(GearFifthError, match="this timeline graph"):
            await outsider.agent.timelines.control_timeline(child, "stop", seq, nonce)
        assert not (target.workspace / "unapproved").exists()
        assert target.question_open() and not target.agent.holds.requested
        answer.set()
        await task
        await target.close()
        target = await runtime(home, project, session_id=child, action="resume")
        reopened = await wait_for_state(rec, child, "idle")
        assert reopened["instance"] != nonce
        with pytest.raises(GearFifthError, match="changed"):
            await rec.control_timeline(child, "stop", seq, nonce)
    finally:
        answer.set()
        if task:
            await asyncio.gather(task, return_exceptions=True)
        if target:
            await target.close()
        if outsider:
            await outsider.close()
        await root.close()


async def test_cancel_pending_hold_then_stop_a_specific_live_child(paths_for_control):
    home, project = paths_for_control
    root = await runtime(home, project)
    rec = root.agent.timelines
    target = task = None
    ready, release = asyncio.Event(), asyncio.Event()
    try:
        point = await root.agent.save_timeline_checkpoint()
        child = rec.index.fork(root.session.id, point)
        target = await gating_runtime(home, project, ready, release, child=child)
        task = asyncio.create_task(target.send("Stop before writing."))
        await asyncio.wait_for(ready.wait(), 5)
        status = await wait_for_state(rec, child, "running")
        args = (status["task_seq"], status["instance"])
        assert (await rec.control_timeline(child, "hold", *args))["state"] == "holding"
        assert (await rec.control_timeline(child, "resume", *args))["state"] == "running"
        assert not target.agent.holds.requested
        ack = await rec.control_timeline(child, "stop", *args)
        assert ack["state"] == "stopping"
        assert (await task)["stop"] == "cancelled"
        assert not (target.workspace / "only-here").exists()
        assert (await live_heads(rec))[root.session.id]["state"] == "idle"
    finally:
        release.set()
        if task is not None:
            await asyncio.gather(task, return_exceptions=True)
        if target is not None:
            await target.close()
        await root.close()


@pytest.fixture
def paths_for_control(tmp_path, monkeypatch):
    home, project = tmp_path / "home", tmp_path / "project"
    home.mkdir()
    project.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home, project
