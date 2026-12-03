"""Local work inspection reports evidence without rerunning tasks or changing files."""

import asyncio
import json

import pytest
from test_runtime_server import factories
from test_runtime_server import setup as runtime_setup

from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import text_reply, tool_reply
from gearfifth.runtime import open_runtime
from gearfifth.server import JsonServer

setup = runtime_setup


async def edited_runtime(setup):
    home, workspace, config = setup
    (workspace / "answer.py").write_text("answer = 41\n")
    runtime = await open_runtime(
        config,
        workspace,
        home=home,
        factories=factories(
            [
                tool_reply("read", "read", {"path": "answer.py"}),
                tool_reply("edit", "edit", {"path": "answer.py", "old": "41", "new": "42"}),
                text_reply("Done"),
            ]
        ),
        approver=lambda _: True,
    )
    assert (await runtime.send("Correct the answer"))["stop"] == "completed"
    return runtime


async def staged_runtime(setup):
    home, workspace, config = setup
    config["teams"] = {"enabled": True}
    (workspace / "answer.py").write_text("answer = 41\n")
    runtime = await open_runtime(
        config,
        workspace,
        home=home,
        approver=lambda _: True,
        factories=factories(
            [
                tool_reply("read", "read", {"path": "answer.py"}),
                tool_reply("edit", "edit", {"path": "answer.py", "old": "41", "new": "42"}),
                text_reply("Proposed"),
            ]
        ),
    )
    await runtime.agent.run_team(
        [{"name": "fix", "prompt": "Correct answer", "files": ["answer.py"]}]
    )
    return runtime


async def test_team_preview_compares_actual_workspace_and_staged_bytes_without_applying(setup):
    runtime = await staged_runtime(setup)
    try:
        before = list(runtime.session.events)
        team = (await runtime.inspect_async("teams"))["data"]["teams"][0]
        row = team["changes"][0]
        assert row["preview_state"] == "ready"
        assert "--- workspace/answer.py" in row["diff"] and "+++ proposal/answer.py" in row["diff"]
        assert "-answer = 41" in row["diff"] and "+answer = 42" in row["diff"]
        assert (runtime.workspace / "answer.py").read_text() == "answer = 41\n"
        assert before == runtime.session.events
        assert not runtime.provider.requests()
        (runtime.workspace / "answer.py").write_text("human edit\n")
        assert (
            runtime.inspect("teams")["data"]["teams"][0]["changes"][0]["preview_state"]
            == "diverged"
        )
        with pytest.raises(GearFifthError, match="changed"):
            await runtime.agent.integrate_team(team["id"])
        assert (runtime.workspace / "answer.py").read_text() == "human edit\n"
    finally:
        await runtime.close()


@pytest.mark.parametrize("blocked", ["policy", "symlink"])
async def test_team_preview_never_exposes_staged_or_outside_bytes_when_read_is_forbidden(
    setup, blocked
):
    runtime = await staged_runtime(setup)
    try:
        if blocked == "policy":
            runtime.agent.policy.denied_tools.add("read")
        else:
            path = runtime.workspace / "answer.py"
            path.unlink()
            outside = runtime.home / "secret"
            outside.write_text("OUTSIDE_SECRET")
            path.symlink_to(outside)
        result = await runtime.inspect_async("teams")
        row = result["data"]["teams"][0]["changes"][0]
        assert row["preview_state"] == "unavailable" and row["diff"] == ""
        assert "answer = 42" not in json.dumps(result) and "OUTSIDE_SECRET" not in json.dumps(
            result
        )
    finally:
        await runtime.close()


async def test_changes_show_recorded_diff_and_external_divergence_without_requests(setup):
    runtime = await edited_runtime(setup)
    try:
        requests = runtime.provider.requests()
        events = list(runtime.session.events)
        result = runtime.inspect("changes")
        row = result["data"]["files"][0]
        assert result["view"] == "changes"
        assert row["path"] == "answer.py" and row["state"] == "changed"
        assert "-answer = 41" in row["diff"] and "+answer = 42" in row["diff"]
        assert row["current"] == row["after"] and not row["truncated"]
        assert result["data"]["total_files"] == 1
        assert runtime.provider.requests() == requests and runtime.session.events == events
        (runtime.workspace / "answer.py").write_text("answer = 99\n")
        row = runtime.inspect("changes")["data"]["files"][0]
        assert row["state"] == "diverged" and "+answer = 99" in row["diff"]
        assert (runtime.workspace / "answer.py").read_text() == "answer = 99\n"
        runtime.agent.approver = lambda _: False
        with pytest.raises(GearFifthError, match="nothing was restored"):
            await runtime.agent.undo()
        assert (runtime.workspace / "answer.py").read_text() == "answer = 99\n"
    finally:
        await runtime.close()


