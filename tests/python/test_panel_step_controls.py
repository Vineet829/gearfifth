"""A selected step can affect only its still-live foreground turn or its own job."""

import asyncio
import json
import shlex
import threading
from types import SimpleNamespace

import pytest
from activity_fixtures import Recorder, at
from test_agent_hold import kinds, started, until, write
from test_core import answer, call, project_python, setup
from test_panel_controls import held_in_first_reply, kinds_with_seq, model_now, runtime_for
from test_risk_agent import make_lab

from gearfifth.activity import ActivityModel
from gearfifth.activity_timeline import launched_job_id
from gearfifth.panel_controls import PanelControls
from gearfifth.protocol import GearFifthError
from gearfifth.session import Session, fork_session


async def test_scoped_controls_only_release_the_hold_that_was_displayed(tmp_path):
    agent, provider, session, workspace, _ = setup(
        tmp_path, [write("first.txt", "a"), write("next.txt", "b"), answer()]
    )
    model = ActivityModel()
    agent.event_sink = model.feed
    runtime = runtime_for(agent, session)
    controls = PanelControls(runtime)
    requested = []

    def hold():
        seq = runtime.current_task_seq()
        assert not controls.hold_requested(seq, session.id)
        requested.append(controls.control_step("hold", seq, session.id))
        assert controls.hold_requested(seq, session.id)
        assert not controls.hold_requested(seq, "other-session")
        assert not controls.control_step("hold", seq, session.id).ok

    held_in_first_reply(agent, provider, hold)
    task = asyncio.create_task(agent.run_task("write both"))
    try:
        await until(session, "task_held")
        seq = runtime.current_task_seq()
        assert seq == kinds_with_seq(session, "user_message")[0]
        assert requested[0].ok and controls.can_control_task(seq, session.id)
        assert not controls.hold_requested(seq, session.id)
        first = kinds_with_seq(session, "task_held")[0]
        assert model.snapshot(model_now(session)).hold.seq == first
        assert not controls.control_step("resume", seq, "different-session", first).ok
        assert not controls.control_step("hold", seq, session.id).ok
        assert not controls.control_step("resume", seq, session.id, True).ok
        assert controls.control_step("step", seq, session.id, first).ok
        assert not controls.hold_requested(seq, session.id)
        assert not controls.control_step("step", seq, session.id, first).ok
        assert not controls.control_step("resume", seq, session.id, first).ok
        await until(session, "task_held", 2)
        second = kinds_with_seq(session, "task_held")[1]
        assert second > first and model.snapshot(model_now(session)).hold.seq == second
        assert started(session) == ["a"] and not (workspace / "next.txt").exists()
        assert not controls.control_step("resume", seq, session.id, first).ok
        assert controls.control_step("resume", seq, session.id, second).ok
        assert (await asyncio.wait_for(task, 3))["stop"] == "completed"
        assert started(session) == ["a", "b"]
        assert not controls.can_control_task(seq, session.id)
        assert not controls.hold_requested(seq, session.id)
        assert not controls.control_step("hold", seq, session.id).ok
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        await agent.tools.close()
        session.close()


async def test_delayed_notes_and_stops_never_land_on_a_new_turn(tmp_path):
    agent, provider, session, _, _ = setup(tmp_path, [answer("First"), write("ignored", "a")])
    runtime = runtime_for(agent, session)
    external_cancel = asyncio.Event()
    delivery_threads = []

    def observe(event):
        if event.get("kind", {}).get("type") == "user_steering":
            delivery_threads.append(threading.get_ident())

    agent.event_sink = observe
    terminal = SimpleNamespace(active_cancel=external_cancel, request_stop=external_cancel.set)
    controls = PanelControls(runtime, SimpleNamespace(terminal=terminal))
    assert (await agent.run_task("first"))["stop"] == "completed"
    old = kinds_with_seq(session, "user_message")[0]
    delayed = controls.note_step(old, session.id, "previous step", "stale note")
    entered, release = asyncio.Event(), asyncio.Event()
    original = provider.stream

    async def stream(request, cancel=None):
        entered.set()
        await release.wait()
        async for event in original(request, cancel):
            yield event

    provider.stream = stream
    task = asyncio.create_task(agent.run_task("second", external_cancel))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        current = runtime.current_task_seq()
        assert current > old
        assert not (await delayed).ok and not controls.stop_task(old, session.id).ok
        assert not controls.stop_task(True, session.id).ok and not external_cancel.is_set()
        assert not (await controls.note_step(current, "other-session", "some step", "stale")).ok
        assert not (await controls.note_step(current, session.id, "some step", "  ")).ok
        note = await asyncio.to_thread(
            lambda: asyncio.run(
                controls.note_step(current, session.id, "0:03 · Read notes.md", "keep it")
            )
        )
        assert note.ok and note.value["accepted"]
        assert delivery_threads == [threading.get_ident()]
        (steering,) = kinds(session, "user_steering")
        assert (
            steering["task"] == current
            and steering["text"] == "[Note from you about 0:03 · Read notes.md] keep it"
        )
        assert controls.stop_task(current, session.id).ok and external_cancel.is_set()
        assert not controls.stop_task(current, session.id).ok
        release.set()
        assert (await asyncio.wait_for(task, 3))["stop"] == "cancelled"
        assert started(session) == []
        assert not (await controls.note_step(current, session.id, "last", "late")).ok
        assert len(kinds(session, "user_steering")) == 1
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        await agent.tools.close()
        session.close()


