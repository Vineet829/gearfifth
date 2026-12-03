"""Slow journal inspection cannot monopolize control routes or outlive its snapshot."""

import asyncio
import threading

import pytest
from test_details import helper_runtime
from test_runtime_server import setup as runtime_setup

from gearfifth import details
from gearfifth.protocol import GearFifthError
from gearfifth.server import JsonServer

setup = runtime_setup


class PausedDetails:
    def __init__(self, monkeypatch):
        self.entered = asyncio.Event()
        self.release = threading.Event()
        self.snapshots = []
        original, loop = details.inspect_details, asyncio.get_running_loop()

        def read(snapshot, **options):
            self.snapshots.append(snapshot)
            loop.call_soon_threadsafe(self.entered.set)
            if not self.release.wait(2):
                raise GearFifthError("io", "Fixture was not released by the event loop")
            return original(snapshot, **options)

        monkeypatch.setattr(details, "inspect_details", read)


async def test_slow_details_keeps_cancel_and_status_routes_responsive(setup, monkeypatch):
    runtime = await helper_runtime(setup)
    paused = PausedDetails(monkeypatch)

    async def emit(_):
        pass

    server = JsonServer(emit)
    server.runtime = runtime
    server.cancel_event = asyncio.Event()
    server.operation = asyncio.create_task(server.cancel_event.wait())
    preview = asyncio.create_task(server.dispatch("inspect", {"view": "details"}))
    try:
        await asyncio.wait_for(paused.entered.wait(), 3)
        assert not preview.done(), "Inspection must yield control before its read completes"
        assert (await server.dispatch("status", {}))["busy"]
        assert (await server.dispatch("cancel", {}))["cancelled"]
        await asyncio.wait_for(server.operation, 1)
        assert not preview.done()
        paused.release.set()
        assert (await preview)["data"]["records"] == []
        assert not runtime.provider.requests()
    finally:
        paused.release.set()
        server.cancel_event.set()
        await asyncio.gather(preview, server.operation, return_exceptions=True)
        await runtime.close()


async def test_cancelled_details_waiter_keeps_one_worker_and_rejects_closed_result(
    setup, monkeypatch
):
    runtime = await helper_runtime(setup)
    paused = PausedDetails(monkeypatch)
    preview = asyncio.create_task(runtime.inspect_async("details"))
    try:
        await asyncio.wait_for(paused.entered.wait(), 3)
        assert not preview.done()
        worker = runtime._inspection_reader.task
        preview.cancel()
        with pytest.raises(asyncio.CancelledError):
            await preview
        for view in ("details", "changes", "teams"):
            with pytest.raises(GearFifthError, match="already running"):
                await runtime.inspect_async(view)
        assert (await runtime.inspect_async("plan"))["view"] == "plan"
        assert len(paused.snapshots) == 1
        await runtime.close()
        assert not worker.done(), "Closing does not join an unrelated read-only worker"
        paused.release.set()
        with pytest.raises(GearFifthError, match="not open"):
            await worker
        await asyncio.sleep(0)
        assert runtime._inspection_reader.task is None
    finally:
        paused.release.set()
        await asyncio.gather(preview, return_exceptions=True)
        await runtime.close()


async def test_details_snapshot_excludes_appends_and_is_not_the_live_session(setup, monkeypatch):
    runtime = await helper_runtime(setup)
    await runtime.send("Delegate")
    expected = runtime.inspect("details")
    paused = PausedDetails(monkeypatch)
    preview = asyncio.create_task(runtime.inspect_async("details"))
    try:
        await asyncio.wait_for(paused.entered.wait(), 3)
        assert not preview.done()
        snapshot = paused.snapshots[0]
        assert snapshot is not runtime.session
        assert isinstance(snapshot.events, tuple)
        assert snapshot.id == runtime.session.id
        appended = runtime.session.append(
            {
                "type": "helper_tool_finished",
                "parent_call_id": "new-helper",
                "call": {"id": "new-child", "name": "read", "arguments": {}},
                "result": {"call_id": "new-child", "status": "success", "output": "NEW_CAPTURE"},
            }
        )
        # append returns a copy, so caller edits cannot alter the immutable journal.
        appended["kind"]["result"]["output"] = "CALLER_MUTATION"
        assert len(runtime.session.events) == len(snapshot.events) + 1
        paused.release.set()
        assert await preview == expected
        current = await runtime.inspect_async("details")
        assert current["data"]["records"][0]["call_id"] == "new-child"
        assert not runtime.tools.reads
    finally:
        paused.release.set()
        await asyncio.gather(preview, return_exceptions=True)
        await runtime.close()


def test_details_page_reuses_measured_utf8_size(monkeypatch):
    from test_details import saved_session

    session = saved_session(1, text="😀" * 20_000)
    calls = []
    original = details._utf8_size

    def measured(text):
        calls.append(text)
        return original(text)

    monkeypatch.setattr(details, "_utf8_size", measured)
    result = details.inspect_details(session, event_seq=1)
    assert result["record"]["bytes"] == 80_000 and result["next_offset"] == 16_384
    assert calls == [], "Paging already counted all UTF-8 bytes; metadata must reuse that count"