async def test_restored_and_rewound_conversations_report_actual_file_state(setup):
    runtime = await edited_runtime(setup)
    try:
        await runtime.agent.rewind()
        assert runtime.inspect("changes")["data"]["files"][0]["state"] == "changed"
        await runtime.agent.undo()
        row = runtime.inspect("changes")["data"]["files"][0]
        assert row["state"] == "restored" and row["diff"] == ""
        (runtime.workspace / "answer.py").write_text("later user edit\n")
        assert runtime.inspect("changes")["data"]["files"][0]["state"] == "diverged"
    finally:
        await runtime.close()


@pytest.mark.parametrize("blocked", ["policy", "symlink"])
async def test_inspection_cannot_bypass_current_read_policy_or_symlink_scope(setup, blocked):
    runtime = await edited_runtime(setup)
    try:
        if blocked == "policy":
            runtime.agent.policy.denied_tools.add("read")
        else:
            source = runtime.workspace / "answer.py"
            source.unlink()
            outside = runtime.home / "private.txt"
            outside.write_text("OUTSIDE_SECRET")
            source.symlink_to(outside)
        result = runtime.inspect("changes")
        assert result["data"]["files"][0]["state"] == "unavailable"
        assert result["data"]["files"][0]["diff"] == ""
        assert "OUTSIDE_SECRET" not in json.dumps(result) and "answer = 41" not in json.dumps(
            result
        )
    finally:
        await runtime.close()


async def test_uncertain_change_is_never_labelled_successful(setup):
    runtime = await edited_runtime(setup)
    try:
        path = runtime.workspace / "answer.py"
        await runtime.agent._record({"type": "user_message", "text": "Interrupted change"})
        await runtime.agent._record(
            {
                "type": "checkpoint_saved",
                "call_id": "interrupted",
                "files": [
                    {"path": str(path), "before": runtime.session.put_blob(path.read_bytes())}
                ],
            }
        )
        row = runtime.inspect("changes")["data"]["files"][0]
        assert row["state"] == "unknown" and row["after"] is None
        assert "unknown" in row["message"].lower()
    finally:
        await runtime.close()


async def test_binary_and_large_diff_are_explicitly_bounded(setup):
    runtime = await edited_runtime(setup)
    try:
        path = runtime.workspace / "answer.py"
        path.write_bytes(b"\xff\x00binary")
        row = runtime.inspect("changes")["data"]["files"][0]
        assert row["state"] == "diverged" and row["diff"] == ""
        assert "binary" in row["message"].lower()
        path.write_text("different line\n" * 4000)
        row = runtime.inspect("changes")["data"]["files"][0]
        assert row["truncated"] and len(row["diff"].encode()) <= 8192
        assert len(json.dumps(runtime.inspect("changes")).encode()) < 262144
    finally:
        await runtime.close()


async def test_inspect_routes_work_during_active_operation_and_reject_bad_params(setup):
    runtime = await edited_runtime(setup)
    server = JsonServer(lambda _: asyncio.sleep(0))
    server.runtime, server.opened = runtime, True
    try:
        server.operation = asyncio.current_task()
        for view in ("plan", "changes", "teams"):
            assert (await server.dispatch("inspect", {"view": view}))["view"] == view
        for params in ({}, {"view": []}, {"view": "bad"}, {"view": "changes", "path": "x"}):
            with pytest.raises(GearFifthError) as caught:
                await server.dispatch("inspect", params)
            assert caught.value.code == "invalid_arguments"
        server.operation = None
        requests, events = runtime.provider.requests(), list(runtime.session.events)
        result = await server.dispatch("command", {"text": "/details changes"})
        assert result["continue"] and result["text"] and not result["truncated"]
        assert result["text"].startswith("1 file edited +1 −1\n\nanswer.py  +1 −1\n")
        # No command ran, so no note on what commands changed.
        assert "command" not in result["text"]
        assert runtime.provider.requests() == requests and runtime.session.events == events
    finally:
        server.operation = None
        await server.close()
    with pytest.raises(GearFifthError, match="not open"):
        runtime.inspect("changes")


