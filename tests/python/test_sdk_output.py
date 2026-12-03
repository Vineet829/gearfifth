"""Only explicitly retained, clipped SDK successes can be paged in their owning session."""

import asyncio
import json
import re
from contextlib import asynccontextmanager

import pytest

from gearfifth.config import default_config
from gearfifth.providers.common import hide_in_records
from gearfifth.providers.scripted import ScriptedProvider
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.sdk import API_VERSION, Extension, Tool
from gearfifth.session import delete_session

SCHEMA = {"type": "object", "properties": {}, "additionalProperties": False}


@asynccontextmanager
async def runtime_for(tmp_path, callback, *, retain=True, version="1", session=None, limit=128):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    home.mkdir(exist_ok=True)
    workspace.mkdir(exist_ok=True)
    config = default_config()
    config.update(mode="build", model={"provider": "scripted", "model": "fixture"})
    config["limits"]["tool_output_max_bytes"] = limit
    tool = Tool("lookup", "Look up a report", SCHEMA, callback, retain_output=retain)
    extension = Extension("sample", version, API_VERSION, frozenset({"tools"}), tools=(tool,))
    runtime = await open_runtime(
        config,
        workspace,
        home=home,
        extensions=(extension,),
        session_id=session,
        action="resume" if session else "new",
        factories=RuntimeFactories(provider=lambda *a, **k: ScriptedProvider([])),
    )
    try:
        yield runtime
    finally:
        await runtime.close()


async def invoke(runtime, name, args=None):
    context = runtime.agent._context(asyncio.Event())
    context["approved"] = True
    call = {"id": "fixture", "name": name, "arguments": args or {}}
    return await runtime.tools.execute(call, context)


def identifier(result):
    assert result["status"] == "success" and result["truncated"]
    return re.search(r"ext-[0-9a-f]{24}", result["output"]).group()


async def test_sdk_output_survives_resume_with_a_bounded_cursor_and_live_redaction(tmp_path):
    calls = []
    key = "sample-test-key-never-stored-one"
    recognized_later = "sample-test-key-configured-later"
    hide_in_records(key)
    text = ('\t雪\n\\"' * 23) + key + "\nparcel=QQ-98\n" + recognized_later + ("世界" * 11)

    async def callback(arguments, context):
        calls.append(context.session_id)
        return text

    async with runtime_for(tmp_path, callback, limit=64) as first:
        source = first.session.id
        folder = first.session.path.with_suffix(".sdk-output")
        directory = first.session.directory
        handle = identifier(await invoke(first, "sample__lookup"))
        assert key.encode() not in (folder / handle).read_bytes()
        assert (folder / handle).stat().st_mode & 0o077 == 0
    hide_in_records(recognized_later)
    async with runtime_for(tmp_path, callback, session=source, limit=64) as resumed:
        query = await invoke(resumed, "output", {"id": handle, "query": "parcel="})
        assert json.loads(query["output"])["text"].startswith("parcel=QQ-98")
        parts, cursor = [], 0
        while cursor is not None:
            result = await invoke(resumed, "output", {"id": handle, "offset": cursor})
            assert result["status"] == "success" and len(result["output"].encode()) <= 64
            page = json.loads(result["output"])
            parts.append(page["text"])
            assert page["next_offset"] is None or page["next_offset"] > cursor
            cursor = page["next_offset"]
        assert "".join(parts) == text.replace(key, "<redacted>").replace(
            recognized_later, "<redacted>"
        )
        resumed.agent.policy.denied_tools.add("sample__lookup")
        assert (await invoke(resumed, "output", {"id": handle}))["status"] == "failed"
    async with runtime_for(tmp_path, callback) as other:
        assert (await invoke(other, "output", {"id": handle}))["status"] == "failed"
    async with runtime_for(tmp_path, callback, version="2", session=source) as rebound:
        assert (await invoke(rebound, "output", {"id": handle}))["status"] == "failed"
    assert calls == [source]
    delete_session(directory, source)
    assert not folder.exists()


@pytest.mark.parametrize("retain,short", [(False, False), (True, True)])
async def test_no_capture_for_unretained_or_unclipped_callbacks(tmp_path, retain, short):
    text = "complete" if short else "large " * 100

    async def callback(args, context):
        return text

    async with runtime_for(tmp_path, callback, retain=retain) as rt:
        result = await invoke(rt, "sample__lookup")
        assert result["status"] == "success" and result["truncated"] is (not short)
        if short:
            assert result["output"] == text
        assert not rt.session.path.with_suffix(".sdk-output").exists()


