"""Public timing receipts for the main model and the exact provider dispatch boundary."""

import asyncio
import json

import pytest
from test_core import Provider, answer, setup

from gearfifth.core.dispatch import SerializedProvider
from gearfifth.protocol import GearFifthError


@pytest.mark.parametrize("result", ["received", "failed", "stopped"])
async def test_request_is_visible_while_waiting_and_retries_have_one_durable_receipt(
    tmp_path, result
):
    agent, _, session, _, _ = setup(tmp_path, [])
    dispatched, release = asyncio.Event(), asyncio.Event()
    emitted = []

    class Waiting(Provider):
        async def stream(self, request, cancel=None):
            yield {"type": "retrying", "attempt": 2, "of": 3, "reason": "private reason"}
            await release.wait()
            if result == "failed":
                raise GearFifthError("provider_connection", "Lookup failed")
            for event in answer():
                yield event

    def sink(event):
        emitted.append(event)
        if event.get("type") == "model_retry":
            dispatched.set()

    agent.provider, agent.event_sink = Waiting([]), sink
    task = asyncio.create_task(agent.run_task("Inspect the workspace"))
    try:
        await asyncio.wait_for(dispatched.wait(), 2)
        notices = [event for event in emitted if event.get("type") == "model_request_started"]
        assert len(notices) == 1 and notices[0]["number"] == 1
        assert not task.done()
        if result == "stopped":
            agent._task_cancel.set()
        else:
            release.set()
        await asyncio.wait_for(task, 2)
        receipts = [kind for event in session.events if "activity" in (kind := event["kind"])]
        assert len(receipts) == 1
        receipt = receipts[0]
        assert (
            receipt["type"]
            == {"received": "assistant_message", "failed": "error", "stopped": "turn_ended"}[result]
        )
        timing = receipt["activity"]
        if result == "stopped":
            (timing,) = timing["model_requests"]
        assert timing["state"] == result
        assert timing["number"] == 1 and timing["requested_ms"] == notices[0]["requested_ms"]
        (retry,) = timing["retries"]
        assert retry["attempt"] == 2 and retry["of"] == 3
        assert timing["requested_ms"] <= retry["at_ms"] <= timing["ended_ms"]
        assert ("first_text_ms" in timing) == (result == "received")
        if result == "received":
            assert retry["at_ms"] <= timing["first_text_ms"] <= timing["ended_ms"]
        assert "private reason" not in json.dumps(timing)
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        await agent.tools.close()
        session.close()


async def test_a_guard_refusal_never_claims_that_the_provider_started(tmp_path):
    agent, provider, session, _, emitted = setup(tmp_path, [answer()])

    def disabled():
        raise GearFifthError("policy_denied", "No active source")

    agent.provider = SerializedProvider(provider, asyncio.Lock(), source_check=disabled)
    try:
        report = await agent.run_task("Start if available")
        assert report["model_calls"] == 0 and not provider.requests
        assert not any(event.get("type") == "model_request_started" for event in emitted)
        assert not any("activity" in event["kind"] for event in session.events)
    finally:
        agent.close()
        await agent.tools.close()
        session.close()