async def test_an_open_approval_must_be_answered_in_its_own_review(tmp_path):
    agent, _, session, workspace, _ = setup(tmp_path, [write("reviewed.txt", "a"), answer()])
    runtime = runtime_for(agent, session)
    controls = PanelControls(runtime)
    asked, release = asyncio.Event(), asyncio.Event()

    async def approve(request):
        asked.set()
        await release.wait()
        return {"decision": "approve", "scope": "once"}

    agent.approver = approve
    task = asyncio.create_task(agent.run_task("write a file"))
    try:
        await asyncio.wait_for(asked.wait(), 2)
        seq = runtime.current_task_seq()
        assert seq and not controls.can_control_task(seq, session.id)
        assert not controls.stop_task(seq, session.id).ok
        with pytest.raises(GearFifthError, match="question is open"):
            runtime.stop_task(seq)
        assert not controls.control_step("hold", seq, session.id).ok
        assert not (await controls.note_step(seq, session.id, "write", "go ahead")).ok
        assert not task.done() and started(session) == [] and not kinds(session, "user_steering")
        release.set()
        assert (await asyncio.wait_for(task, 3))["stop"] == "completed"
        assert (workspace / "reviewed.txt").read_text() == "reviewed.txt"
    finally:
        release.set()
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        await agent.tools.close()
        session.close()


async def test_a_resumed_session_can_stop_its_real_job_but_a_fork_cannot(tmp_path, monkeypatch):
    lab = make_lab(tmp_path, monkeypatch)
    project_python(tmp_path, monkeypatch)
    lab.guard()
    provider_call = "owned-worker-" + "x" * 125
    agent, _, session, workspace, _ = setup(
        tmp_path,
        [
            call(
                "background", {"command": "python3 worker.py", "timeout_ms": 30000}, provider_call
            ),
            answer(),
        ],
    )
    (workspace / "worker.py").write_text(
        'import time\nwith open("starts", "a") as log:\n    log.write("launched\\n")\ntime.sleep(30)\n'
    )
    store = agent.tools.jobs
    job = None
    try:
        assert (await agent.run_task("run the worker"))["stop"] == "completed"
        (result,) = kinds(session, "tool_finished")
        job = launched_job_id(result["result"])
        receipt_call = result["result"]["call_id"]
        assert receipt_call != provider_call  # the agent normalizes unsupported provider IDs
        assert job is not None, result["result"].get("error")
        starts = workspace / "starts"
        for _ in range(200):
            if starts.is_file() and starts.read_text() == "launched\n":
                break
            await asyncio.sleep(0.01)
        assert starts.read_text() == "launched\n"
        runtime = runtime_for(agent, session)
        controls = PanelControls(runtime)
        assert controls.owns_job(job, receipt_call, session.id)
        assert not controls.owns_job(job, provider_call, session.id)
        assert not controls.owns_job(job, receipt_call + "extra", session.id)
        assert not (await controls.stop_job(job, receipt_call, "other-session")).ok
        info = await asyncio.to_thread(store.get, job)
        assert info["call_id"] == receipt_call
        model = ActivityModel()
        for event in session.events:
            model.feed(event)
        model.jobs([info])
        rows = model.snapshot(model_now(session)).timeline
        assert [row.job_id for row in rows if row.job_id] == [job]
        (process,) = [row for row in rows if row.job_id]
        assert process.running and process.step_ids == (receipt_call,)
        assert (
            process.result_seq is None
            and process.job_launch_seq == kinds_with_seq(session, "tool_finished")[0]
        )
        assert all(row.job_launch_seq is None for row in rows if row is not process)
        assert process.text == "Background job · worker.py"
        assert process.detail == (
            "Command python3 worker.py",
            f"Job {job}",
            "Permission · Approved once",
        )
        forked = fork_session(session.directory, session.id)
        child = Session(session.directory, forked["id"], resume=True)
        try:
            other = PanelControls(runtime_for(agent, child))
            assert not other.owns_job(job, receipt_call, child.id)
            assert not (await other.stop_job(job, receipt_call, child.id)).ok
            assert (await asyncio.to_thread(store.get, job))["active"]
        finally:
            child.close()
        original_id = session.id
        session.close()
        session = Session(session.directory, original_id, resume=True)
        resumed = PanelControls(runtime_for(agent, session))
        assert resumed.owns_job(job, receipt_call, session.id)
        assert (await resumed.stop_job(job, receipt_call, session.id)).ok
        info = await asyncio.to_thread(store.get, job)
        assert info["state"] == "cancelled" and not info["active"]
        assert not (await resumed.stop_job(job, receipt_call, session.id)).ok
        assert starts.read_text() == "launched\n"
    finally:
        if job and (await asyncio.to_thread(store.get, job))["active"]:
            await asyncio.to_thread(store.stop, job)
        agent.close()
        await agent.tools.close()
        session.close()


