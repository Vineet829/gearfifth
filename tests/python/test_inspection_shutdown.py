"""A detached evidence read must not keep the stdio connection alive after closing."""

import asyncio

import pytest
from test_inspection import PausedRead
from test_runtime_server import Writer, factories
from test_runtime_server import setup as runtime_setup

from gearfifth import inspection
from gearfifth.protocol import GearFifthError
from gearfifth.runtime import open_runtime
from gearfifth.server import serve

setup = runtime_setup


@pytest.mark.parametrize("closing", ["eof", "close", "failed-close"])
async def test_stdio_close_cancels_inspection_waiter_without_waiting_for_detached_read(
    setup, monkeypatch, closing
):
    home, workspace, config = setup
    reader, writer = asyncio.StreamReader(), Writer()
    runtimes = []
    paused = PausedRead(inspection.read_changes)
    monkeypatch.setattr(inspection, "read_changes", paused)

    async def factory(**kwargs):
        runtime = await open_runtime(**kwargs, factories=factories([]))
        runtimes.append(runtime)
        if closing == "failed-close":
            original_close = runtime.close
            failed = False

            async def close():
                nonlocal failed
                await original_close()
                if not failed:
                    failed = True
                    raise GearFifthError("session_io", "Fixture close failed")

            monkeypatch.setattr(runtime, "close", close)
        return runtime

    def resolver(_params, *, home):
        return {"config": config, "workspace": workspace, "home": home}

    serving = asyncio.create_task(
        serve(reader, writer, home=home, factory=factory, resolver=resolver)
    )
    worker = None
    try:
        reader.feed_data(b'{"id":1,"method":"open","params":{}}\n')
        opened = await writer.until(lambda packet: packet.get("id") == 1)
        identifier = opened["result"]["session_id"]
        reader.feed_data(b'{"id":2,"method":"inspect","params":{"view":"changes"}}\n')
        await asyncio.wait_for(paused.started.wait(), 2)
        worker = runtimes[0]._inspection_reader.task
        if closing != "close":
            reader.feed_eof()
        else:
            reader.feed_data(b'{"id":3,"method":"close","params":{}}\n')
        if closing == "failed-close":
            with pytest.raises(GearFifthError, match="Fixture close failed"):
                await asyncio.wait_for(asyncio.shield(serving), 1)
        else:
            await asyncio.wait_for(asyncio.shield(serving), 1)
        assert not paused.release.is_set() and not worker.done()
        assert any(
            packet.get("id") == 2 and packet.get("error", {}).get("code") == "cancelled"
            for packet in writer.packets
        ), "The connection must settle the inspection handler even when close fails"
        assert runtimes[0].provider.requests() == []
        if closing == "close":
            assert any(
                packet.get("id") == 3 and packet.get("result", {}).get("closed")
                for packet in writer.packets
            )
        # The closed connection has released its durable session despite the read.
        resumed = await open_runtime(
            config,
            workspace,
            home=home,
            session_id=identifier,
            action="resume",
            factories=factories([]),
        )
        await resumed.close()
    finally:
        paused.release.set()
        reader.feed_eof()
        await asyncio.wait_for(
            asyncio.gather(serving, *([worker] if worker else []), return_exceptions=True), 3
        )
        for runtime in runtimes:
            await runtime.close()
