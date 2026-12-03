"""Pending workers can use a reservation released after another worker finishes."""

import asyncio
from types import SimpleNamespace

import pytest

from gearfifth.core.team_worker import RequestBudget
from gearfifth.core.teams import TeamCoordinator
from gearfifth.protocol import add_usage, recorded_attempt


@pytest.mark.parametrize("refund", [True, False])
async def test_pending_worker_waits_for_outstanding_reservations(refund):
    release = asyncio.Event()
    native = recorded_attempt({"input_tokens": 17, "output_tokens": 2}, True)
    parent_report = {"model_calls": 0, "usage": {}}
    dispatched = []

    class ObservedBudget(RequestBudget):
        @property
        def used(self):
            # Let the scheduler observe a full budget after the first worker
            # finishes, before the other worker resolves its reservation.
            if self._used == 2 and self.completed == 1:
                release.set()
            return self._used

        @used.setter
        def used(self, value):
            self._used = value

    async def save(manifest):
        pass

    async def worker(manifest, row, contents, budget, cancel, staging, profile):
        row["state"] = "running"
        assert await budget.reserve()
        if row["name"] == "reserved":
            await release.wait()
            if refund:
                await budget.release()
                row["state"] = "failed"
                return
        dispatched.append(row["name"])
        budget.finish(native)
        row["state"] = "completed"

    manifest = {
        "workers": [
            {"name": name, "state": "pending", "files": []}
            for name in ("reserved", "first", "pending")
        ]
    }
    coordinator = TeamCoordinator.__new__(TeamCoordinator)
    coordinator.options = {"max_subagents": 2}
    coordinator.store = SimpleNamespace(save=save)
    coordinator._worker = worker
    budget = ObservedBudget(2, parent_report)
    await asyncio.wait_for(
        coordinator._schedule(manifest, [({}, {}, {})] * 3, budget, asyncio.Event(), 0, {}),
        2,
    )
    states = {row["name"]: row["state"] for row in manifest["workers"]}
    assert release.is_set()
    assert states == (
        {"reserved": "failed", "first": "completed", "pending": "completed"}
        if refund
        else {"reserved": "completed", "first": "completed", "pending": "request_limit"}
    )
    assert dispatched == (["first", "pending"] if refund else ["first", "reserved"])
    assert budget.used == budget.completed == 2
    assert parent_report == {"model_calls": 2, "usage": add_usage(native, native)}
