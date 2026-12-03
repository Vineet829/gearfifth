"""Compaction dispatch, bounded retries and durable conversation history."""

import asyncio
import copy
import re
from contextlib import asynccontextmanager

import pytest
from test_core import call, setup

from gearfifth.core.history import Conversation
from gearfifth.core.team_worker import RequestBudget
from gearfifth.protocol import GearFifthError, recorded_attempt
from gearfifth.providers.scripted import ScriptedProvider, text_reply
from gearfifth.session import Session


class BorrowedProvider(ScriptedProvider):
    def __init__(self, replies):
        super().__init__(replies)
        self.closed = 0

    async def close(self):
        self.closed += 1


def metered_reply(text):
    reply = text_reply(text)
    reply.insert(-1, {"type": "usage", "usage": {"input_tokens": 11, "output_tokens": 3}})
    return reply


@asynccontextmanager
async def compaction_agent(tmp_path, replies=()):
    agent, _, session, _, _ = setup(tmp_path, [], model_role="editor")
    provider = BorrowedProvider([metered_reply("Prior evidence. " * 500), *replies])
    agent.provider = provider
    try:
        assert (await agent.run_task("Remember this evidence"))["stop"] == "completed"
        yield agent, provider, session
    finally:
        agent.close()
        await agent.tools.close()
        session.close()
        assert provider.closed == 0, "The Agent borrows its configured provider"


def after(session, start, kind):
    return [event["kind"] for event in session.events[start:] if event["kind"]["type"] == kind]


def result_blocks(request):
    return [
        block
        for message in request["messages"]
        for block in message["content"]
        if block["type"] == "tool_result"
    ]


@pytest.mark.parametrize("manual", [True, False], ids=["manual", "between-tool-rounds"])
async def test_summary_retry_excerpts_only_large_eligible_results_and_replays(tmp_path, manual):
    prompt = "Compare the reports and list every failed check."
    correction = "Keep the original report filenames."
    paths = ["first.txt", "second.txt", "guided/report.txt", "missing.txt"]
    ids = ["first", "second", "guided", "missing"]
    calls = [
        {"type": "tool_use", "id": call_id, "name": "read", "arguments": {"path": path}}
        for path, call_id in zip(paths, ids)
    ]
    thinking = {"type": "thinking", "thinking": "Review all reports.", "signature": "sig"}
    round_reply = [
        {"type": "content", "blocks": [thinking, *calls]},
        {"type": "usage", "usage": {"input_tokens": 96_000, "output_tokens": 100}},
        {"type": "done", "stop": {"kind": "tool_use"}},
    ]

    def summarize(request):
        size = sum(len(b["output"].encode()) for b in result_blocks(request))
        if size > 28_000:
            return [GearFifthError("provider_context_too_long", "Reports exceed available space")]
        return metered_reply("Compared the reports. The missing report still needs attention.")

    agent, provider, session, work, _ = setup(
        tmp_path, [round_reply, summarize, summarize, metered_reply("Done")]
    )
    (work / "guided").mkdir()
    (work / "guided/AGENTS.md").write_text("Always check the report footer.")
    for path in paths[:3]:
        (work / path).write_text(f"BEGIN {path}\n" + "中é" * 3200 + f"\nEND {path}\n")

    async def correct(envelope):
        if envelope.get("kind", {}).get("type") == "user_message":
            await agent.steer(correction)

    agent.event_sink = correct
    try:
        if manual:
            agent.limits["max_turns"] = 1
            assert (await agent.run_task(prompt))["stop"] == "turn_limit"
            await agent.compact(focus="Preserve failure details")
        else:
            report = await agent.run_task(prompt)
            assert report["stop"] == "completed" and report["final_text"] == "Done"
        assert len(provider.requests) == (3 if manual else 4)
        full, retry = provider.requests[1:3]
        originals, excerpts = result_blocks(full), result_blocks(retry)
        assert [b["call_id"] for b in originals] == ids
        assert any(thinking in msg["content"] for msg in full["messages"])
        expected = copy.deepcopy(full)
        for path, original, shortened in zip(paths[:2], result_blocks(expected), excerpts):
            text = shortened["output"]
            assert f"BEGIN {path}" in text and f"END {path}" in text
            head, omitted, tail = re.split(r"\n\[[^\n]*?(\d+) bytes[^\n]*\]\n", text)
            output = original["output"]
            assert output.startswith(head) and output.endswith(tail)
            assert int(omitted) == len(output.encode()) - len((head + tail).encode())
            assert len(text.encode()) < len(output.encode()) // 2
            original["output"] = text
        assert retry == expected
        assert "Always check the report footer." in excerpts[2]["output"]
        assert excerpts[3]["is_error"]
        (compacted,) = after(session, 0, "conversation_compacted")
        assert compacted["by"] == ("user" if manual else "system")
        assert compacted["usage"]["coverage"]["attempts"] == 2
        restored_messages = agent.conversation.messages
        retained = restored_messages[0]["content"][0]["text"]
        assert retained.index(prompt) < retained.index(correction)
    finally:
        agent.close()
        await agent.tools.close()
        session.close()

    with Session(session.directory, session.id, resume=True) as restored:
        assert Conversation.from_events(restored.events).messages == restored_messages
        saved = {
            k["result"]["call_id"]: k["result"]["output"]
            for k in after(restored, 0, "tool_finished")
        }
        for original in originals[:2]:
            assert saved[original["call_id"]] == original["output"]