JOB = "job-123456789abc"


@pytest.mark.parametrize(
    ("command", "target"),
    [
        (
            "KEY=SECRET python3 -u tools/index_notes.py --password SECRET",
            "python3 tools/index_notes.py",
        ),
        ("python3 tools/render_preview.py && echo SECRET", "python3 tools/render_preview.py"),
        ("node 'scripts/render preview.mjs' SECRET", "node 'scripts/render preview.mjs'"),
        ("python3 -c 'print(\"SECRET\")' fake.py", None),
        ("python3 -X SECRET fake.py", None),
        ("python3 ../SECRET/script.py", None),
        ("python3 /private/SECRET/script.py", None),
        ("python3 .private/SECRET.py", None),
        ('python3 "tools/$SECRET.py"', None),
        ("echo SECRET.py --more", None),
    ],
)
def test_job_inspector_shows_only_the_argv_script_matching_its_launch(command, target):
    log = Recorder()
    log.ask(0, "launch")
    log.model(1, [("c", "background", {"command": command})])
    log.started(2, "c", "background", f"Run: {command}", effects=("execute", "background"))
    log.finished(3, "c", output=json.dumps({"id": JOB}))
    model = ActivityModel()
    for event in log.events:
        model.feed(event)
    model.jobs([{"id": JOB, "call_id": "c", "state": "running", "command": "FAKE store summary"}])
    (process,) = [row for row in model.snapshot(at(4)).timeline if row.job_id == JOB]
    label = shlex.split(target)[-1].rsplit("/", 1)[-1] if target else command.split()[0]
    assert process.text == f"Background job · {label}"
    assert process.detail == ((f"Command {target}",) if target else ()) + (f"Job {JOB}",)
    assert "SECRET" not in repr(process) and "FAKE" not in repr(process)


def job_controls(store, *, tool="background", **receipt_changes):
    result = {
        "call_id": "a",
        "status": "success",
        "output": json.dumps({"id": JOB}),
        **receipt_changes,
    }
    kinds = [
        {"type": "tool_started", "call_id": "a", "tool": tool, "fingerprint": "fingerprint"},
        {"type": "tool_finished", "result": result},
    ]
    session = SimpleNamespace(
        id="origin", events=[{"session": "origin", "kind": kind} for kind in kinds]
    )
    runtime = SimpleNamespace(session=session, tools=SimpleNamespace(jobs=store), _closed=False)
    return PanelControls(runtime)


@pytest.mark.parametrize(
    "receipt",
    [
        {"status": "failed"},
        {"error": {"code": "cancelled"}},
        {"exit_code": 7},
        {"output": "missing"},
        {"output": '{"id":"invalid"}'},
        {"output": "x" * 8193},
    ],
)
def test_arbitrary_tool_output_is_never_a_background_ownership_receipt(receipt):
    assert not job_controls(None, **receipt).owns_job(JOB, "a", "origin")
    assert not job_controls(None, tool="read").owns_job(JOB, "a", "origin")


@pytest.mark.parametrize(
    "changes",
    [
        {"id": "job-different123"},
        {"call_id": "other"},
        {"fingerprint": "other"},
        {"state": "exited"},
        {"active": False},
        {"stop_requested": True},
    ],
)
async def test_registry_identity_and_liveness_are_checked_before_stopping(changes):
    info = {"id": JOB, "call_id": "a", "state": "running", "active": True, **changes}
    calls = []
    store = SimpleNamespace(get=lambda identifier: info, stop=calls.append)
    controls = job_controls(store)
    assert not (await controls.stop_job(JOB, "a", "origin")).ok
    assert calls == []


@pytest.mark.parametrize(
    ("state", "requested", "ok", "message"),
    [
        ("running", True, True, "Background job stop requested"),
        ("running", False, False, "The job is still active with no confirmed stop"),
        ("exited", False, False, "The job ended before its stop was confirmed"),
        ("unknown", False, False, "The background job's outcome is unknown"),
    ],
)
async def test_stop_receipt_reports_the_final_registry_observation(state, requested, ok, message):
    info = {"id": JOB, "state": "running", "active": True}
    stopped = {"id": JOB, "state": state, "stop_requested": requested}
    controls = job_controls(
        SimpleNamespace(get=lambda identifier: info, stop=lambda identifier: stopped)
    )
    result = await controls.stop_job(JOB, "a", "origin")
    assert (result.ok, result.words) == (ok, message)


async def test_a_session_closed_while_checking_the_job_cannot_still_stop_it():
    checked, release = threading.Event(), threading.Event()
    calls = []

    def get(identifier):
        checked.set()
        assert release.wait(timeout=2)
        return {"id": JOB, "call_id": "a", "state": "running", "active": True}

    controls = job_controls(SimpleNamespace(get=get, stop=calls.append))
    pending = asyncio.create_task(controls.stop_job(JOB, "a", "origin"))
    assert await asyncio.to_thread(checked.wait, 2)
    controls.runtime._closed = True
    release.set()
    assert not (await pending).ok and calls == []
