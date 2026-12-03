"""Helpers revalidate dispatch without charging requests that never started."""

import asyncio
import time
from contextlib import asynccontextmanager

import pytest
from test_core import Provider, answer, call, setup
from test_plugins import bundle

from gearfifth.activity import ActivityModel
from gearfifth.plugins import PluginSnapshot, PluginStore
from gearfifth.protocol import GearFifthError


class BorrowedProvider(Provider):
    def __init__(self, replies):
        super().__init__(replies)
        self.closed = 0

    async def close(self):
        self.closed += 1


@asynccontextmanager
async def helper(tmp_path, *, named=True, replies=None, routed=True):
    args = {"prompt": "Find current evidence"}
    if named:
        args["profile"] = "audit-kit:auditor"
    agent, _, session, work, _ = setup(
        tmp_path,
        [],
        helper_requests=4,
        model_roles={"subagent": {"model": "test", "effort": "low"}} if routed else {},
    )
    provider = BorrowedProvider(
        [call("task", args), *(replies if replies is not None else [answer()]), answer()]
    )
    agent.provider = provider
    source = bundle(tmp_path / "bundle", capabilities=["agents"], skills=[], mcp_servers={})
    store = PluginStore(tmp_path / "home", work)
    review = store.review(source)
    store.install(source, review["sha256"])
    store.enable("audit-kit", review["sha256"])
    agent.plugins = agent.profiles.plugins = PluginSnapshot(store)
    agent.profiles.reload()
    try:
        yield agent, provider, session, work, store
    finally:
        agent.close()
        await agent.tools.close()
        session.close()
        assert provider.closed == 0, "The helper borrows its provider from the parent"


def kinds(session, kind):
    return [event["kind"] for event in session.events if event["kind"]["type"] == kind]