@pytest.mark.parametrize("repeat_read", [False, True], ids=["retry-rejected", "delta-base"])
async def test_failed_tool_summary_preserves_history_and_only_retries_reduced_input(
    tmp_path, repeat_read
):
    overflow = [GearFifthError("provider_context_too_long", "Summary exceeds the window")]
    first = call("read", {"path": "report.txt"}, "first")
    rounds = [first]
    if repeat_read:
        rounds.append(call("read", {"path": "report.txt"}, "repeated"))
    agent, provider, session, work, _ = setup(tmp_path, [*rounds, overflow, overflow])
    (work / "report.txt").write_text("measurements " * 1000)
    agent.limits["max_turns"] = len(rounds)
    try:
        assert (await agent.run_task("Inspect report.txt."))["stop"] == "turn_limit"
        before = copy.deepcopy(agent.conversation.messages)
        start = len(session.events)
        with pytest.raises(GearFifthError) as failure:
            await agent.compact()
        assert failure.value.code == "provider_context_too_long"
        summaries = provider.requests[len(rounds) :]
        if repeat_read:
            assert len(summaries) == 1
            assert "Same output as call first" in result_blocks(summaries[0])[1]["output"]
        else:
            assert len(summaries) == 2
            assert len(result_blocks(summaries[1])[0]["output"]) < len(
                result_blocks(summaries[0])[0]["output"]
            )
        assert (
            agent.conversation.messages
            == Conversation.from_events(session.events).messages
            == before
        )
        assert not after(session, start, "conversation_compacted")
        (failed,) = after(session, start, "compaction_failed")
        assert failed["usage"]["coverage"]["attempts"] == len(summaries)
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


async def test_manual_compaction_with_preset_stop_never_dispatches_or_changes_history(tmp_path):
    async with compaction_agent(tmp_path, [metered_reply("Must not run")]) as (
        agent,
        provider,
        session,
    ):
        before = copy.deepcopy(agent.conversation.messages)
        start = len(session.events)
        cancel = asyncio.Event()
        cancel.set()
        with pytest.raises(GearFifthError) as failure:
            await agent.compact(cancel=cancel)
        assert failure.value.code == "cancelled"
        assert len(provider.requests()) == 1 and provider.remaining() == 1
        assert agent.conversation.messages == before
        usage = after(session, start, "model_usage")
        assert len(usage) == 1 and usage[0]["attempted"] is False and usage[0]["usage"] == {}
        assert usage[0]["error"]["code"] == "cancelled"
        failed = after(session, start, "compaction_failed")
        assert len(failed) == 1 and failed[0]["usage"] == {}
        assert not after(session, start, "conversation_compacted")


async def test_automatic_compaction_with_preset_stop_skips_all_requests(tmp_path):
    async with compaction_agent(tmp_path) as (agent, provider, session):
        agent.context_tokens = 190_000
        start = len(session.events)
        cancel = asyncio.Event()
        cancel.set()
        report = await agent.run_task("Next task", cancel=cancel)
        assert report["stop"] == "cancelled"
        assert report["model_calls"] == 0 and report["usage"] == {}
        assert len(provider.requests()) == 1
        assert not after(session, start, "model_usage")
        assert not after(session, start, "conversation_compacted")


