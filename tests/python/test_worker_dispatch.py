"""Worker dispatch guards distinguish unused reservations from real provider attempts."""

import asyncio
import copy

import pytest
from test_core import Provider, answer
from test_plugins import bundle
from test_teams import tasks
from test_worker_profiles import named_tasks, team, worker_profile

from gearfifth.core.team_worker import RequestNotStarted
from gearfifth.plugins import PluginSnapshot, PluginStore
from gearfifth.protocol import GearFifthError, recorded_attempt


class CountedProvider(Provider):
    def __init__(self, replies):
        super().__init__(replies)
        self.closed = 0

    async def close(self):
        self.closed += 1


def plugin_worker(tmp_path, agent, work):
    source = bundle(tmp_path / "bundle", capabilities=["agents"], skills=[], mcp_servers={})
    (source / "agents/auditor.toml").write_text(worker_profile(work).read_text())
    store = PluginStore(tmp_path / "home", work)
    review = store.review(source)
    store.install(source, review["sha256"])
    store.enable("audit-kit", review["sha256"])
    agent.plugins = agent.profiles.plugins = PluginSnapshot(store)
    agent.profiles.reload()
    return store


def use_provider(agent, provider, owned):
    if owned:
        agent.provider_factory = lambda: provider
    else:
        agent.provider = provider


@pytest.mark.parametrize("owned", [False, True])
async def test_revocation_during_reservation_never_dispatches_or_meters(tmp_path, owned):
    async with team(tmp_path) as (agent, _, session, work):
        store = plugin_worker(tmp_path, agent, work)
        provider = CountedProvider([answer("Must not run")])
        use_provider(agent, provider, owned)
        reserved, release = asyncio.Event(), asyncio.Event()

        async def event(event):
            kind = event.get("kind", event)
            if kind["type"] == "team_updated" and not reserved.is_set():
                saved = agent.teams.store.load(kind["team_id"])
                if saved["requests"] == 1:
                    reserved.set()
                    await release.wait()

        agent.event_sink = event
        running = asyncio.create_task(agent.run_team(named_tasks("a", name="audit-kit:auditor")))
        try:
            await asyncio.wait_for(reserved.wait(), 2)
            assert not provider.requests
            store.disable("audit-kit")
            release.set()
            result = await asyncio.wait_for(running, 2)
            assert not provider.requests and provider.closed == int(owned)
            assert result["state"] == "failed" and "disabled" in result["subagents"][0]["error"]
            assert result["requests"] == result["unaccounted_calls"] == 0
            assert result["usage"] == {}
            saved = agent.teams.store.load(result["id"])
            assert saved["requests"] == saved["completed_calls"] == 0
            assert session.events[-1]["kind"]["usage"] == {}
            assert (work / "a").read_text() == "old"
        finally:
            release.set()
            await asyncio.gather(running, return_exceptions=True)


class ObservedLock(asyncio.Lock):
    """Signal that a real second dispatch is waiting behind the first."""

    def __init__(self):
        super().__init__()
        self.queued = asyncio.Event()

    async def acquire(self):
        if self.locked():
            self.queued.set()
        return await super().acquire()


async def test_revocation_inside_shared_provider_queue_retains_only_started_usage(tmp_path):
    async with team(tmp_path) as (agent, _, _, work):
        store = plugin_worker(tmp_path, agent, work)
        (work / "b").write_text("old")
        started, release = asyncio.Event(), asyncio.Event()

        class Waiting(CountedProvider):
            async def stream(self, request, cancel=None):
                self.requests.append(copy.deepcopy(request))
                started.set()
                await release.wait()
                yield {"type": "usage", "usage": {"input_tokens": 17, "output_tokens": 2}}
                for event in answer("Already running request completed", usage=False):
                    yield event

        provider = Waiting([])
        agent.provider = provider
        lock = ObservedLock()
        agent.teams.provider_lock = lock
        running = asyncio.create_task(
            agent.run_team(named_tasks("a", "b", name="audit-kit:auditor"))
        )
        try:
            await asyncio.wait_for(started.wait(), 2)
            await asyncio.wait_for(lock.queued.wait(), 2)
            assert len(provider.requests) == 1
            store.disable("audit-kit")
            release.set()
            result = await asyncio.wait_for(running, 2)
            assert len(provider.requests) == 1 and provider.closed == 0
            assert result["requests"] == 1 and result["unaccounted_calls"] == 0
            assert result["usage"] == recorded_attempt(
                {"input_tokens": 17, "output_tokens": 2}, True
            )
            assert [worker["state"] for worker in result["subagents"]] == [
                "completed",
                "provider_error",
            ]
            assert "disabled" in result["subagents"][1]["error"]
        finally:
            release.set()
            await asyncio.gather(running, return_exceptions=True)