@pytest.mark.parametrize("routed", [False, True])
async def test_nested_tools_are_visible_before_results_and_reopen_at_their_recorded_times(
    tmp_path, routed
):
    batch = [
        call("read", {"path": "evidence.txt"}, "read-child")[0],
        call("grep", {"pattern": "PRIVATE_PATTERN", "path": "evidence.txt"}, "search-child")[0],
        *call("write", {"path": "blocked.txt", "content": "PRIVATE_CONTENT"}, "blocked-child"),
    ]
    async with helper(
        tmp_path, named=False, replies=[batch, answer("Finished")], routed=routed
    ) as (
        agent,
        _,
        session,
        work,
        _,
    ):
        (work / "evidence.txt").write_text("PRIVATE_FILE_CONTENTS")
        inside, release = asyncio.Event(), asyncio.Event()
        notices, preparations, live = [], [], ActivityModel()

        def sink(event):
            if event.get("type") == "helper_tool_progress":
                notices.append(event)
            if event.get("type") == "helper_activity" and "request_number" in event:
                preparations.append((event["request_number"], event["prepared_ms"]))
            live.feed(
                event
                if "kind" in event
                else {"seq": None, "ts_ms": time.time_ns() // 1_000_000, "kind": event}
            )

        fork = agent.tools.fork_read_only

        def gate_first_read():
            registry = fork()
            execute = registry.execute

            async def gated(action, context):
                if action["call"]["id"] == "read-child":
                    inside.set()
                    await release.wait()
                return await execute(action, context)

            registry.execute = gated
            return registry

        agent.tools.fork_read_only = gate_first_read
        agent.event_sink = sink
        running = asyncio.create_task(agent.run_task("Use the helper"))
        try:
            await asyncio.wait_for(inside.wait(), 2)
            assert not kinds(session, "helper_tool_finished")
            assert [(n["call_id"], n["phase"]) for n in notices] == [
                ("read-child", "queued"),
                ("search-child", "queued"),
                ("blocked-child", "queued"),
                ("read-child", "started"),
            ]
            assert all("PRIVATE" not in str(n) for n in notices)
            snapshot = live.snapshot(time.time_ns() // 1_000_000)
            children = [s for s in snapshot.timeline if s.parent_call_id]
            assert len(children) == 3 and all(s.running for s in children)
            assert snapshot.step_count == 4  # One parent task and three requested child tools.
            reading = next(s for s in children if s.step_ids == ("read-child",))
            assert "evidence.txt" in reading.text and [p.label for p in reading.phases] == [
                "Queued",
                "Started",
            ]
            release.set()
            assert (await asyncio.wait_for(running, 4))["stop"] == "completed"
            receipts = kinds(session, "helper_tool_finished")
            assert len(receipts) == 3 and not (work / "blocked.txt").exists()
            assert not kinds(session, "helper_tool_progress")
            for receipt in receipts:
                child, timing = receipt["call"]["id"], receipt["activity"]
                emitted = {n["phase"]: n["at_ms"] for n in notices if n["call_id"] == child}
                assert timing["queued_ms"] == emitted["queued"] <= timing["ended_ms"]
                if child == "blocked-child":
                    assert "started" not in emitted and "started_ms" not in timing
                else:
                    assert (
                        timing["queued_ms"]
                        <= timing["started_ms"]
                        == emitted["started"]
                        <= timing["ended_ms"]
                    )
            replay = ActivityModel()
            for row in session.events:
                replay.feed(row)
            now = time.time_ns() // 1_000_000
            assert live.snapshot(now).timeline == replay.snapshot(now).timeline
            assert live.snapshot(now).step_count == replay.snapshot(now).step_count == 4
            restored = [s for s in replay.snapshot(now).timeline if s.parent_call_id]
            assert len(restored) == 3 and all(s.result_seq and not s.running for s in restored)
            assert next(s for s in restored if s.step_ids == ("read-child",)).key == reading.key
            (completed,) = kinds(session, "helper_finished")
            assert [n for n, _ in preparations] == [1, 2]
            assert completed["activity"]["request_preparations_ms"] == [
                ts for _, ts in preparations
            ]
        finally:
            release.set()
            await asyncio.gather(running, return_exceptions=True)


@pytest.mark.parametrize("named", [False, True])
async def test_stop_during_activity_never_dispatches_or_charges_helper(tmp_path, named):
    async with helper(tmp_path, named=named) as (agent, provider, session, _, _):

        async def event(event):
            if event.get("type") == "helper_activity":
                agent._task_cancel.set()

        agent.event_sink = event
        report = await agent.run_task("Use the helper")
        assert report["stop"] == "cancelled"
        assert len(provider.requests) == report["model_calls"] == 1
        assert report["usage"]["input_tokens"] == 80
        finished = kinds(session, "helper_finished")
        assert len(finished) == 1
        assert finished[0]["requests"] == 0 and finished[0]["usage"] == {}
        usage = [row for row in kinds(session, "model_usage") if row["role"] == "subagent"]
        assert len(usage) == 1
        assert usage[0]["attempted"] is False and usage[0]["usage"] == {}
        assert usage[0]["error"]["code"] == "cancelled"


async def test_plugin_revoked_during_activity_never_dispatches_or_charges_helper(tmp_path):
    async with helper(tmp_path) as (agent, provider, session, _, store):

        async def event(event):
            if event.get("type") == "helper_activity":
                store.disable("audit-kit")

        agent.event_sink = event
        report = await agent.run_task("Use the auditor")
        assert report["stop"] == "completed"
        assert len(provider.requests) == report["model_calls"] == 2
        assert all(
            "Custom subagent audit-kit:auditor" not in row["system"] for row in provider.requests
        )
        assert report["usage"]["input_tokens"] == 160
        finished = kinds(session, "helper_finished")[0]
        assert finished["requests"] == 0 and finished["usage"] == {}
        task = kinds(session, "tool_finished")[-1]["result"]
        assert task["status"] == "failed" and "disabled" in task["output"]
        usage = [row for row in kinds(session, "model_usage") if row["role"] == "subagent"]
        assert len(usage) == 1 and usage[0]["attempted"] is False
        assert usage[0]["usage"] == {} and usage[0]["error"]["code"] == "policy_denied"


@pytest.mark.parametrize("change", ["revoke", "stop", "deny"])
async def test_helper_revalidates_after_awaited_prepare_before_execution(tmp_path, change):
    replies = [call("read", {"path": "evidence.txt"}), answer("No usable evidence")]
    async with helper(tmp_path, replies=replies) as (agent, _, session, work, store):
        (work / "evidence.txt").write_text("EVIDENCE_MUST_NOT_BE_READ")
        prepared, release = asyncio.Event(), asyncio.Event()
        executed = []
        fork = agent.tools.fork_read_only

        def controlled_fork():
            tools = fork()
            prepare, execute = tools.prepare, tools.execute

            async def delayed_prepare(call, context):
                action = await prepare(call, context)
                prepared.set()
                await release.wait()
                return action

            async def observed_execute(action, context):
                executed.append(action)
                return await execute(action, context)

            tools.prepare, tools.execute = delayed_prepare, observed_execute
            return tools

        agent.tools.fork_read_only = controlled_fork
        running = asyncio.create_task(agent.run_task("Use the auditor"))
        try:
            await asyncio.wait_for(prepared.wait(), 2)
            if change == "revoke":
                store.disable("audit-kit")
            elif change == "stop":
                agent._task_cancel.set()
            else:
                agent.policy.set_denied_tools({"read"})
            release.set()
            report = await asyncio.wait_for(running, 2)
            assert not executed
            assert report["stop"] == ("cancelled" if change == "stop" else "completed")
            assert kinds(session, "helper_finished")[0]["steps"] == []
            (child,) = kinds(session, "helper_tool_finished")
            timing = child["activity"]
            assert "started_ms" not in timing
            assert timing["queued_ms"] <= timing["ended_ms"]
            assert timing.get("cancelled", False) == (change == "stop")
            assert str(work / "evidence.txt") not in agent.tools.reads
        finally:
            release.set()
            await asyncio.gather(running, return_exceptions=True)


async def test_started_helper_cancellation_retains_partial_usage_and_borrowed_provider(tmp_path):
    async with helper(tmp_path) as (agent, _, session, _, _):
        entered = asyncio.Event()

        class PartialProvider(BorrowedProvider):
            async def stream(self, request, cancel=None):
                if not self.requests:
                    async for event in super().stream(request, cancel):
                        yield event
                    return
                self.requests.append(request)
                yield {"type": "usage", "usage": {"input_tokens": 7}}
                entered.set()
                await cancel.wait()
                raise GearFifthError("cancelled", "Stopped after real dispatch")

        provider = PartialProvider(
            [call("task", {"profile": "audit-kit:auditor", "prompt": "Audit"})]
        )
        agent.provider = provider
        running = asyncio.create_task(agent.run_task("Use the auditor"))
        try:
            await asyncio.wait_for(entered.wait(), 2)
            agent._task_cancel.set()
            report = await asyncio.wait_for(running, 2)
            assert report["stop"] == "cancelled"
            assert len(provider.requests) == report["model_calls"] == 2
            assert report["usage"]["input_tokens"] == 87
            assert report["usage"]["coverage"]["incomplete_attempts"] == 1
            finished = kinds(session, "helper_finished")[0]
            assert finished["requests"] == 1 and finished["usage"]["input_tokens"] == 7
            assert finished["usage"]["coverage"]["incomplete_attempts"] == 1
            assert provider.closed == 0
        finally:
            if not running.done():
                agent._task_cancel.set()
            await asyncio.gather(running, return_exceptions=True)


async def test_started_helper_failure_without_usage_remains_unknown(tmp_path):
    async with helper(
        tmp_path, replies=[[GearFifthError("provider_protocol", "No usage tail")]]
    ) as (
        agent,
        provider,
        session,
        _,
        _,
    ):
        report = await agent.run_task("Use the auditor")
        assert report["stop"] == "completed"
        assert report["model_calls"] == len(provider.requests) == 3
        assert report["usage"]["coverage"]["attempts"] == 3
        assert report["usage"]["coverage"]["incomplete_attempts"] == 1
        finished = kinds(session, "helper_finished")[0]
        assert finished["requests"] == 1
        assert finished["usage"] == {"coverage": {"attempts": 1, "incomplete_attempts": 1}}


async def test_guard_uses_selected_helper_role_without_closing_either_provider(tmp_path):
    async with helper(tmp_path) as (agent, provider, session, _, _):
        specialist = BorrowedProvider([answer("Specialist evidence")])

        class RoutedProvider:
            def for_role(self, role):
                return specialist if role == "subagent" else provider

        agent.provider = RoutedProvider()
        report = await agent.run_task("Use the auditor")
        assert report["stop"] == "completed" and report["model_calls"] == 3
        assert len(provider.requests) == 2 and len(specialist.requests) == 1
        assert "Custom subagent audit-kit:auditor" in specialist.requests[0]["system"]
        assert kinds(session, "helper_finished")[0]["requests"] == 1
        assert provider.closed == specialist.closed == 0