@pytest.mark.parametrize("manual", [True, False])
async def test_compaction_stop_during_reservation_refunds_undispatched_call(tmp_path, manual):
    async with compaction_agent(tmp_path, [metered_reply("Must not run")]) as (
        agent,
        provider,
        session,
    ):
        cancel = asyncio.Event()
        parent = {"model_calls": 0, "usage": {}}
        persisted = []

        async def progress(budget):
            persisted.append((budget.used, budget.completed))
            if budget.used == 1 and budget.completed == 0:
                cancel.set()
                if agent._task_cancel is not None:
                    agent._task_cancel.set()
                await asyncio.sleep(0)

        budget = RequestBudget(1, parent, progress)
        agent.request_budget = budget
        agent.context_tokens = 190_000
        before = copy.deepcopy(agent.conversation.messages)
        start = len(session.events)
        if manual:
            with pytest.raises(GearFifthError) as failure:
                await agent.compact(cancel=cancel)
            assert failure.value.code == "cancelled"
            assert agent.conversation.messages == before
        else:
            report = await agent.run_task("Next task", cancel=cancel)
            assert report["stop"] == "cancelled"
            assert report["model_calls"] == 0 and report["usage"] == {}
            assert agent.conversation.messages[: len(before)] == before
        assert len(provider.requests()) == 1 and provider.remaining() == 1
        assert persisted == [(1, 0), (0, 0)]
        assert budget.used == budget.completed == 0 and budget.usage == {}
        assert parent == {"model_calls": 0, "usage": {}}
        usage = after(session, start, "model_usage")
        assert len(usage) == 1 and usage[0]["attempted"] is False and usage[0]["usage"] == {}
        assert not after(session, start, "conversation_compacted")


async def test_compaction_stop_after_context_failure_prevents_retry_dispatch(tmp_path):
    async with compaction_agent(
        tmp_path,
        [
            GearFifthError("provider_context_too_long", "Context full"),
            metered_reply("Must not run"),
        ],
    ) as (agent, provider, session):
        cancel = asyncio.Event()
        before = copy.deepcopy(agent.conversation.messages)
        start = len(session.events)
        parent = {"model_calls": 0, "usage": {}}
        budget = RequestBudget(2, parent)
        agent.request_budget = budget

        async def event(envelope):
            if envelope.get("kind", {}).get("type") == "model_usage":
                cancel.set()

        agent.event_sink = event
        with pytest.raises(GearFifthError) as failure:
            await agent.compact(cancel=cancel)
        assert failure.value.code == "cancelled"
        assert len(provider.requests()) == 2 and provider.remaining() == 1
        assert agent.conversation.messages == before
        assert budget.used == budget.completed == parent["model_calls"] == 1
        expected = recorded_attempt(None, False)
        assert budget.usage == parent["usage"] == expected
        usage = after(session, start, "model_usage")
        assert len(usage) == 2 and usage[0]["usage"] == expected
        assert usage[1]["attempted"] is False and usage[1]["usage"] == {}
        failed = after(session, start, "compaction_failed")
        assert len(failed) == 1 and failed[0]["usage"] == expected
        assert not after(session, start, "conversation_compacted")


async def test_started_compaction_stop_preserves_partial_usage_and_borrowed_provider(tmp_path):
    async with compaction_agent(tmp_path) as (agent, _, session):
        entered = asyncio.Event()

        class PartialProvider(BorrowedProvider):
            async def stream(self, request, cancel=None):
                self._requests.append(copy.deepcopy(request))
                yield {"type": "usage", "usage": {"input_tokens": 7}}
                entered.set()
                await cancel.wait()
                raise GearFifthError("cancelled", "Stopped after dispatch")

        provider = PartialProvider([])
        agent.provider = provider
        cancel = asyncio.Event()
        before = copy.deepcopy(agent.conversation.messages)
        start = len(session.events)
        parent = {"model_calls": 0, "usage": {}}
        budget = RequestBudget(1, parent)
        agent.request_budget = budget
        running = asyncio.create_task(agent.compact(cancel=cancel))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            cancel.set()
            with pytest.raises(GearFifthError) as failure:
                await asyncio.wait_for(running, 2)
            assert failure.value.code == "cancelled"
            expected = recorded_attempt({"input_tokens": 7}, False)
            assert len(provider.requests()) == 1
            assert budget.used == budget.completed == parent["model_calls"] == 1
            assert budget.usage == parent["usage"] == expected
            assert agent.conversation.messages == before
            usage = after(session, start, "model_usage")
            assert len(usage) == 1 and usage[0]["usage"] == expected
            assert usage[0].get("attempted", True) is True
            assert after(session, start, "compaction_failed")[0]["usage"] == expected
            assert provider.closed == 0
        finally:
            cancel.set()
            await asyncio.gather(running, return_exceptions=True)