async def test_checkpoint_preview_limit_does_not_weaken_normal_integrity_check(setup):
    runtime = await edited_runtime(setup)
    try:
        digest = runtime.session.put_blob(b"x" * 100)
        with pytest.raises(GearFifthError) as caught:
            runtime.session.get_blob(digest, max_bytes=20)
        assert caught.value.code == "output_limit"
        assert runtime.session.get_blob(digest) == b"x" * 100
        path = runtime.session.path.with_suffix(".checkpoints") / digest
        path.write_bytes(b"corrupt")
        with pytest.raises(GearFifthError) as caught:
            runtime.session.get_blob(digest, max_bytes=20)
        assert caught.value.code == "session_corrupt"
    finally:
        await runtime.close()


@pytest.mark.parametrize("action", ["resume", "fork"])
async def test_change_previews_survive_session_resume_and_fork(setup, action):
    runtime = await edited_runtime(setup)
    expected = runtime.inspect("changes")
    identifier = runtime.session.id
    await runtime.close()
    home, workspace, config = setup
    restored = await open_runtime(
        config,
        workspace,
        home=home,
        action=action,
        session_id=identifier,
        factories=factories([]),
    )
    try:
        assert restored.inspect("changes") == expected
        assert not restored.provider.requests()
    finally:
        await restored.close()


async def test_checkpoint_inspection_marks_missing_evidence_without_hiding_other_files(setup):
    runtime = await edited_runtime(setup)
    try:
        before = runtime.inspect("changes")["data"]["files"][0]["before"]
        (runtime.session.path.with_suffix(".checkpoints") / before).unlink()
        row = runtime.inspect("changes")["data"]["files"][0]
        assert row["state"] == "unavailable" and row["diff"] == ""
        assert "checkpoint" in row["message"].lower()
        assert (runtime.workspace / "answer.py").read_text() == "answer = 42\n"
    finally:
        await runtime.close()


async def test_many_file_previews_bound_complete_json_and_combined_diff_bytes(setup):
    runtime = await edited_runtime(setup)
    try:
        for index in range(55):
            path = runtime.workspace / f"many-{index}.txt"
            raw = ('界\\"\t' * 1500).encode()
            path.write_bytes(raw)
            identifier = f"fixture-{index}"
            await runtime.agent._record(
                {
                    "type": "checkpoint_saved",
                    "call_id": identifier,
                    "files": [{"path": str(path), "before": None}],
                }
            )
            await runtime.agent._record(
                {
                    "type": "tool_finished",
                    "result": {
                        "call_id": identifier,
                        "status": "success",
                        "output": "created",
                        "observed": [{"path": str(path), "sha256": runtime.session.put_blob(raw)}],
                    },
                }
            )
        result = runtime.inspect("changes")
        data = result["data"]
        assert data["total_files"] == 56 and data["truncated"]
        assert 1 <= len(data["files"]) <= 50
        assert sum(len(row["diff"].encode()) for row in data["files"]) <= 65536
        assert len(json.dumps(result, ensure_ascii=False).encode()) < 262144
        assert all(row["state"] == "changed" for row in data["files"])
    finally:
        await runtime.close()


async def test_preview_distinguishes_a_missing_final_newline(setup):
    runtime = await edited_runtime(setup)
    try:
        (runtime.workspace / "answer.py").write_text("answer = 42")
        row = runtime.inspect("changes")["data"]["files"][0]
        assert "+answer = 42\n\\ No newline at end of file\n" in row["diff"]
    finally:
        await runtime.close()


class PausedRead:
    """Signal the event loop when a read thread waits for the test to release it."""

    def __init__(self, callback):
        import threading

        self.callback = callback
        self.loop = asyncio.get_running_loop()
        self.started = asyncio.Event()
        self.release = threading.Event()
        self.calls = 0

    def __call__(self, *args, **kwargs):
        self.calls += 1
        self.loop.call_soon_threadsafe(self.started.set)
        if not self.release.wait(5):
            raise AssertionError("Test did not release the inspection read")
        return self.callback(*args, **kwargs)


