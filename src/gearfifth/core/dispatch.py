"""One cancellation and activation boundary immediately before provider execution."""

from __future__ import annotations

import asyncio
import time
from contextlib import AsyncExitStack

from gearfifth.protocol import GearFifthError


class RequestNotStarted(Exception):
    """Internal guard refusal before delegating to the underlying provider."""

    def __init__(self, error: GearFifthError):
        super().__init__(error.message)
        self.error = error


class SerializedProvider:
    """Borrow a provider behind a shared lock without adopting its lifecycle."""

    def __init__(self, provider, lock: asyncio.Lock, *, source_check=None):
        self.provider, self.lock = provider, lock
        self.source_check = source_check

    def info(self):
        return self.provider.info()

    def capabilities(self):
        return self.provider.capabilities() if hasattr(self.provider, "capabilities") else {}

    def stream(self, request, cancel=None):
        return GuardedStream(
            self.provider,
            request,
            cancel,
            lock=self.lock,
            source_check=self.source_check,
        )


class GuardedStream:
    """Track actual dispatch after every built-in serialization and activation gate."""

    def __init__(
        self,
        provider,
        request: dict,
        cancel,
        *,
        lock=None,
        source_check=None,
        dispatch_time: asyncio.Future[int] | None = None,
    ):
        self.dispatched = False
        self.iterator = self._stream(provider, request, cancel, lock, source_check, dispatch_time)

    async def _stream(self, provider, request, cancel, lock, source_check, dispatch_time):
        locks = [lock] if lock is not None else []
        checks = [source_check] if source_check is not None else []
        wrappers = set()
        lock_ids = {id(lock)} if lock is not None else set()
        # Flatten only our own wrappers. An arbitrary provider/subclass is an
        # opaque dispatch boundary and cannot claim that its work was free.
        while type(provider) is SerializedProvider:
            if id(provider) in wrappers:
                raise GearFifthError("provider_protocol", "Cyclic provider dispatch wrappers")
            wrappers.add(id(provider))
            if id(provider.lock) not in lock_ids:
                locks.append(provider.lock)
                lock_ids.add(id(provider.lock))
            if provider.source_check is not None:
                checks.append(provider.source_check)
            provider = provider.provider

        async with AsyncExitStack() as stack:
            for lock in locks:
                await stack.enter_async_context(lock)
            # A lock or budget write may wait. All activation checks must run
            # after those waits, with no suspension before entering the provider.
            try:
                if cancel is not None and cancel.is_set():
                    raise GearFifthError("cancelled", "Task stopped before provider execution")
                for check in checks:
                    check()
            except GearFifthError as error:
                raise RequestNotStarted(error) from error
            self.dispatched = True
            if dispatch_time is not None:
                # Wakes the observer without yielding between the activation
                # checks above and entering the provider.
                dispatch_time.set_result(time.time_ns() // 1_000_000)
            stream = provider.stream(request, cancel).__aiter__()
            try:
                async for event in stream:
                    yield event
            finally:
                if hasattr(stream, "aclose"):
                    await stream.aclose()

    def __aiter__(self):
        return self

    async def __anext__(self):
        return await anext(self.iterator)

    async def aclose(self):
        await self.iterator.aclose()
