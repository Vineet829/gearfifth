"""Waiting on a task leaves it running and reports its error only to its owner."""

import asyncio

import pytest

from gearfifth.tasks import wait_for_task


async def test_a_cancelled_or_timed_out_waiter_leaves_the_task_and_reports_nothing():
    loop = asyncio.get_running_loop()
    reported = []
    previous = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, context: reported.append(context))
    release = asyncio.Event()

    async def work():
        await release.wait()
        raise LookupError("seen by the owner only")

    try:
        task = asyncio.create_task(work())
        waiter = asyncio.create_task(wait_for_task(task))
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        with pytest.raises(TimeoutError):
            await wait_for_task(task, 0.01)
        assert not task.done()
        release.set()
        with pytest.raises(LookupError):
            await task
        del task, waiter
        await asyncio.sleep(0)
        assert await wait_for_task(asyncio.create_task(asyncio.sleep(0, "done"))) == "done"
        assert not reported
    finally:
        loop.set_exception_handler(previous)
