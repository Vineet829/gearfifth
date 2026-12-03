"""Dispatch guards preserve opaque provider hooks and borrowed stream ownership."""

import asyncio
import copy
from contextlib import asynccontextmanager

from test_core import Provider, answer, setup

from gearfifth.core.dispatch import RequestNotStarted, SerializedProvider
from gearfifth.protocol import GearFifthError, recorded_attempt


class BorrowedProvider(Provider):
    def __init__(self, replies=()):
        super().__init__(replies)
        self.closed = 0

    async def close(self):
        self.closed += 1


@asynccontextmanager
async def dispatch_agent(tmp_path):
    agent, _, session, _, _ = setup(tmp_path, [], model_role="editor")
    try:
        yield agent, session
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


async def test_inherited_serialized_provider_dispatches_once_without_recursion(tmp_path):
    async with dispatch_agent(tmp_path) as (agent, _):

        class CustomProvider(SerializedProvider):
            pass

        raw = BorrowedProvider([answer("Completed through inherited stream")])
        lock = asyncio.Lock()
        checks = []
        agent.provider = CustomProvider(
            raw, lock, source_check=lambda: checks.append(lock.locked())
        )
        report = await asyncio.wait_for(agent.run_task("Use inherited adapter"), 2)
        assert report["stop"] == "completed"
        assert report["final_text"] == "Completed through inherited stream"
        assert report["model_calls"] == len(raw.requests) == 1
        assert checks == [True] and not lock.locked()
        assert raw.closed == 0


async def test_custom_dispatch_hook_runs_once_and_its_later_refusal_remains_an_attempt(tmp_path):
    async with dispatch_agent(tmp_path) as (agent, session):
        hooks = []

        class CustomProvider(SerializedProvider):
            def stream(self, request, cancel=None):
                hooks.append(copy.deepcopy(request))
                if len(hooks) == 2:
                    raise RequestNotStarted(GearFifthError("cancelled", "Opaque provider refused"))
                return super().stream(request, cancel)

        raw = BorrowedProvider([answer("Custom hook completed")])
        lock = asyncio.Lock()
        agent.provider = CustomProvider(raw, lock)
        report = await asyncio.wait_for(agent.run_task("Run custom adapter"), 2)
        assert report["stop"] == "completed" and report["final_text"] == "Custom hook completed"
        assert report["model_calls"] == len(hooks) == len(raw.requests) == 1

        report = await agent.run_task("Trigger opaque provider refusal")
        assert report["stop"] == "provider_error" and report["model_calls"] == 1
        assert report["usage"] == recorded_attempt(None, False)
        assert len(hooks) == 2 and len(raw.requests) == 1
        errors = [event["kind"] for event in session.events if event["kind"]["type"] == "error"]
        assert errors[-1]["error"]["code"] == "provider_protocol"
        assert not lock.locked() and raw.closed == 0


async def test_provider_iterable_closes_its_separate_iterator_without_closing_provider(tmp_path):
    async with dispatch_agent(tmp_path) as (agent, _):

        class ClosingIterator:
            def __init__(self):
                self.events = iter(answer("Iterator completed"))
                self.closed = 0

            def __aiter__(self):
                return self

            async def __anext__(self):
                try:
                    return next(self.events)
                except StopIteration:
                    raise StopAsyncIteration from None

            async def aclose(self):
                self.closed += 1

        iterator = ClosingIterator()

        class Iterable:
            def __aiter__(self):
                return iterator

        class IterableProvider(BorrowedProvider):
            def stream(self, request, cancel=None):
                self.requests.append(copy.deepcopy(request))
                return Iterable()

        provider = IterableProvider()
        agent.provider = provider
        report = await agent.run_task("Run an iterable provider")
        assert report["stop"] == "completed" and report["final_text"] == "Iterator completed"
        assert report["model_calls"] == len(provider.requests) == 1
        assert iterator.closed == 1 and provider.closed == 0
