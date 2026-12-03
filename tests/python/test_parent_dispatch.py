"""All model roles stop before dispatch and preserve the actual attempt boundary."""

import asyncio

import pytest
from test_core import answer, call, setup
from test_worker_dispatch import ObservedLock

from gearfifth.core.team_worker import RequestBudget, SerializedProvider
from gearfifth.protocol import GearFifthError


@pytest.mark.parametrize("review", [False, True])
@pytest.mark.parametrize("memory", ["disabled", "denied"])
async def test_stop_during_steering_never_dispatches(tmp_path, review, memory):
    agent, provider, session, _, _ = setup(
        tmp_path, [answer("Must not run")], automatic_memory={"enabled": memory == "denied"}
    )
    if memory == "denied":
        agent.policy.set_denied_tools({"session_memory"})
    entered, release = asyncio.Event(), asyncio.Event()

    async def sink(event):
        kind = event.get("kind", event)
        if kind["type"] == "user_message":
            await agent.steer("Only inspect")
        elif kind["type"] == "steering_applied":
            entered.set()
            await release.wait()

    agent.event_sink = sink
    task = asyncio.create_task(agent.review("Inspect") if review else agent.run_task("Inspect"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not provider.requests
        agent._task_cancel.set()
        release.set()
        report = await asyncio.wait_for(task, 2)
        assert not provider.requests
        assert report["stop"] == "cancelled"
        assert report["model_calls"] == 0 and report["usage"] == {}
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.parametrize("review", [False, True])
async def test_stop_during_budget_progress_never_dispatches(tmp_path, review):
    agent, provider, session, _, _ = setup(tmp_path, [answer("Must not run")])

    async def on_progress(budget):
        if budget.used:
            agent._task_cancel.set()

    budget = RequestBudget(1, on_progress=on_progress)
    agent.request_budget = budget
    try:
        report = await (agent.review("Inspect") if review else agent.run_task("Inspect"))
        assert not provider.requests
        assert budget.used == budget.completed == 0 and budget.usage == {}
        assert report["model_calls"] == 0 and report["usage"] == {}
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


async def test_nested_helper_guard_preserves_actual_dispatch_evidence(tmp_path):
    agent, provider, session, _, _ = setup(
        tmp_path,
        [call("task", {"prompt": "Inspect"}), answer("Must not run")],
        helper_requests=2,
    )
    lock = ObservedLock()
    agent.provider = SerializedProvider(provider, lock)

    async def sink(event):
        if event.get("type") == "helper_activity":
            await lock.acquire()

    agent.event_sink = sink
    task = asyncio.create_task(agent.run_task("Use helper"))
    try:
        await asyncio.wait_for(lock.queued.wait(), 2)
        assert len(provider.requests) == 1
        agent._task_cancel.set()
        report = await asyncio.wait_for(task, 2)
        helper = next(
            row["kind"] for row in session.events if row["kind"]["type"] == "helper_finished"
        )
        assert len(provider.requests) == report["model_calls"] == 1
        assert helper["requests"] == 0 and helper["usage"] == {}
    finally:
        if lock.locked():
            lock.release()
        if not task.done():
            agent._task_cancel.set()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        await agent.tools.close()
        session.close()


async def test_nested_guard_rechecks_outer_source_after_inner_lock_wait(tmp_path):
    agent, provider, session, _, _ = setup(tmp_path, [answer("Must not run")])
    lock = ObservedLock()
    await lock.acquire()
    active = True

    def source_check():
        if not active:
            raise GearFifthError("policy_denied", "Source disabled during queue wait")

    agent.provider = SerializedProvider(
        SerializedProvider(provider, lock), asyncio.Lock(), source_check=source_check
    )
    agent.request_budget = budget = RequestBudget(1)
    running = asyncio.create_task(agent.run_task("Inspect"))
    try:
        await asyncio.wait_for(lock.queued.wait(), 2)
        assert not provider.requests
        active = False
        lock.release()
        report = await asyncio.wait_for(running, 2)
        assert not provider.requests
        assert report["stop"] == "provider_error"
        assert any("disabled" in text for text in report["unresolved"])
        assert report["model_calls"] == 0 and report["usage"] == {}
        assert budget.used == budget.completed == 0 and budget.usage == {}
    finally:
        if lock.locked():
            lock.release()
        await asyncio.gather(running, return_exceptions=True)
        agent.close()
        await agent.tools.close()
        session.close()


async def test_repeated_wrapper_lock_is_acquired_once(tmp_path):
    agent, provider, session, _, _ = setup(tmp_path, [answer("Completed")])
    lock = asyncio.Lock()
    agent.provider = SerializedProvider(SerializedProvider(provider, lock), lock)
    try:
        report = await asyncio.wait_for(agent.run_task("Inspect"), 2)
        assert report["stop"] == "completed"
        assert len(provider.requests) == report["model_calls"] == 1
        assert not lock.locked()
    finally:
        agent.close()
        await agent.tools.close()
        session.close()