async def test_slow_inspection_keeps_status_cancel_and_approval_routes_responsive(
    setup, monkeypatch
):
    from gearfifth.inspection import fs

    runtime = await edited_runtime(setup)
    server = JsonServer(lambda _: asyncio.sleep(0))
    server.runtime, server.opened = runtime, True
    paused = PausedRead(fs.read)
    monkeypatch.setattr(fs, "read", paused)
    preview = asyncio.create_task(server.dispatch("inspect", {"view": "changes"}))
    try:
        await asyncio.wait_for(paused.started.wait(), 2)
        server.cancel_event = asyncio.Event()
        server.operation = asyncio.create_task(server.cancel_event.wait())
        future = asyncio.get_running_loop().create_future()
        server.approvals["fixture"] = ({"scopes": ["once"]}, future)
        assert (await asyncio.wait_for(server.dispatch("status", {}), 1))["busy"]
        assert await asyncio.wait_for(
            server.dispatch(
                "approve", {"request_id": "fixture", "response": {"decision": "approve"}}
            ),
            1,
        ) == {"accepted": True}
        assert future.result() == {"decision": "approve", "scope": "once"}
        assert await asyncio.wait_for(server.dispatch("cancel", {}), 1) == {"cancelled": True}
        await server.operation
        paused.release.set()
        assert (await preview)["data"]["files"][0]["state"] == "changed"
    finally:
        paused.release.set()
        await asyncio.gather(preview, return_exceptions=True)
        server.operation = None
        await server.close()


async def test_async_inspection_uses_detached_checkpoint_snapshot(setup, monkeypatch):
    from gearfifth.core.checkpoints import UNKNOWN
    from gearfifth.inspection import fs

    runtime = await edited_runtime(setup)
    task = runtime.agent.checkpoints.tasks[-1]
    change = task["files"][str(runtime.workspace / "answer.py")]
    change["after"] = UNKNOWN
    paused = PausedRead(fs.read)
    monkeypatch.setattr(fs, "read", paused)
    preview = asyncio.create_task(runtime.inspect_async("changes"))
    try:
        await asyncio.wait_for(paused.started.wait(), 2)
        before, task_id = change["before"], task["seq"]
        task["seq"] = 999
        task["restored"].add(change["path"])
        change["before"] = change["after"] = None
        task["files"].clear()
        paused.release.set()
        row = (await preview)["data"]["files"][0]
        assert row["task"] == task_id and row["before"] == before
        assert row["state"] == "unknown" and row["after"] is None
        assert "-answer = 41" in row["diff"]
    finally:
        paused.release.set()
        await asyncio.gather(preview, return_exceptions=True)
        await runtime.close()


async def test_tightened_read_policy_removes_async_preview_contents(setup, monkeypatch):
    from gearfifth.inspection import fs

    runtime = await edited_runtime(setup)
    paused = PausedRead(fs.read)
    monkeypatch.setattr(fs, "read", paused)
    preview = asyncio.create_task(runtime.inspect_async("changes"))
    try:
        await asyncio.wait_for(paused.started.wait(), 2)
        runtime.agent.policy.set_denied_tools({"read"})
        paused.release.set()
        result = await preview
        row = result["data"]["files"][0]
        assert row["state"] == "unavailable" and row["diff"] == "" and row["current"] is None
        assert "answer = 41" not in json.dumps(result) and "answer = 42" not in json.dumps(result)
    finally:
        paused.release.set()
        await asyncio.gather(preview, return_exceptions=True)
        await runtime.close()


async def test_tightened_policy_also_removes_a_staged_team_preview(setup, monkeypatch):
    from gearfifth.inspection import fs

    runtime = await staged_runtime(setup)
    paused = PausedRead(fs.read)
    monkeypatch.setattr(fs, "read", paused)
    preview = asyncio.create_task(runtime.inspect_async("teams"))
    try:
        await asyncio.wait_for(paused.started.wait(), 2)
        runtime.agent.policy.set_denied_tools({"read"})
        paused.release.set()
        result = await preview
        proposal = result["data"]["teams"][0]["changes"][0]
        assert proposal["preview_state"] == "unavailable" and proposal["diff"] == ""
        assert "answer = 42" not in json.dumps(result)
    finally:
        paused.release.set()
        await asyncio.gather(preview, return_exceptions=True)
        await runtime.close()


