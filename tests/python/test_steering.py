"""Corrections survive recovery and gate actions chosen before the correction."""

import asyncio
import copy

import pytest
from test_core import answer, call, setup

from gearfifth.core.history import Conversation
from gearfifth.core.team_worker import RequestBudget
from gearfifth.protocol import GearFifthError
from gearfifth.session import load


async def test_correction_during_reservation_preserves_the_last_request_and_its_activity(tmp_path):
    agent, provider, session, _, emitted = setup(tmp_path, [answer("Revised")], model_role="editor")
    entered, release = asyncio.Event(), asyncio.Event()

    async def saving(budget):
        if budget.used and not release.is_set():
            entered.set()
            await release.wait()

    budget = RequestBudget(1, on_progress=saving)
    agent.request_budget = budget
    agent.limits["max_turns"] = 1
    task = asyncio.create_task(agent.run_task("Original brief"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        await agent.steer("Write about the revised subject")
        release.set()
        report = await asyncio.wait_for(task, 2)
        assert report["stop"] == "completed"
        assert (
            report["model_calls"] == len(provider.requests) == budget.used == budget.completed == 1
        )
        assert "revised subject" in str(provider.requests[0]["messages"])
        assert [e["number"] for e in emitted if e.get("type") == "model_request_started"] == [1]
        role_receipts = [e["kind"] for e in session.events if e["kind"]["type"] == "model_usage"]
        assert len(role_receipts) == 1 and role_receipts[0].get("attempted", True)
        assert report["usage"]["coverage"] == {"attempts": 1, "incomplete_attempts": 0}
        assert (
            Conversation.from_events(load(session.path)["events"]).messages
            == agent.conversation.messages
        )
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        session.close()


async def test_correction_during_reply_rejects_stale_tools_and_reaches_next_request(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path, [call("write", {"path": "stale.txt", "content": "bad"}), answer("Adjusted")]
    )
    first = asyncio.Event()
    proceed = asyncio.Event()
    original = provider.stream

    async def stream(request, cancel=None):
        if not provider.requests:
            first.set()
            await proceed.wait()
        async for event in original(request, cancel):
            yield event

    provider.stream = stream
    task = asyncio.create_task(agent.run_task("Create stale.txt"))
    await first.wait()
    accepted = await agent.steer("Do not create the file. Just explain.")
    assert accepted["accepted"]
    proceed.set()
    report = await task
    assert report["stop"] == "completed"
    assert report["model_calls"] == 2
    assert report["usage"]["input_tokens"] == 160
    assert not (workspace / "stale.txt").exists()
    assert "Do not create" in str(provider.requests[-1]["messages"])
    assert any(
        event["kind"].get("error", {}).get("code") == "task_updated" for event in session.events
    )
    assert Conversation.from_events(session.events).messages == agent.conversation.messages
    assert agent.conversation.marks[0]["text"].endswith("Just explain.")
    await agent.rewind()
    assert not agent.conversation.messages
    assert not Conversation.from_events(session.events).messages
    session.close()


async def test_correction_during_approval_cannot_authorize_the_old_write(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path, [call("write", {"path": "a.txt", "content": "bad"}), answer()]
    )

    async def approve(request):
        await agent.steer("Only inspect files")
        return {"decision": "approve", "scope": "once"}

    agent.approver = approve
    assert (await agent.run_task("write a file"))["stop"] == "completed"
    assert not (workspace / "a.txt").exists()
    assert "Only inspect" in str(provider.requests[-1])
    session.close()


async def test_correction_after_final_text_causes_another_reply_and_retains_original_task(tmp_path):
    agent, provider, session, _, _ = setup(tmp_path, [answer("Old answer"), answer("New answer")])
    received = False

    async def event_sink(event):
        nonlocal received
        if event.get("type") == "assistant_delta" and not received:
            received = True
            await agent.steer("Use metric units")

    agent.event_sink = event_sink
    report = await agent.run_task("Calculate")
    assert report["final_text"] == "New answer"
    assert len(agent.conversation.marks) == 1
    assert len(provider.requests) == 2
    assert Conversation.from_events(session.events).messages == agent.conversation.messages
    session.close()


async def test_correction_releases_a_pending_approval_without_waiting_for_an_answer(tmp_path):
    agent, _, session, workspace, _ = setup(
        tmp_path, [call("write", {"path": "a.txt", "content": "bad"}), answer()]
    )
    waiting = asyncio.Event()
    released = asyncio.Event()

    async def approve(request):
        waiting.set()
        try:
            await asyncio.Event().wait()
        finally:
            released.set()

    agent.approver = approve
    task = asyncio.create_task(agent.run_task("write"))
    await asyncio.wait_for(waiting.wait(), 2)
    await agent.steer("Do not write")
    assert (await asyncio.wait_for(task, 2))["stop"] == "completed"
    assert released.is_set() and not (workspace / "a.txt").exists()
    session.close()


async def test_pending_correction_survives_interruption_without_replaying_a_tool(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [answer()])
    await agent.run_task("Original")
    start = next(event for event in session.events if event["kind"]["type"] == "user_message")
    session.append(
        {"type": "user_steering", "task": start["seq"], "text": "Use blue", "by": "user"}
    )
    resumed = Conversation.from_events(load(session.path)["events"])
    assert "Use blue" in str(resumed.messages)
    resumed.compact("Old summary")
    assert "Use blue" in str(resumed.messages)
    session.close()


async def test_correction_bounds_stopping_and_next_task_reset(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [answer(), answer()])
    with pytest.raises(GearFifthError, match="No running task"):
        await agent.steer("not running")
    invalid = ["", "   ", "a\0b", "é" * 4097, None]
    phase = 0

    async def sink(event):
        nonlocal phase
        if event.get("kind", {}).get("type") != "user_message":
            return
        phase += 1
        if phase == 1:
            before = copy.deepcopy(session.events)
            for text in invalid:
                with pytest.raises(GearFifthError):
                    await agent.steer(text)
            assert session.events == before
            for index in range(16):
                await agent.steer(f"Correction {index}")
            with pytest.raises(GearFifthError, match="allowance"):
                await agent.steer("one too many")
        else:
            await agent.steer("New task allowance")

    agent.event_sink = sink
    assert (await agent.run_task("first"))["stop"] == "completed"
    assert (await agent.run_task("second"))["stop"] == "completed"
    assert "New task allowance" in str(agent.conversation.messages)
    session.close()
