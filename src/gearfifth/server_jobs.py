"""A local frontend's background commands: the list, a page of one's output and a stop.

They are the job store's own answers to /jobs, as fields. A task that runs does not hold
them up: the store is read away from the event loop, one reading at a time.
"""

from __future__ import annotations

import asyncio
import json

from .execution.logs import STREAM_LIMIT
from .inspection import read_in_worker
from .protocol import GearFifthError
from .providers.common import redact_records
from .server import HISTORY_BYTES, fields, integer, invalid, string

_FIELDS = {
    "list": ((), ()),
    "output": (("id", "stream"), ("offset",)),
    "stop": (("id",), ()),
}
# What a frontend is told of a job's record.
_RECORD = (
    "id",
    "call_id",
    "command",
    "state",
    "active",
    "supervisor",
    "stop_requested",
    "exit_code",
    "error",
    "log_id",
    "timeout_ms",
    "created_ms",
    "started_ms",
    "ended_ms",
)


def _record(info: dict) -> dict:
    return {key: info.get(key) for key in _RECORD}


def listed_jobs(store) -> dict:
    """Every job, newest first, within the bound of a command's output: past it, the
    oldest that ended are left out. One record that cannot be read hides no other."""
    unreadable: list[str] = []
    jobs, truncated = [_record(info) for info in store.list(unreadable)], False
    while len(json.dumps(jobs)) > HISTORY_BYTES:
        oldest = max((n for n, job in enumerate(jobs) if not job["active"]), default=len(jobs) - 1)
        del jobs[oldest]
        truncated = True
    return {"jobs": jobs, "truncated": truncated, "unreadable": len(unreadable)}


def job_output(store, identifier: str, stream: str, offset: int) -> dict:
    return {
        "job": _record(store.get(identifier)),
        "output": store.read_output(identifier, stream, offset, redact=True),
    }


class ServerJobs:
    """The ``jobs`` method of one connection."""

    def __init__(self, server):
        self.server = server
        self.reader = asyncio.Lock()

    async def dispatch(self, params: dict) -> dict:
        runtime = self.server._require_runtime()
        action = string(params, "action", maximum=16)
        if action not in _FIELDS:
            raise invalid("Unknown jobs action; use list, output or stop")
        required, optional = _FIELDS[action]
        fields(params, {"action", *required, *optional}, {"action", *required})
        identifier = string(params, "id", maximum=16) if "id" in required else ""
        store = runtime.tools.jobs
        if action == "stop":
            # Beside a reading: the store waits at most STOP_WAIT for the supervisor.
            info = await asyncio.to_thread(store.stop, identifier)
            return {"job": redact_records(_record(info))}
        if action == "output":
            stream = string(params, "stream", maximum=6)
            offset = integer(params, "offset", 0, 0, STREAM_LIMIT)
            read = lambda: job_output(store, identifier, stream, offset)  # noqa: E731
        else:
            read = lambda: listed_jobs(store)  # noqa: E731
        async with self.reader:
            result = await read_in_worker(read)
        if self.server._require_runtime() is not runtime:
            raise GearFifthError("session_closed", "Another session was opened meanwhile")
        return redact_records(result)