async def test_cancelled_inspection_waiters_do_not_spawn_more_workers_or_delay_close(
    setup, monkeypatch
):
    from gearfifth.inspection import fs

    runtime = await edited_runtime(setup)
    paused = PausedRead(fs.read)
    monkeypatch.setattr(fs, "read", paused)
    preview = asyncio.create_task(runtime.inspect_async("changes"))
    worker = None
    try:
        await asyncio.wait_for(paused.started.wait(), 2)
        worker = runtime._inspection_reader.task
        preview.cancel()
        with pytest.raises(asyncio.CancelledError):
            await preview
        for view in ("changes", "teams", "changes"):
            with pytest.raises(GearFifthError) as caught:
                await runtime.inspect_async(view)
            assert caught.value.code == "busy"
        assert (await runtime.inspect_async("plan"))["view"] == "plan"
        assert paused.calls == 1
        await asyncio.wait_for(runtime.close(), 1)
        paused.release.set()
        with pytest.raises(GearFifthError) as caught:
            await worker
        assert caught.value.code == "session_closed"
        with pytest.raises(GearFifthError) as caught:
            await runtime.inspect_async("changes")
        assert caught.value.code == "session_closed"
    finally:
        paused.release.set()
        await asyncio.gather(preview, *([worker] if worker else []), return_exceptions=True)
        await runtime.close()


async def test_slow_team_manifest_uses_captured_journal_and_keeps_status_responsive(
    setup, monkeypatch
):
    from gearfifth.core.team_storage import TeamStore

    runtime = await edited_runtime(setup)
    identifier = "a" * 24
    manifest = {
        "schema": 1,
        "id": identifier,
        "session": runtime.session.id,
        "workspace": str(runtime.workspace),
        "state": "running",
        "workers": [],
        "proposals": [],
    }
    await runtime.agent.teams.store.save(manifest)
    options = dict(runtime.agent.teams.options)
    paused = PausedRead(TeamStore.load)
    monkeypatch.setattr(TeamStore, "load", lambda store, key: paused(store, key))
    preview = asyncio.create_task(runtime.inspect_async("teams"))
    try:
        await asyncio.wait_for(paused.started.wait(), 2)
        assert runtime.status()["session_id"] == runtime.session.id
        runtime.agent.teams.options["enabled"] = not options["enabled"]
        runtime.agent._busy = True
        runtime.session.events[-1]["kind"]["sha256"] = "0" * 64
        paused.release.set()
        result = (await preview)["data"]
        assert result["enabled"] == options["enabled"]
        assert result["teams"][0]["id"] == identifier
        assert result["teams"][0]["state"] == "interrupted"
        assert result["teams"][0]["previous_state"] == "running"
        assert result["teams"][0]["unverified"]
    finally:
        runtime.agent._busy = False
        paused.release.set()
        await asyncio.gather(preview, return_exceptions=True)
        await runtime.close()


async def test_cancelled_waiter_observes_later_worker_error_and_allows_new_inspection(
    setup, monkeypatch
):
    from gearfifth import inspection

    runtime = await edited_runtime(setup)
    read = inspection.read_changes

    def fail(_):
        raise GearFifthError("io", "Read failed after caller disconnected")

    paused = PausedRead(fail)
    monkeypatch.setattr(inspection, "read_changes", paused)
    preview = asyncio.create_task(runtime.inspect_async("changes"))
    errors = []
    loop = asyncio.get_running_loop()
    old_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _, context: errors.append(context))
    try:
        await asyncio.wait_for(paused.started.wait(), 2)
        finished = asyncio.Event()
        worker = runtime._inspection_reader.task
        worker.add_done_callback(lambda _: finished.set())
        preview.cancel()
        with pytest.raises(asyncio.CancelledError):
            await preview
        paused.release.set()
        await asyncio.wait_for(finished.wait(), 2)
        assert runtime._inspection_reader.task is None
        del worker
        monkeypatch.setattr(inspection, "read_changes", read)
        assert (await runtime.inspect_async("changes"))["data"]["files"]
        assert not errors
    finally:
        loop.set_exception_handler(old_handler)
        paused.release.set()
        await asyncio.gather(preview, return_exceptions=True)
        await runtime.close()


