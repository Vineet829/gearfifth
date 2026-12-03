"""Artifact previews page exact local bytes without model or session side effects."""

import asyncio

import pytest
from test_inspection import PausedRead, edited_runtime
from test_runtime_server import setup as runtime_setup

from gearfifth.inspection import ARTIFACT_PAGE_BYTES, MAX_FILE_BYTES, fs
from gearfifth.protocol import GearFifthError
from gearfifth.server import JsonServer

setup = runtime_setup


async def test_artifact_pages_reassemble_utf8_and_have_no_model_or_history_cost(setup):
    runtime = await edited_runtime(setup)
    try:
        path = runtime.workspace / "large document.txt"
        content = "abc\né⚙🙂" * 6000
        path.write_text(content)
        calls, events = runtime.provider.requests(), list(runtime.session.events)
        offset, digest, parts = 0, None, []
        while offset is not None:
            page = await runtime.artifact(path.name, offset, digest)
            assert page["kind"] == "text" and page["offset"] == offset
            assert len(page["text"].encode()) <= ARTIFACT_PAGE_BYTES
            assert page["line"] == "".join(parts).count("\n") + 1
            parts.append(page["text"])
            digest, offset = page["sha256"], page["next_offset"]
        assert "".join(parts) == content
        assert page["bytes"] == len(content.encode())
        catalogue = (await runtime.inspect_async("artifacts"))["data"]
        assert catalogue["files"] == [{"path": "answer.py", "state": "available", "bytes": 12}]
        assert runtime.session.events == events and runtime.provider.requests() == calls
    finally:
        await runtime.close()


async def test_artifact_changed_revision_binary_empty_and_page_errors(setup):
    runtime = await edited_runtime(setup)
    try:
        path = runtime.workspace / "answer.py"
        page = await runtime.artifact("answer.py")
        path.write_text("é updated\n")
        with pytest.raises(GearFifthError) as stale:
            await runtime.artifact("answer.py", 0, page["sha256"])
        assert stale.value.code == "stale_read"
        for offset in (1, 100):
            with pytest.raises(GearFifthError) as invalid:
                await runtime.artifact("answer.py", offset)
            assert invalid.value.code == "invalid_arguments"
        path.write_bytes(b"\xff\0binary")
        result = await runtime.artifact("answer.py")
        assert result["kind"] == "binary" and result["text"] == ""
        assert result["next_offset"] is None and result["bytes"] == 8
        path.write_bytes(b"")
        result = await runtime.artifact("answer.py")
        assert result["kind"] == "text" and result["text"] == ""
        assert result["next_offset"] is None
    finally:
        await runtime.close()


@pytest.mark.parametrize("blocked", ["symlink", "outside", "policy", "size", "directory"])
async def test_artifact_never_bypasses_normal_file_read_restrictions(setup, blocked):
    runtime = await edited_runtime(setup)
    try:
        path = runtime.workspace / "answer.py"
        value = path.name
        if blocked in {"symlink", "outside"}:
            outside = runtime.workspace.parent / "private.txt"
            outside.write_text("PRIVATE CONTENT")
            if blocked == "symlink":
                path.unlink()
                path.symlink_to(outside)
            else:
                value = str(outside)
        elif blocked == "policy":
            runtime.agent.policy.denied_tools.add("read")
        elif blocked == "size":
            path.write_bytes(b"x" * (MAX_FILE_BYTES + 1))
        else:
            value = "."
        with pytest.raises((GearFifthError, OSError)):
            await runtime.artifact(value)
        assert "PRIVATE CONTENT" not in str(runtime.session.events)
    finally:
        await runtime.close()


async def test_artifact_routes_validate_inputs_and_slash_paging_pins_revision(setup):
    runtime = await edited_runtime(setup)
    server = JsonServer(lambda _: asyncio.sleep(0))
    server.runtime, server.opened = runtime, True
    try:
        server.operation = asyncio.current_task()
        assert (await server.dispatch("artifact", {"path": "answer.py"}))["text"] == "answer = 42\n"
        for params in (
            {},
            {"path": ""},
            {"path": []},
            {"path": "a", "extra": True},
            {"path": "a", "offset": True},
            {"path": "a", "offset": -1},
            {"path": "a", "offset": MAX_FILE_BYTES + 1},
            {"path": "a", "sha256": []},
            {"path": "a", "sha256": "x" * 64},
        ):
            with pytest.raises(GearFifthError) as invalid:
                await server.dispatch("artifact", params)
            assert invalid.value.code == "invalid_arguments"
        server.operation = None
        path = runtime.workspace / "file with spaces.txt"
        path.write_text("x" * (ARTIFACT_PAGE_BYTES + 10))
        result = await server.dispatch("command", {"text": "/artifacts 'file with spaces.txt'"})
        next_command = result["text"].split("Next page: ", 1)[1].strip()
        assert next_command.startswith("/artifacts 'file with spaces.txt' ")
        result = await server.dispatch("command", {"text": next_command})
        assert "xxxxxxxxxx" in result["text"] and "Next page" not in result["text"]
        path.write_text("y" * (ARTIFACT_PAGE_BYTES + 10))
        result = await server.dispatch("command", {"text": next_command})
        assert "changed between pages" in result["text"]
    finally:
        server.operation = None
        await server.close()


async def test_cancelled_artifact_waiter_keeps_reader_reserved_and_rechecks_policy(
    setup, monkeypatch
):
    runtime = await edited_runtime(setup)
    paused = PausedRead(fs.read)
    monkeypatch.setattr(fs, "read", paused)
    preview = asyncio.create_task(runtime.artifact("answer.py"))
    try:
        await asyncio.wait_for(paused.started.wait(), 2)
        preview.cancel()
        with pytest.raises(asyncio.CancelledError):
            await preview
        with pytest.raises(GearFifthError, match="already running"):
            await runtime.inspect_async("artifacts")
        worker = runtime._inspection_reader.task
        runtime.agent.policy.denied_tools.add("read")
        paused.release.set()
        with pytest.raises(GearFifthError):
            await worker
        catalogue = (await runtime.inspect_async("artifacts"))["data"]
        assert catalogue["files"][0]["state"] == "unavailable"
    finally:
        paused.release.set()
        await asyncio.gather(preview, return_exceptions=True)
        await runtime.close()
