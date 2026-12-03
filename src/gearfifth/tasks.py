"""Waiting for a task without cancelling it or reporting its error twice."""

from __future__ import annotations

import asyncio
from typing import TypeVar

T = TypeVar("T")


async def wait_for_task(task: asyncio.Future[T], timeout: float | None = None) -> T:
    """Return ``task``'s result; a cancelled or timed-out waiter leaves it running.

    This replaces ``asyncio.wait_for(asyncio.shield(task), timeout)``. Since
    Python 3.14, ``shield`` reports the task's later exception to the event
    loop's handler once a waiter was cancelled, even when the task's owner
    retrieves that exception, and the default handler prints it on stderr.
    """
    done, _ = await asyncio.wait({task}, timeout=timeout)
    if not done:
        raise TimeoutError
    return task.result()