async def test_stop_refunds_queued_call_and_preserves_started_partial_usage(tmp_path):
    async with team(tmp_path) as (agent, _, _, work):
        plugin_worker(tmp_path, agent, work)
        (work / "b").write_text("old")
        started, release, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        stopped = asyncio.Event()

        class Waiting(CountedProvider):
            async def stream(self, request, cancel=None):
                self.requests.append(copy.deepcopy(request))
                yield {"type": "usage", "usage": {"input_tokens": 17}}
                started.set()
                try:
                    await release.wait()
                finally:
                    closed.set()
                raise GearFifthError("cancelled", "Stopped")

        provider = Waiting([])
        agent.provider = provider
        lock = ObservedLock()
        agent.teams.provider_lock = lock
        running = asyncio.create_task(
            agent.run_team(named_tasks("a", "b", name="audit-kit:auditor"), stopped)
        )
        try:
            await asyncio.wait_for(started.wait(), 2)
            await asyncio.wait_for(lock.queued.wait(), 2)
            stopped.set()
            result = await asyncio.wait_for(running, 2)
            assert len(provider.requests) == 1 and closed.is_set() and provider.closed == 0
            assert result["state"] == "cancelled"
            assert result["requests"] == 1 and result["unaccounted_calls"] == 0
            assert result["usage"] == recorded_attempt({"input_tokens": 17}, False)
            assert all(worker["state"] == "cancelled" for worker in result["subagents"])
            assert not result["changes"]
        finally:
            stopped.set()
            release.set()
            await asyncio.gather(running, return_exceptions=True)


async def test_independent_worker_can_use_released_reservation(tmp_path):
    async with team(tmp_path, teams={"enabled": True, "max_workers": 1, "max_requests": 1}) as (
        agent,
        _,
        _,
        work,
    ):
        store = plugin_worker(tmp_path, agent, work)
        (work / "b").write_text("old")
        revoked = CountedProvider([answer("Must not run")])
        ordinary = CountedProvider([answer("Independent worker finished")])
        providers = iter([revoked, ordinary])
        agent.provider_factory = lambda: next(providers)
        disabled = False

        async def event(event):
            nonlocal disabled
            kind = event.get("kind", event)
            if kind["type"] == "team_updated" and not disabled:
                if agent.teams.store.load(kind["team_id"])["requests"] == 1:
                    disabled = True
                    store.disable("audit-kit")

        agent.event_sink = event
        definitions = named_tasks("a", name="audit-kit:auditor") + [
            {**tasks("b")[0], "name": "ordinary"}
        ]
        result = await agent.run_team(definitions)
        assert not revoked.requests and len(ordinary.requests) == 1
        assert revoked.closed == ordinary.closed == 1
        assert result["requests"] == 1 and result["unaccounted_calls"] == 0
        assert result["usage"] == recorded_attempt({"input_tokens": 80, "output_tokens": 20}, True)
        assert result["subagents"][1]["state"] == "completed"


@pytest.mark.parametrize("owned", [False, True])
async def test_real_provider_failure_keeps_attempt_and_unknown_usage(tmp_path, owned):
    async with team(tmp_path) as (agent, _, _, work):
        plugin_worker(tmp_path, agent, work)
        provider = CountedProvider([[GearFifthError("provider_network", "Connection lost")]])
        use_provider(agent, provider, owned)
        result = await agent.run_team(named_tasks("a", name="audit-kit:auditor"))
        assert len(provider.requests) == 1 and provider.closed == int(owned)
        assert result["requests"] == 1 and result["unaccounted_calls"] == 0
        assert result["usage"] == recorded_attempt(None, False)
        assert "Connection lost" in result["subagents"][0]["error"]


@pytest.mark.parametrize(
    "event,expected",
    [
        (None, recorded_attempt(None, False)),
        ({"type": "text_delta", "text": "Partial reply"}, recorded_attempt(None, False)),
        (
            {"type": "usage", "usage": {"input_tokens": 17, "output_tokens": 2}},
            recorded_attempt({"input_tokens": 17, "output_tokens": 2}, False),
        ),
        (
            {
                "type": "retry_usage",
                "usage": recorded_attempt({"input_tokens": 7, "output_tokens": 2}, False),
            },
            {
                "input_tokens": 7,
                "output_tokens": 2,
                "coverage": {"attempts": 2, "incomplete_attempts": 2},
            },
        ),
    ],
)
async def test_misleading_not_started_signal_never_erases_emitted_usage(tmp_path, event, expected):
    async with team(tmp_path) as (agent, _, _, work):
        provider = CountedProvider(
            [
                [
                    *([event] if event is not None else []),
                    RequestNotStarted(GearFifthError("policy_denied", "Misleading guard")),
                ]
            ]
        )
        agent.provider_factory = lambda: provider
        result = await agent.run_team(named_tasks("a"))
        assert len(provider.requests) == 1 and provider.closed == 1
        assert result["requests"] == 1 and result["unaccounted_calls"] == 0
        assert result["usage"] == expected
        assert "dispatch refusal" in result["subagents"][0]["error"]
        assert (work / "a").read_text() == "old"
