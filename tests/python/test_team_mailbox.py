"""Real team workers receive bounded human messages before choosing more actions."""

import asyncio
import json

import pytest
from test_core import answer, call, setup
from test_teams import tasks, workers

from gearfifth.core.history import Conversation
from gearfifth.protocol import GearFifthError
from gearfifth.session import load


def pause_first(provider):
    entered, release = asyncio.Event(), asyncio.Event()
    stream = provider.stream

    async def paused(request, cancel=None):
        if not entered.is_set():
            entered.set()
            await release.wait()
        async for event in stream(request, cancel):
            yield event

    provider.stream = paused
    return entered, release


async def test_worker_waiting_for_the_shared_provider_uses_its_turn_for_the_correction(tmp_path):
    agent, provider, session, _, _ = setup(
        tmp_path, [], teams={"enabled": True, "max_workers": 2, "max_requests": 2}
    )
    waiting, release = asyncio.Event(), asyncio.Event()

    class SharedLock(asyncio.Lock):
        async def acquire(self):
            if self.locked():
                waiting.set()
            return await super().acquire()

    agent.teams.provider_lock = SharedLock()
    requests = []

    async def stream(request, cancel=None):
        text = json.dumps(request["messages"])
        requests.append(text)
        if len(requests) == 1:
            await release.wait()
        for value in answer("Revised" if "Use the new brief" in text else "Original"):
            yield value

    provider.stream = stream
    task = asyncio.create_task(agent.run_team(tasks("first.txt", "second.txt")))
    try:
        await asyncio.wait_for(waiting.wait(), 3)
        waiting_worker = "worker1" if "Update first.txt" in requests[0] else "worker0"
        receipt = await agent.steer("Use the new brief", worker=waiting_worker)
        release.set()
        result = await asyncio.wait_for(task, 3)
        assert result["requests"] == len(requests) == 2
        assert result["state"] == "ready" and result["changes"] == []
        assert "Use the new brief" in requests[1]
        worker = next(row for row in result["subagents"] if row["name"] == waiting_worker)
        assert worker["summary"] == "Revised"
        assert result["messages"] == [
            {"seq": receipt["seq"], "delivery": {waiting_worker: "applied"}}
        ]
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        session.close()


async def test_broadcast_reaches_all_running_workers_and_blocks_stale_writes(tmp_path):
    task_list = tasks("a", "b")
    agent, parent, session, workspace, _ = setup(
        tmp_path,
        [call("team", {"tasks": task_list}), answer("Adjusted parent")],
        teams={"enabled": True, "max_workers": 2},
    )
    for path in ("a", "b"):
        (workspace / path).write_text("old")
    children = workers(
        agent,
        *[
            [call("write", {"path": path, "content": "STALE"}), answer("Read only now")]
            for path in ("a", "b")
        ],
    )
    pauses = [pause_first(provider) for provider in children]
    task = asyncio.create_task(agent.run_task("Delegate the changes"))
    try:
        await asyncio.wait_for(asyncio.gather(*(entered.wait() for entered, _ in pauses)), 2)
        result = await agent.steer("Do not change any files. Explain them instead.")
        assert set(result["subagents"]) == {"worker0", "worker1"}
        for _, release in pauses:
            release.set()
        report = await asyncio.wait_for(task, 3)
        assert report["stop"] == "completed"
        assert all(
            "Explain them instead" in json.dumps(p.requests[-1]) for p in [parent, *children]
        )
        status = agent.team_status(result["team"])
        assert status["changes"] == [] and status["state"] == "ready"
        assert status["messages"] == [
            {"seq": result["seq"], "delivery": {"worker0": "applied", "worker1": "applied"}}
        ]
        assert all((workspace / path).read_text() == "old" for path in ("a", "b"))
        assert Conversation.from_events(session.events).messages == agent.conversation.messages
        assert report["model_calls"] == 6
        assert agent.teams.mailbox.manifest is None
    finally:
        for _, release in pauses:
            release.set()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        session.close()


async def test_targeted_correction_waits_for_dependency_without_leaking_to_other_workers(tmp_path):
    task_list = tasks("a", "b")
    task_list[1]["depends_on"] = ["worker0"]
    agent, _, session, _, _ = setup(tmp_path, [], teams={"enabled": True})
    children = workers(agent, [answer("Predecessor done")], [answer("Targeted worker done")])
    entered, release = pause_first(children[0])
    task = asyncio.create_task(agent.run_team(task_list))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        receipt = await agent.steer("Use the revised details TARGET_ONLY", worker="worker1")
        assert receipt["subagents"] == ["worker1"]
        assert agent.team_status(receipt["team"])["messages"][0]["delivery"] == {
            "worker1": "queued"
        }
        release.set()
        result = await asyncio.wait_for(task, 3)
        assert result["state"] == "ready"
        assert "TARGET_ONLY" not in json.dumps(children[0].requests)
        assert "TARGET_ONLY" in json.dumps(children[1].requests[0])
        assert result["messages"][0]["delivery"] == {"worker1": "applied"}
        assert "TARGET_ONLY" not in json.dumps(agent.conversation.messages)
        durable = load(session.path)
        assert any(e["kind"]["type"] == "team_message" for e in durable["events"])
        with pytest.raises(GearFifthError, match="No running"):
            await agent.steer("too late", worker="worker1")
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        session.close()