def test_stuck_read_only_inspection_does_not_hold_process_shutdown(setup):
    import subprocess
    import sys

    home, workspace, config = setup
    script = """
import asyncio
import json
import sys
import threading
from pathlib import Path
from gearfifth import inspection
from gearfifth.providers.scripted import ScriptedProvider
from gearfifth.runtime import RuntimeFactories, open_runtime

async def main():
    runtime = await open_runtime(
        json.loads(sys.argv[3]), Path(sys.argv[2]), home=Path(sys.argv[1]),
        factories=RuntimeFactories(provider=lambda *_a, **_k: ScriptedProvider([])),
    )
    loop, started = asyncio.get_running_loop(), asyncio.Event()
    def stuck_read(snapshot):
        loop.call_soon_threadsafe(started.set)
        threading.Event().wait()
    inspection.read_changes = stuck_read
    asyncio.create_task(runtime.inspect_async("changes"))
    await asyncio.wait_for(started.wait(), 2)
    await runtime.close()
    print("runtime closed", flush=True)

asyncio.run(main())
print("process exiting", flush=True)
"""
    result = subprocess.run(
        [sys.executable, "-c", script, str(home), str(workspace), json.dumps(config)],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.splitlines() == ["runtime closed", "process exiting"]
    assert "exception was never retrieved" not in result.stderr.lower()


async def test_team_snapshot_keeps_only_twenty_latest_creation_ids_and_journal_bindings(setup):
    from gearfifth.inspection import capture_teams

    runtime = await edited_runtime(setup)
    try:
        for index in range(25):
            await runtime.agent._record(
                {
                    "type": "team_updated",
                    "team_id": f"{index:024x}",
                    "manifest": f"{index:024x}",
                    "state": "running",
                    "sha256": "1" * 64,
                }
            )
        for index in (0, 10):
            await runtime.agent._record(
                {
                    "type": "team_updated",
                    "team_id": f"{index:024x}",
                    "manifest": f"{index:024x}",
                    "state": "ready",
                    "sha256": "2" * 64,
                }
            )
        snapshot = capture_teams(runtime.agent)
        assert snapshot.options["older_teams"] == 5
        assert [event["kind"]["team_id"] for event in snapshot.session.events] == [
            f"{index:024x}" for index in range(5, 25)
        ]
        assert snapshot.session.events[5]["kind"]["sha256"] == "2" * 64
    finally:
        await runtime.close()


@pytest.mark.parametrize("view", [None, [], {}, 1, False])
async def test_public_inspection_rejects_nonstring_views_with_structured_error(setup, view):
    runtime = await edited_runtime(setup)
    try:
        with pytest.raises(GearFifthError) as caught:
            runtime.inspect(view)
        assert caught.value.code == "invalid_arguments"
        with pytest.raises(GearFifthError) as caught:
            await runtime.inspect_async(view)
        assert caught.value.code == "invalid_arguments"
    finally:
        await runtime.close()


async def test_cancelled_slow_changes_command_frees_controls_but_retains_worker(setup, monkeypatch):
    from gearfifth.inspection import fs

    runtime = await edited_runtime(setup)
    server = JsonServer(lambda _: asyncio.sleep(0))
    server.runtime, server.opened = runtime, True
    paused = PausedRead(fs.read)
    monkeypatch.setattr(fs, "read", paused)
    command = asyncio.create_task(server.dispatch("command", {"text": "/details changes"}))
    worker = None
    try:
        await asyncio.wait_for(paused.started.wait(), 2)
        worker = runtime._inspection_reader.task
        assert (await server.dispatch("status", {}))["busy"]
        assert (await server.dispatch("cancel", {}))["cancelled"]
        result = await asyncio.wait_for(command, 1)
        assert result["continue"] and "Inspection cancelled" in result["text"]
        assert not (await server.dispatch("status", {}))["busy"]
        with pytest.raises(GearFifthError) as caught:
            await server.dispatch("inspect", {"view": "changes"})
        assert caught.value.code == "busy"
        retry = await server.dispatch("command", {"text": "/details changes"})
        assert "already running" in retry["text"] and paused.calls == 1
        paused.release.set()
        await worker
        result = await server.dispatch("command", {"text": "/details changes"})
        assert "answer.py" in result["text"] and "answer = 42" in result["text"]
        assert len(runtime.provider.requests()) == 3
    finally:
        paused.release.set()
        await asyncio.gather(command, *([worker] if worker else []), return_exceptions=True)
        await server.close()