async def test_compaction_without_budget_capacity_does_not_dispatch_or_change_history(tmp_path):
    async with compaction_agent(tmp_path, [metered_reply("Must not run")]) as (
        agent,
        provider,
        session,
    ):
        parent = {"model_calls": 0, "usage": {}}
        budget = RequestBudget(0, parent)
        agent.request_budget = budget
        before = copy.deepcopy(agent.conversation.messages)
        start = len(session.events)
        with pytest.raises(GearFifthError) as failure:
            await agent.compact()
        assert failure.value.code == "request_limit"
        assert len(provider.requests()) == 1 and provider.remaining() == 1
        assert agent.conversation.messages == before
        assert budget.used == budget.completed == 0 and budget.usage == {}
        assert parent == {"model_calls": 0, "usage": {}}
        assert after(session, start, "compaction_failed")[0]["usage"] == {}
        assert not after(session, start, "conversation_compacted")


@pytest.mark.parametrize("operation", ["task", "compact", "mode"])
async def test_manual_compaction_serializes_public_session_operations(tmp_path, operation):
    async with compaction_agent(tmp_path) as (agent, _, session):
        entered, release = asyncio.Event(), asyncio.Event()

        class WaitingProvider(BorrowedProvider):
            async def stream(self, request, cancel=None):
                if not entered.is_set():
                    entered.set()
                    await release.wait()
                async for event in super().stream(request, cancel):
                    yield event

        provider = WaitingProvider([metered_reply("Summary"), metered_reply("Next answer")])
        agent.provider = provider
        start = len(session.events)
        running = asyncio.create_task(agent.compact())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            with pytest.raises(GearFifthError):
                if operation == "task":
                    await agent.run_task("Must wait for compaction")
                elif operation == "compact":
                    await agent.compact()
                else:
                    await agent.set_mode("plan")
            assert agent.mode == "build"
            assert not after(session, start, "user_message")
            release.set()
            await asyncio.wait_for(running, 2)
            assert len(provider.requests()) == 1
            assert len(after(session, start, "conversation_compacted")) == 1
            assert (await agent.run_task("Continue after compaction"))["stop"] == "completed"
            assert len(provider.requests()) == 2 and provider.closed == 0
        finally:
            release.set()
            await asyncio.gather(running, return_exceptions=True)


async def test_failed_manual_compaction_releases_session_for_next_task(tmp_path):
    async with compaction_agent(
        tmp_path,
        [GearFifthError("provider_network", "Summary unavailable"), metered_reply("Next answer")],
    ) as (agent, provider, _):
        before = copy.deepcopy(agent.conversation.messages)
        with pytest.raises(GearFifthError) as failure:
            await agent.compact()
        assert failure.value.code == "provider_network"
        assert agent.conversation.messages == before
        assert (await agent.run_task("Continue after failure"))["stop"] == "completed"
        assert len(provider.requests()) == 3


@pytest.mark.parametrize("failure", ["callback", "cancel"])
async def test_initial_event_failure_releases_session_and_cleans_task_watchers(tmp_path, failure):
    agent, provider, session, _, _ = setup(tmp_path, [])
    entered = asyncio.Event()

    async def failing_sink(event):
        entered.set()
        if failure == "callback":
            raise RuntimeError("Initial event delivery failed")
        await asyncio.Event().wait()

    agent.event_sink = failing_sink
    running = asyncio.create_task(agent.run_task("Interrupted startup"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        if failure == "cancel":
            running.cancel()
            with pytest.raises(asyncio.CancelledError):
                await running
        else:
            with pytest.raises(RuntimeError, match="Initial event delivery failed"):
                await running
        assert not provider.requests
        assert not any(
            "Agent.run_task.<locals>.watch" in task.get_coro().__qualname__
            for task in asyncio.all_tasks()
            if not task.done()
        )
        agent.event_sink = None
        assert (await agent.run_task("Retry after startup failure"))["stop"] == "completed"
        assert len(provider.requests) == 1
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(running, return_exceptions=True)
        agent.close()
        await agent.tools.close()
        session.close()