async def test_blocked_recipient_records_undelivered_without_replaying_it(tmp_path):
    task_list = tasks("a", "b")
    task_list[1]["depends_on"] = ["worker0"]
    agent, _, session, _, _ = setup(tmp_path, [], teams={"enabled": True, "max_requests": 1})
    children = workers(agent, [answer("Predecessor done")])
    entered, release = pause_first(children[0])
    task = asyncio.create_task(agent.run_team(task_list))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        receipt = await agent.steer("Do not lose this correction", worker="worker1")
        release.set()
        result = await asyncio.wait_for(task, 3)
        assert result["messages"] == [
            {"seq": receipt["seq"], "delivery": {"worker1": "undelivered"}}
        ]
        assert agent.team_status(result["id"])["messages"] == result["messages"]
        assert len(children[0].requests) == 1
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        session.close()


async def test_mailbox_validates_recipients_and_combined_allowance_before_acceptance(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [], teams={"enabled": True})
    children = workers(agent, [answer(), answer()])
    entered, release = pause_first(children[0])
    task = asyncio.create_task(agent.run_team(tasks("a")))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        before = len(session.events)
        for name, text in [
            ("missing", "hello"),
            ("bad worker", "hello"),
            ("worker0", " "),
            ("worker0", "x" * 8193),
        ]:
            with pytest.raises(GearFifthError):
                await agent.steer(text, worker=name)
        assert len(session.events) == before
        for _ in range(8):
            await agent.steer("x" * 8192, worker="worker0")
        before = len(session.events)
        with pytest.raises(GearFifthError, match="allowance"):
            await agent.steer("one more", worker="worker0")
        assert len(session.events) == before
        release.set()
        assert (await asyncio.wait_for(task, 3))["state"] == "ready"
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        session.close()


async def test_targeted_update_retires_pending_worker_approval(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [], teams={"enabled": True})
    children = workers(agent, [call("write", {"path": "a", "content": "bad"}), answer("Adjusted")])
    waiting, retired = asyncio.Event(), asyncio.Event()

    async def approve(request):
        if request["action"]["call"]["name"] == "team":
            return True
        waiting.set()
        try:
            await asyncio.Event().wait()
        finally:
            retired.set()

    agent.approver = approve
    task = asyncio.create_task(agent.run_team(tasks("a")))
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        await agent.steer("Do not write", worker="worker0")
        result = await asyncio.wait_for(task, 3)
        assert retired.is_set() and result["changes"] == []
        assert "Do not write" in json.dumps(children[0].requests[-1])
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        session.close()


async def test_worker_gate_is_reserved_before_parent_event_publication_finishes(tmp_path):
    task_list = tasks("a")
    agent, _, session, _, _ = setup(
        tmp_path, [call("team", {"tasks": task_list}), answer()], teams={"enabled": True}
    )
    (child,) = workers(agent, [call("write", {"path": "a", "content": "STALE"}), answer()])
    entered, release = pause_first(child)
    publishing, publish = asyncio.Event(), asyncio.Event()

    async def event_sink(event):
        if event.get("kind", {}).get("type") == "user_steering":
            publishing.set()
            await publish.wait()

    agent.event_sink = event_sink
    task = asyncio.create_task(agent.run_task("Delegate"))
    update = None
    try:
        await asyncio.wait_for(entered.wait(), 2)
        update = asyncio.create_task(agent.steer("Inspect only"))
        await asyncio.wait_for(publishing.wait(), 2)
        release.set()
        assert (await asyncio.wait_for(task, 3))["stop"] == "completed"
        assert agent.team_status()["teams"][0]["changes"] == []
        assert "Inspect only" in json.dumps(child.requests[-1])
        publish.set()
        assert (await update)["accepted"]
    finally:
        release.set()
        publish.set()
        await asyncio.gather(task, *([update] if update else []), return_exceptions=True)
        agent.close()
        session.close()


async def test_accepted_message_is_recovered_if_manifest_save_is_interrupted(tmp_path):
    from gearfifth.core.team_mailbox import TeamMailbox

    agent, _, session, _, _ = setup(tmp_path, [], teams={"enabled": True})
    (child,) = workers(agent, [answer(), answer()])
    entered, release = pause_first(child)
    task = asyncio.create_task(agent.run_team(tasks("a")))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        # Journal acceptance is durable before save_mailbox commits the new manifest.
        kind = agent.teams.mailbox.address(
            {"type": "team_message", "text": "Correction", "by": "user"}, "worker0"
        )
        accepted = await agent._record(kind)
        stored = agent.teams.store.load(kind["team"])
        assert not stored.get("messages")
        recovered = TeamMailbox.receipts(session.events, kind["team"], [], "interrupted")
        assert recovered == [{"seq": accepted["seq"], "delivery": {"worker0": "unknown"}}]
        release.set()
        result = await asyncio.wait_for(task, 3)
        assert result["messages"][0]["delivery"] == {"worker0": "applied"}
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        session.close()


async def test_correction_during_staging_returns_to_parent_before_starting_workers(
    tmp_path, monkeypatch
):
    from test_inspection import PausedRead

    agent, provider, session, _, _ = setup(
        tmp_path,
        [call("team", {"tasks": tasks("a")}), answer("Updated plan")],
        teams={"enabled": True},
    )
    created = []
    agent.provider_factory = lambda: created.append(True)
    paused = PausedRead(agent.teams._snapshot)
    monkeypatch.setattr(agent.teams, "_snapshot", paused)
    task = asyncio.create_task(agent.run_task("Delegate"))
    try:
        await asyncio.wait_for(paused.started.wait(), 2)
        await agent.steer("Do not delegate this task")
        paused.release.set()
        assert (await asyncio.wait_for(task, 3))["stop"] == "completed"
        assert not created and not agent.team_status()["teams"]
        assert "Do not delegate" in json.dumps(provider.requests[-1])
    finally:
        paused.release.set()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        session.close()