async def test_sdk_output_fails_closed_on_damaged_or_linked_data_and_expires(tmp_path):
    calls = []

    async def callback(args, context):
        calls.append(1)
        return "prefix" * 500 + f"\nparcel={len(calls)}\n" + "suffix" * 500

    async with runtime_for(tmp_path, callback) as rt:
        handles = [identifier(await invoke(rt, "sample__lookup")) for _ in range(9)]
        folder = rt.session.path.with_suffix(".sdk-output")
        assert len(list(folder.glob("ext-*"))) == 8
        assert (await invoke(rt, "output", {"id": handles[0]}))["status"] == "failed"
        last = await invoke(rt, "output", {"id": handles[-1], "query": "parcel="})
        assert json.loads(last["output"])["text"].startswith("parcel=9")
        (folder / handles[-1]).write_text("unexpected")
        assert (await invoke(rt, "output", {"id": handles[-1]}))["status"] == "failed"
        (folder / handles[-1]).unlink()
        (folder / handles[-1]).symlink_to(rt.session.path)
        assert (await invoke(rt, "output", {"id": handles[-1]}))["status"] == "failed"
        assert len(calls) == 9


async def test_failed_private_storage_keeps_the_single_callback_result(tmp_path):
    calls = []
    outside = tmp_path / "unrelated"
    outside.mkdir()

    async def callback(args, context):
        calls.append(1)
        return "large " * 100

    async with runtime_for(tmp_path, callback) as rt:
        rt.session.path.with_suffix(".sdk-output").symlink_to(outside)
        result = await invoke(rt, "sample__lookup")
        assert result["status"] == "success" and result["truncated"]
        assert "ext-" not in result["output"] and not list(outside.iterdir())
        assert calls == [1]


async def test_retention_requires_a_boolean_before_the_tool_is_registered(tmp_path):
    from gearfifth.protocol import GearFifthError

    async def callback(args, context):
        raise AssertionError("Registration must not call the extension")

    with pytest.raises(GearFifthError, match="retain_output must be a boolean"):
        async with runtime_for(tmp_path, callback, retain=1):
            pytest.fail("invalid definition was registered")


async def test_an_uncommitted_sdk_snapshot_never_evicts_a_committed_one(tmp_path, monkeypatch):
    import os
    import subprocess
    import sys
    from pathlib import Path

    from gearfifth import sdk_output

    number = 0

    async def callback(args, context):
        return f"evidence={number}\n" + "line\n" * 250

    async with runtime_for(tmp_path, callback) as rt:
        handles = []
        for number in range(8):
            handles.append(identifier(await invoke(rt, "sample__lookup")))
        folder = rt.session.path.with_suffix(".sdk-output")
        number = 8
        # The child dies just after its complete body arrives, before its index update.
        child = """
import os, sys
from pathlib import Path
from types import SimpleNamespace
from gearfifth import sdk_output
session = SimpleNamespace(path=Path(sys.argv[1]), id=sys.argv[2])
ctx = {"session": session, "workspace": Path(sys.argv[3])}
replace = os.replace
def after_body(source, target):
    replace(source, target)
    if Path(target).name.startswith("ext-"):
        os._exit(47)
os.replace = after_body
sdk_output.save(ctx, "sample__lookup", sys.argv[4], "evidence=8\\n" + "line\\n" * 250)
"""
        receipt = subprocess.run(
            [
                sys.executable,
                "-c",
                child,
                str(rt.session.path),
                rt.session.id,
                str(rt.agent.workspace),
                rt.tools.integrations["sample__lookup"].binding,
            ],
            env={**os.environ, "PYTHONPATH": str(Path(sdk_output.__file__).resolve().parents[1])},
            capture_output=True,
            timeout=10,
        )
        assert receipt.returncode == 47, receipt.stderr
        for old in handles:
            assert (await invoke(rt, "output", {"id": old}))["status"] == "success"
        assert len(list(folder.glob("ext-*"))) == 9

        def refuse_index(*args, **kwargs):
            raise OSError("could not publish the new index")

        with monkeypatch.context() as failed:
            failed.setattr(sdk_output, "save_json", refuse_index)
            result = await invoke(rt, "sample__lookup")
        assert result["status"] == "success" and "ext-" not in result["output"]
        for old in handles:
            assert (await invoke(rt, "output", {"id": old}))["status"] == "success"
        latest = identifier(await invoke(rt, "sample__lookup"))
        assert (await invoke(rt, "output", {"id": handles[0]}))["status"] == "failed"
        for valid in [*handles[1:], latest]:
            assert (await invoke(rt, "output", {"id": valid}))["status"] == "success"
        assert len(list(folder.glob("ext-*"))) == 8
