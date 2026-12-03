"""Switching between Ask, Auto and Sandbox in a session, with real command isolation where it
exists."""

import asyncio
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from gearfifth.config import default_config
from gearfifth.execution import Executor, default_backend, sandbox_isolation
from gearfifth.execution import jobs as jobs_module
from gearfifth.execution.jobs import JobStore
from gearfifth.execution.sandbox import cleanup_scratch
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.runtime_settings import fork_prefix, resumed_config
from gearfifth.session import load

HOST = {"kind": "host"}


async def isolation_problem(workspace) -> str | None:
    """Why this computer cannot isolate commands for Auto, or None when it can."""
    try:
        executor = Executor(workspace, sandbox_isolation(HOST))
        try:
            await executor.probe()
        finally:
            executor.close()
    except GearFifthError as error:
        required = (
            sys.platform == "darwin" or os.environ.get("GEARFIFTH_LINUX_ISOLATION_REQUIRED") == "1"
        )
        assert not required, f"OS isolation is required here but unavailable: {error.message}"
        return error.message
    return None


def isolation_reason(workspace) -> str | None:
    return asyncio.run(isolation_problem(workspace))


@pytest.fixture
def folders(tmp_path, monkeypatch):
    # "outside" is a folder of the test's own home: a folder under the temporary root
    # counts as scratch space where that root is under /tmp, as on Linux.
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    outside = home / "outside"
    for folder in (home, workspace, outside):
        folder.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return home, workspace.resolve(), outside.resolve()


@pytest.fixture
def isolated(folders):
    reason = isolation_reason(folders[1])
    if reason is not None:
        pytest.skip(f"OS command isolation is unavailable here: {reason}")
    return folders


async def open_session(folders, replies, approver=None, **options):
    home, workspace, _ = folders
    config = default_config()
    config["mode"] = "build"
    provider = ScriptedProvider(replies)
    factories = RuntimeFactories(provider=lambda *_args, **_kwargs: provider)
    return await open_runtime(
        config, workspace, home=home, factories=factories, approver=approver, **options
    )


def changes(runtime):
    return [
        event["kind"]
        for event in runtime.session.events
        if event["kind"]["type"] == "policy_changed"
    ]


async def test_auto_runs_on_this_computer_and_sandbox_mode_isolates_new_commands(isolated):
    _, workspace, outside = isolated
    asked = []

    async def approver(request):
        asked.append(request["action"]["summary"])
        return {"decision": "approve", "scope": "once"}

    write = "printf changed > {}"
    runtime = await open_session(
        isolated,
        [
            tool_reply("auto", "shell", {"command": write.format(outside / "auto.txt")}),
            text_reply("Done in Auto"),
            tool_reply("sandbox", "shell", {"command": write.format(outside / "sandbox.txt")}),
            text_reply("Done in Sandbox"),
            tool_reply("ask", "shell", {"command": write.format(outside / "ask.txt")}),
            text_reply("Done in Ask"),
        ],
        approver,
    )
    try:
        agent = runtime.agent
        assert agent.policy.approval == "remember" and agent.policy.enforcement == HOST
        assert "web_fetch" in {spec["name"] for spec in agent.tool_specs()}
        assert agent.isolation_after_ask() == HOST

        switched = await agent.set_approval("auto")
        assert switched == {
            "approval": "auto",
            "enforcement": HOST,
            "previous": {"approval": "remember", "enforcement": HOST},
            "changed": True,
        }
        assert runtime.tools.executor.enforcement == HOST and runtime.tools.executor.sandbox is None
        assert runtime.tools.policy.approval == "auto"
        assert "web_fetch" in {spec["name"] for spec in agent.tool_specs()}
        report = await runtime.send("Write outside the folder")
        # Writing outside the workspace cannot be undone, so Auto asks; approved, the
        # command runs on this computer.
        assert report["stop"] == "completed" and len(asked) == 1
        assert (outside / "auto.txt").read_text() == "changed"

        switched = await agent.set_approval("sandbox")
        sandbox = sandbox_isolation(HOST)
        assert sandbox["network"] is True
        assert switched == {
            "approval": "auto",
            "enforcement": sandbox,
            "previous": {"approval": "auto", "enforcement": HOST},
            "changed": True,
        }
        assert runtime.tools.executor.enforcement == sandbox
        assert runtime.tools.policy.enforcement == sandbox
        # The sandbox has the network on, so web pages stay offered.
        assert "web_fetch" in {spec["name"] for spec in agent.tool_specs()}
        report = await runtime.send("Write outside the folder in the sandbox")
        # Sandbox mode asks nothing; the sandbox keeps the command inside the folder.
        assert report["stop"] == "completed" and len(asked) == 1
        assert not (outside / "sandbox.txt").exists(), "a command ran outside the sandbox"

        back = await agent.set_approval("ask")
        assert back["approval"] == "remember" and back["enforcement"] == HOST
        assert runtime.tools.executor.enforcement == HOST and runtime.tools.executor.sandbox is None
        await runtime.send("Write outside the folder again")
        assert len(asked) == 2, "Ask did not ask before the command"
        assert (outside / "ask.txt").read_text() == "changed"

        recorded = changes(runtime)
        assert [(kind["approval"], kind["enforcement"]) for kind in recorded] == [
            ("auto", HOST),
            ("auto", sandbox),
            ("remember", HOST),
        ]
        assert [kind["summary"] for kind in recorded] == [
            "Switched to Auto",
            "Switched to Sandbox",
            "Switched to Ask",
        ]
        assert recorded[2]["previous"] == {"approval": "auto", "enforcement": sandbox}
        assert all(kind["by"] == "user" for kind in recorded)
    finally:
        await runtime.close()


async def test_a_session_already_isolated_keeps_its_sandbox_for_sandbox_mode(isolated):
    home, workspace, _ = isolated
    read_only = {**sandbox_isolation(HOST), "fs": "read_only"}
    config = default_config()
    config.update(mode="build", enforcement=read_only)
    provider = ScriptedProvider([])
    runtime = await open_runtime(
        config,
        workspace,
        home=home,
        factories=RuntimeFactories(provider=lambda *_args, **_kwargs: provider),
    )
    try:
        executor = runtime.tools.executor
        sandbox = executor.sandbox
        again = await runtime.agent.set_approval("sandbox")
        assert again["changed"] is False and runtime.tools.executor.sandbox is sandbox
        assert runtime.agent.isolation_after_ask() == HOST
        back = await runtime.agent.set_approval("ask")
        assert back["approval"] == "remember" and back["enforcement"] == HOST
        # /sandbox returns to the session's own read-only sandbox.
        assert (await runtime.agent.set_approval("sandbox"))["enforcement"] == read_only
        auto = await runtime.agent.set_approval("auto")
        assert auto["enforcement"] == HOST and len(changes(runtime)) == 3
    finally:
        await runtime.close()


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (GearFifthError("isolation_unavailable", "seatbelt self-check failed: denied"), "denied"),
        (GearFifthError("io", "Cannot launch command: missing"), "Cannot launch command"),
        (OSError("no space left"), "the sandbox cannot be prepared: no space left"),
    ],
)
async def test_a_failed_self_check_leaves_the_session_exactly_as_it_was(
    folders, monkeypatch, failure, message
):
    runtime = await open_session(folders, [])
    try:
        agent, tools = runtime.agent, runtime.tools
        executor = tools.executor

        def state():
            return (
                agent.policy.approval,
                agent.policy.enforcement,
                agent.policy.revision,
                tools.policy.approval,
                tools.policy.enforcement,
                tools.policy.revision,
                executor.enforcement,
                executor.sandbox,
                len(runtime.session.events),
            )

        before = state()
        closed = []

        class Candidate:
            """Another isolation that this computer cannot provide."""

            def __init__(self, workspace, enforcement):
                if isinstance(failure, OSError):
                    raise failure
                self.sandbox = object()

            async def probe(self):
                raise failure

            def close(self):
                closed.append(self)

        monkeypatch.setattr("gearfifth.tools.Executor", Candidate)
        with pytest.raises(GearFifthError, match=message) as raised:
            await agent.set_approval("sandbox")
        assert raised.value.code == "isolation_unavailable"
        assert state() == before and tools.executor is executor and not agent._busy
        # A checked sandbox that failed is closed, not left behind.
        assert len(closed) == (0 if isinstance(failure, OSError) else 1)
    finally:
        await runtime.close()


async def test_no_switch_while_a_task_runs(folders):
    runtime = await open_session(folders, [])
    try:
        runtime.agent._busy = True
        with pytest.raises(GearFifthError, match="Stop the active task") as raised:
            await runtime.agent.set_approval("auto")
        assert raised.value.code == "busy" and runtime.agent.policy.approval == "remember"
        runtime.agent._busy = False
        with pytest.raises(GearFifthError, match="Choose ask, auto or sandbox"):
            await runtime.agent.set_approval("always")
    finally:
        await runtime.close()


async def test_a_switch_drops_remembered_answers(folders, monkeypatch):
    runtime = await open_session(folders, [])
    try:
        agent = runtime.agent
        agent.policy.grants["same action"] = {}
        monkeypatch.setattr(agent, "tools", object())  # Tools that cannot change isolation.
        await agent.set_approval("auto")
        assert agent.policy.approval == "auto" and not agent.policy.grants
        await agent.set_approval("ask")
        assert agent.policy.approval == "remember" and agent.policy.enforcement == HOST
        with pytest.raises(GearFifthError, match="cannot change isolation"):
            await agent.set_approval("sandbox")
    finally:
        monkeypatch.undo()
        await runtime.close()


async def wait_for_job(store, identifier, timeout=15):
    deadline = asyncio.get_running_loop().time() + timeout
    while (job := store.get(identifier))["active"] or job["state"] in {"starting", "running"}:
        assert asyncio.get_running_loop().time() < deadline, job
        await asyncio.sleep(0.05)
    return job


async def test_running_background_jobs_keep_their_isolation_across_switches(isolated):
    home, workspace, outside = isolated
    host_job = (
        f"while [ ! -e {workspace / 'go'} ]; do sleep 0.05; done;"
        f" printf host > {outside / 'host.txt'}"
    )
    # This job waits in its own temporary folder, then writes there after the sandbox
    # it started in is closed. Linux isolation admits only files that exist at launch.
    (workspace / "done.txt").write_text("")
    sandboxed_job = (
        'while [ ! -e "$TMPDIR/go" ]; do sleep 0.05; done;'
        ' printf scratch > "$TMPDIR/note" && cat "$TMPDIR/note" > done.txt;'
        f" printf escaped > {outside / 'sandboxed.txt'}"
    )

    async def approver(_request):
        return {"decision": "approve", "scope": "once"}

    runtime = await open_session(
        isolated,
        [
            tool_reply("host", "background", {"command": host_job}),
            text_reply("Started on the host"),
            tool_reply("sandboxed", "background", {"command": sandboxed_job}),
            text_reply("Started in the sandbox"),
        ],
        approver,
    )
    try:
        store = JobStore(home, workspace)
        await runtime.send("Start a job on the host")
        await runtime.agent.set_approval("sandbox")
        await runtime.send("Start a job in the sandbox")
        # Each sandboxed run gets a folder of its own in the scratch root; the job's is
        # the only one left there, since the self-check's went when it ended.
        (scratch,) = runtime.tools.executor.sandbox.scratch_root.glob("cmd-*")
        jobs = {job["call_id"]: job for job in store.list()}
        assert jobs["host"]["enforcement"] == HOST
        assert jobs["sandboxed"]["enforcement"] == sandbox_isolation(HOST)
        await runtime.agent.set_approval("ask")
        assert runtime.tools.executor.sandbox is None
        (workspace / "go").touch()
        (scratch / "go").touch()  # The job's lease kept its temporary folder.
        host = await wait_for_job(store, jobs["host"]["id"])
        sandboxed = await wait_for_job(store, jobs["sandboxed"]["id"])
        assert host["state"] == "exited" and host["exit_code"] == 0
        assert (outside / "host.txt").read_text() == "host"
        assert sandboxed["state"] == "exited" and sandboxed["exit_code"] != 0
        assert (workspace / "done.txt").read_text() == "scratch"
        assert not (outside / "sandboxed.txt").exists()
        assert not scratch.exists()  # It went when the job ended.
    finally:
        await runtime.close()


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def until(check, timeout=10):
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        assert asyncio.get_running_loop().time() < deadline, "timed out"
        await asyncio.sleep(0.05)


# In the Linux sandbox a job's processes end with its supervisor (bubblewrap's
# --die-with-parent); under Seatbelt they keep running and a look finds them.
LINUX_SANDBOX = default_backend() == "bubblewrap"


async def job_process(store, identifier):
    """The job's own process as this system sees it: the PID in its record. Inside the
    Linux sandbox the command's $$ is a PID of the sandbox's own namespace."""
    meta = store.path(identifier) / "meta.json"
    await until(lambda: (json.loads(meta.read_text()).get("owner") or {}).get("pid"))
    return json.loads(meta.read_text())["owner"]["pid"]


async def test_a_sandboxed_job_whose_supervisor_was_killed_is_stopped_with_its_folder(isolated):
    # A job started in Sandbox mode keeps its sandbox folder after a switch to Ask. When its
    # supervisor is killed, its command, inside the sandbox, is still found and
    # stopped under Seatbelt; in the Linux sandbox it ends with its supervisor, and a
    # look reports it ended. Either way its folder goes once nothing of the job runs.
    home, workspace, _ = isolated
    (workspace / "job.pid").write_text("")  # Linux isolation admits only existing files.
    job = 'echo $$ > job.pid; while [ ! -e "$TMPDIR/go" ]; do sleep 0.05; done'
    runtime = await open_session(
        isolated,
        [tool_reply("sandboxed", "background", {"command": job}), text_reply("Started")],
        lambda _request: {"decision": "approve", "scope": "once"},
    )
    store, pid, root = JobStore(home, workspace), None, None
    try:
        await runtime.agent.set_approval("sandbox")
        root = runtime.tools.executor.sandbox.scratch_root
        await runtime.send("Start a job in the sandbox")
        (info,) = store.list()
        await until(lambda: (workspace / "job.pid").read_text().strip())
        pid = await job_process(store, info["id"])
        temporary = Path(store.get(info["id"])["temporary"])
        assert temporary.parent == root and temporary.exists()
        await runtime.agent.set_approval("ask")
        supervisor = supervisor_of(info["id"])
        os.kill(supervisor, signal.SIGKILL)
        await until(lambda: not alive(supervisor))
        if LINUX_SANDBOX:
            await until(lambda: not alive(pid))
            seen = store.get(info["id"])
            assert seen["state"] == "unknown" and not seen["active"], seen
            assert "the Linux sandbox ended its command with it" in seen["error"]
            assert not temporary.exists() and not root.exists()
            return
        assert root.exists(), "the folder of a job that still runs was removed"
        seen = store.get(info["id"])
        assert seen["state"] == "running" and not seen["supervisor"] and pid in seen["processes"]
        assert temporary.exists()
        stopped = store.stop(info["id"])
        assert stopped["state"] == "cancelled" and not alive(pid)
        assert not temporary.exists() and not root.exists()
    finally:
        if pid is not None and alive(pid):
            os.killpg(pid, signal.SIGKILL)
        await runtime.close()
        if root is not None:
            cleanup_scratch(root)  # Only once nothing holds its lease.


@pytest.mark.skipif(LINUX_SANDBOX, reason="the Linux sandbox ends a job with its supervisor")
async def test_a_lost_sandboxed_jobs_folders_outlast_its_session_while_it_runs(isolated):
    # Its supervisor is killed, then the session that started it ends: the job's
    # command still runs, and keeps its temporary folder and the sandbox folder
    # around it; both go once it is stopped.
    home, workspace, _ = isolated
    (workspace / "job.pid").write_text("")
    job = 'echo $$ > job.pid; while [ ! -e "$TMPDIR/go" ]; do sleep 0.05; done'
    runtime = await open_session(
        isolated,
        [tool_reply("sandboxed", "background", {"command": job}), text_reply("Started")],
        lambda _request: {"decision": "approve", "scope": "once"},
    )
    store, pid, root, closed = JobStore(home, workspace), None, None, False
    try:
        await runtime.agent.set_approval("sandbox")
        root = runtime.tools.executor.sandbox.scratch_root
        await runtime.send("Start a job in the sandbox")
        (info,) = store.list()
        await until(lambda: (workspace / "job.pid").read_text().strip())
        pid = await job_process(store, info["id"])
        temporary = Path(store.get(info["id"])["temporary"])
        supervisor = supervisor_of(info["id"])
        os.kill(supervisor, signal.SIGKILL)
        await until(lambda: not alive(supervisor))
        await runtime.close()
        closed = True
        assert alive(pid), "the job's command ended with its session"
        assert temporary.exists() and root.exists(), "removed while the job still runs"
        stopped = store.stop(info["id"])
        assert stopped["state"] == "cancelled" and not alive(pid), stopped
        assert not temporary.exists() and not root.exists()
    finally:
        if pid is not None and alive(pid):
            os.killpg(pid, signal.SIGKILL)
        if not closed:
            await runtime.close()
        if root is not None:
            cleanup_scratch(root)  # Only once nothing holds its lease.


def supervisor_of(identifier):
    pattern = rf"gearfifth\.execution\.supervisor [^ ]*/{identifier} "
    found = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
    (supervisor,) = [int(word) for word in found.stdout.split()]
    return supervisor


async def sandboxed_jobs(isolated, commands):
    """A session on Auto that starts each (call ID, command, time limit) as a job."""
    replies = [
        tool_reply(call_id, "background", {"command": command, "timeout_ms": limit})
        for call_id, command, limit in commands
    ]
    runtime = await open_session(
        isolated,
        [*replies, text_reply("Started")],
        lambda _request: {"decision": "approve", "scope": "once"},
    )
    await runtime.agent.set_approval("sandbox")
    await runtime.send("Start the jobs in the sandbox")
    jobs = {job["call_id"]: job for job in JobStore(isolated[0], isolated[1]).list()}
    return runtime, jobs


async def test_a_sandboxed_jobs_own_folder_goes_when_it_is_stopped_or_reaches_its_limit(isolated):
    # Each sandboxed job has a temporary folder of its own, removed however it ends.
    home, workspace, _ = isolated
    runtime, jobs = await sandboxed_jobs(
        isolated, [("stopped", "exec sleep 30", 30000), ("limited", "exec sleep 30", 1500)]
    )
    store = JobStore(home, workspace)
    try:
        folders = {name: Path(job["temporary"]) for name, job in jobs.items()}
        assert all(folder.is_dir() for folder in folders.values())
        assert len(set(folders.values())) == 2
        store.stop(jobs["stopped"]["id"])
        assert (await wait_for_job(store, jobs["stopped"]["id"]))["state"] == "cancelled"
        assert not folders["stopped"].exists() and folders["limited"].exists()
        assert (await wait_for_job(store, jobs["limited"]["id"]))["state"] == "timed_out"
        assert not folders["limited"].exists()
    finally:
        for job in store.list():
            if job["active"]:
                store.stop(job["id"])
        await runtime.close()


async def test_a_lost_sandboxed_jobs_own_folder_goes_at_its_limit_and_when_found_ended(isolated):
    # Two jobs whose supervisors are killed. Under Seatbelt one is stopped at the first
    # look after its time limit, and the other's command is gone by itself when it is
    # looked at. In the Linux sandbox both end with their supervisors and are found
    # ended. Each job's own folder goes once nothing of it runs.
    home, workspace, _ = isolated
    for name in ("limited", "ended"):
        (workspace / f"{name}.pid").write_text("")  # Linux isolation: existing files only.
    runtime, jobs = await sandboxed_jobs(
        isolated,
        [
            ("limited", "echo $$ > limited.pid; exec sleep 30", 1500),
            ("ended", "echo $$ > ended.pid; exec sleep 30", 30000),
        ],
    )
    store, pids = JobStore(home, workspace), {}
    try:
        for name in jobs:
            await until(lambda: (workspace / f"{name}.pid").read_text().strip())
            pids[name] = await job_process(store, jobs[name]["id"])
            supervisor = supervisor_of(jobs[name]["id"])
            os.kill(supervisor, signal.SIGKILL)
            await until(lambda: not alive(supervisor))
        folders = {name: Path(job["temporary"]) for name, job in jobs.items()}
        if LINUX_SANDBOX:
            for name in jobs:
                await until(lambda: not alive(pids[name]))
                seen = store.get(jobs[name]["id"])
                assert seen["state"] == "unknown" and not seen["active"], seen
                assert "the Linux sandbox ended its command with it" in seen["error"]
                assert not folders[name].exists()
            return
        os.killpg(pids["ended"], signal.SIGKILL)
        await until(lambda: not alive(pids["ended"]))
        ended = store.get(jobs["ended"]["id"])
        assert ended["state"] == "unknown" and "no longer running" in ended["error"]
        assert not folders["ended"].exists() and folders["limited"].exists()
        record = store.get(jobs["limited"]["id"])
        assert record["state"] == "running" and not record["supervisor"]
        while time.time() * 1000 < record["started_ms"] + 1500:
            await asyncio.sleep(0.05)
        assert store.get(jobs["limited"]["id"])["state"] == "timed_out"
        assert not alive(pids["limited"]) and not folders["limited"].exists()
    finally:
        for pid in pids.values():
            if alive(pid):
                os.killpg(pid, signal.SIGKILL)
        await runtime.close()


async def test_a_sandboxed_job_that_never_ran_leaves_no_folder(isolated, monkeypatch):
    # A start that gives up before it confirmed the job: the command never runs, and
    # its own temporary folder goes at once.
    home, workspace, _ = isolated
    monkeypatch.setattr(jobs_module, "READY_WAIT", 0.0)
    runtime, jobs = await sandboxed_jobs(isolated, [("never", "echo ran > ran.txt", 30000)])
    store = JobStore(home, workspace)
    try:
        (job,) = jobs.values()
        await until(lambda: not store.get(job["id"])["active"])
        assert store.get(job["id"])["state"] == "failed"
        assert job["temporary"] and not Path(job["temporary"]).exists()
        await asyncio.sleep(0.5)
        assert not (workspace / "ran.txt").exists()
    finally:
        await runtime.close()


async def test_sandbox_mode_refuses_stopping_a_job_that_runs_outside_its_sandbox(isolated):
    from gearfifth.policy import JOB_OUTSIDE, SANDBOX_ASKS_NOTHING

    home, workspace, _ = isolated
    asked = []

    async def approver(request):
        asked.append(request)
        return {"decision": "reject", "note": "User declined"}

    wait = f"while [ ! -e {workspace / 'go'} ]; do sleep 0.05; done"
    replies = [tool_reply("host", "background", {"command": wait}), text_reply("Started")]
    runtime = await open_session(
        isolated, replies, lambda request: {"decision": "approve", "scope": "once"}
    )
    store = JobStore(home, workspace)
    try:
        await runtime.send("Start a job on this machine")
        runtime.agent.approver = approver
        await runtime.agent.set_approval("sandbox")
        (host,) = store.list()
        assert host["enforcement"] == HOST
        runtime.provider.replies.extend(
            [
                tool_reply("sandboxed", "background", {"command": "sleep 30"}),
                tool_reply("stop-host", "job_stop", {"id": host["id"]}),
                text_reply("Tried both"),
            ]
        )
        await runtime.send("Start one in the sandbox, then stop the first")
        # Sandbox mode asks nothing: what it would have to ask is refused, and says why.
        assert asked == []
        (refused,) = [
            event["kind"]["error"]
            for event in runtime.session.events
            if event["kind"]["type"] == "tool_call_rejected"
            and event["kind"]["call_id"] == "stop-host"
        ]
        assert refused["code"] == "policy_denied"
        assert refused["message"].splitlines() == [JOB_OUTSIDE, SANDBOX_ASKS_NOTHING]
        assert store.get(host["id"])["active"], "a job outside the sandbox stopped"
        # A job that runs in the sandbox is stopped without a question.
        (sandboxed,) = [job for job in store.list() if job["call_id"] == "sandboxed"]
        runtime.provider.replies.extend(
            [tool_reply("stop-own", "job_stop", {"id": sandboxed["id"]}), text_reply("Stopped")]
        )
        await runtime.send("Stop the sandboxed job")
        assert asked == []
        assert (await wait_for_job(store, sandboxed["id"]))["state"] == "cancelled"
    finally:
        (workspace / "go").touch()
        for job in store.list():
            if job["active"]:
                store.stop(job["id"])
        await runtime.close()


async def test_ask_in_a_session_that_opened_in_the_sandbox_runs_on_this_computer(isolated):
    home, workspace, _ = isolated
    sandbox = sandbox_isolation(HOST)
    config = default_config()
    config.update(mode="build", approval="auto", enforcement=sandbox)
    provider = ScriptedProvider([])
    factories = RuntimeFactories(provider=lambda *_args, **_kwargs: provider)
    runtime = await open_runtime(config, workspace, home=home, factories=factories)
    try:
        session = runtime.session.id
    finally:
        await runtime.close()
    runtime = await open_runtime(
        config, workspace, home=home, factories=factories, session_id=session, action="resume"
    )
    try:
        assert runtime.tools.executor.enforcement == sandbox
        back = await runtime.agent.set_approval("ask")
        assert back["approval"] == "remember" and back["enforcement"] == HOST
        assert runtime.tools.executor.enforcement == HOST
        # /sandbox returns to the session's own sandbox.
        assert (await runtime.agent.set_approval("sandbox"))["enforcement"] == sandbox
    finally:
        await runtime.close()


async def test_a_session_with_a_failed_journal_does_not_switch(folders):
    runtime = await open_session(folders, [])
    try:
        runtime.agent._broken = True
        with pytest.raises(GearFifthError, match="resume to recover") as raised:
            await runtime.agent.set_approval("auto")
        assert raised.value.code == "session_io"
        assert runtime.agent.policy.approval == "remember"
        assert runtime.tools.executor.enforcement == HOST
    finally:
        runtime.agent._broken = False
        await runtime.close()


# Resume and fork take the last switch between Ask, Auto and Sandbox.


async def reopen(
    folders, session_id, replies, approver=None, *, action="resume", after=None, **options
):
    """Resume or fork a saved session as the CLI and the protocol server do."""
    home, workspace, _ = folders
    events = load(home / ".gearfifth/sessions" / f"{session_id}.jsonl")["events"]
    if action == "fork":
        events, after = fork_prefix(events, after)
    names = ("provider", "model", "endpoint", "api_key_env", "approval", "sandbox")
    args = SimpleNamespace(
        **dict.fromkeys(names), sandbox_network=False, trust_project=False, **options
    )
    config = resumed_config(args, workspace, events, home=home)
    provider = ScriptedProvider(replies)
    factories = RuntimeFactories(provider=lambda *_args, **_kwargs: provider)
    return await open_runtime(
        config,
        workspace,
        home=home,
        factories=factories,
        approver=approver,
        session_id=session_id,
        action=action,
        after=after,
    )


async def test_a_session_in_sandbox_mode_resumes_and_forks_in_its_sandbox(isolated):
    _, _, outside = isolated
    sandbox = sandbox_isolation(HOST)
    runtime = await open_session(isolated, [text_reply("Done on Ask"), text_reply("Done")])
    try:
        await runtime.send("First task")
        await runtime.agent.set_approval("sandbox")
        await runtime.send("Second task")
        session = runtime.session.id
    finally:
        await runtime.close()
    asked = []

    async def approver(request):
        asked.append(request)
        return {"decision": "approve", "scope": "once"}

    write = f"printf escaped > {outside / 'resumed.txt'}"
    replies = [tool_reply("resumed", "shell", {"command": write}), text_reply("Done")]
    resumed = await reopen(isolated, session, replies, approver)
    try:
        assert (resumed.config["approval"], resumed.config["enforcement"]) == ("remember", sandbox)
        assert resumed.tools.executor.enforcement == sandbox
        assert not [line for line in resumed.warnings if "Sandbox" in line]
        report = await resumed.send("Write outside the folder")
        # Sandbox mode asks nothing; the sandbox stops the write.
        assert report["stop"] == "completed" and asked == []
        assert not (outside / "resumed.txt").exists(), "a command ran outside the sandbox"
        assert resumed.agent.isolation_after_ask() == HOST
        back = await resumed.agent.set_approval("ask")
        assert back["approval"] == "remember" and back["enforcement"] == HOST
    finally:
        await resumed.close()
    # The session is on Ask on this computer now. Task 1 ran there; task 2 in the sandbox,
    # so a fork of it never isolates less.
    for after, enforcement in ((1, HOST), (2, sandbox)):
        forked = await reopen(isolated, session, [], action="fork", after=after)
        try:
            assert forked.agent.policy.approval == "remember"
            assert forked.tools.executor.enforcement == enforcement
        finally:
            await forked.close()


async def test_a_fork_takes_the_forked_tasks_switch_while_the_session_is_on_auto(isolated):
    runtime = await open_session(isolated, [text_reply("Done on Ask"), text_reply("Done in Auto")])
    try:
        await runtime.send("First task")
        await runtime.agent.set_approval("auto")
        await runtime.send("Second task")
        session = runtime.session.id
    finally:
        await runtime.close()
    # A fork takes the switch only when the switch comes before the end of its last
    # task; after task 1 it asks.
    for after, approval in ((1, "remember"), (2, "auto")):
        forked = await reopen(isolated, session, [], action="fork", after=after)
        try:
            assert forked.agent.policy.approval == approval
            assert forked.tools.executor.enforcement == HOST
        finally:
            await forked.close()


async def test_a_fork_made_after_leaving_auto_asks(isolated):
    """Auto for task one, then /ask after it: a fork of that task must not be on Auto."""
    home, workspace, _ = isolated
    runtime = await open_session(isolated, [text_reply("Done in Auto")])
    try:
        await runtime.agent.set_approval("auto")
        await runtime.send("Task one")
        back = await runtime.agent.set_approval("ask")
        assert back["approval"] == "remember" and back["enforcement"] == HOST
        session = runtime.session.id
    finally:
        await runtime.close()
    asked = []

    async def approver(request):
        asked.append(request["action"]["summary"])
        return {"decision": "reject", "note": "User declined"}

    replies = [tool_reply("f1", "shell", {"command": "touch forked.txt"}), text_reply("Done")]
    forked = await reopen(isolated, session, replies, approver, action="fork")
    try:
        # It asks as the session does now.
        assert forked.config["approval"] == forked.agent.policy.approval == "remember"
        assert forked.tools.executor.enforcement == HOST
        assert forked.warnings == [
            "The session was on Auto after this task and is on Ask now; using Ask"
        ]
        await forked.send("Make a file")
        assert asked == ["Run: touch forked.txt"]
        assert not (workspace / "forked.txt").exists()
    finally:
        await forked.close()
    # The protocol server forks through the same rule.
    from gearfifth.runtime_settings import resolve_open

    request = resolve_open(
        {"workspace": str(workspace), "session_id": session, "fork": True}, home=home
    )
    assert request["config"]["approval"] == "auto"  # the forked task's own setting
    provider = ScriptedProvider([])
    served = await open_runtime(
        **request, factories=RuntimeFactories(provider=lambda *_args, **_kwargs: provider)
    )
    try:
        assert served.status()["approval"] == "remember"
        assert served.status()["enforcement"] == HOST
    finally:
        await served.close()


async def test_a_fork_of_a_session_switched_to_sandbox_mode_later_keeps_the_sandbox(isolated):
    """Ask for task one, Sandbox after it: the fork stays inside the session's sandbox."""
    sandbox = sandbox_isolation(HOST)
    runtime = await open_session(isolated, [text_reply("Done on Ask")])
    try:
        await runtime.send("Task one")
        await runtime.agent.set_approval("sandbox")
        session = runtime.session.id
    finally:
        await runtime.close()
    forked = await reopen(isolated, session, [], action="fork")
    try:
        assert forked.agent.policy.approval == "remember"
        assert forked.tools.executor.enforcement == sandbox
        assert forked.warnings == [
            "The session used commands on this machine (no sandbox) after this task and uses "
            "the workspace writes sandbox with network on now; using the workspace writes "
            "sandbox with network on"
        ]
    finally:
        await forked.close()


async def test_ask_after_resuming_on_auto_asks_as_before(isolated):
    home, workspace, _ = isolated
    config = default_config()
    config.update(mode="build", approval="always")
    provider = ScriptedProvider([])
    factories = RuntimeFactories(provider=lambda *_args, **_kwargs: provider)
    runtime = await open_runtime(config, workspace, home=home, factories=factories)
    try:
        await runtime.agent.set_approval("auto")
        session = runtime.session.id
    finally:
        await runtime.close()
    resumed = await reopen(isolated, session, [])
    try:
        assert resumed.agent.policy.approval == "auto"
        back = await resumed.agent.set_approval("ask")
        # Every time, as before Auto.
        assert back["approval"] == "always" and back["enforcement"] == HOST
        assert resumed.tools.policy.approval == "always"
    finally:
        await resumed.close()


async def test_a_resumed_sandbox_session_whose_sandbox_fails_continues_on_ask_and_says_why(
    folders, monkeypatch
):
    if default_backend() is None:
        pytest.skip("this platform has no OS isolation backend")
    runtime = await open_session(folders, [])
    try:
        # The journal of a session switched to Auto on a computer where its sandbox worked.
        runtime.session.append(
            {
                "type": "policy_changed",
                "revision": 1,
                "by": "user",
                "summary": "Switched to Auto",
                "approval": "auto",
                "enforcement": sandbox_isolation(HOST),
                "previous": {"approval": "remember", "enforcement": HOST},
            }
        )
        session = runtime.session.id
    finally:
        await runtime.close()

    async def refuse(self):
        if self.sandbox is not None:
            raise GearFifthError("isolation_unavailable", "seatbelt self-check failed: denied")

    monkeypatch.setattr(Executor, "probe", refuse)
    # A JSON run cannot answer questions, so a failed self-check stops it before any task.
    with pytest.raises(GearFifthError) as raised:
        await reopen(folders, session, [], json=True)
    assert raised.value.code == "isolation_unavailable"
    resumed = await reopen(folders, session, [])
    try:
        assert (resumed.config["approval"], resumed.config["enforcement"]) == ("remember", HOST)
        assert resumed.agent.policy.approval == "remember"
        assert resumed.tools.executor.enforcement == HOST
        (line,) = [line for line in resumed.warnings if "Sandbox is not" in line]
        assert line.startswith("Sandbox is not available: ")
        assert line.endswith(
            ". This session continues on Ask, with commands on this machine (no sandbox)."
        )
        if sys.platform == "darwin":
            assert line == (
                "Sandbox is not available: the sandbox failed its self-check (denied). "
                "This session continues on Ask, with commands on this machine (no sandbox)."
            )
        # The journal says what the session runs now, so the next resume is on Ask too.
        recorded = changes(resumed)[-1]
        assert {key: recorded[key] for key in ("by", "approval", "enforcement")} == {
            "by": "system",
            "approval": "remember",
            "enforcement": HOST,
        }
        assert recorded["previous"] == {"approval": "auto", "enforcement": sandbox_isolation(HOST)}
    finally:
        await resumed.close()
    monkeypatch.undo()
    again = await reopen(folders, session, [])
    try:
        assert (again.config["approval"], again.config["enforcement"]) == ("remember", HOST)
        assert not [line for line in again.warnings if "Sandbox mode" in line]
        # /sandbox turns it on again.
        if await isolation_problem(again.workspace) is None:
            switched = await again.agent.set_approval("sandbox")
            assert switched["enforcement"] == sandbox_isolation(HOST)
    finally:
        await again.close()


@pytest.mark.parametrize(("written", "asks"), [("always", "always"), ("remember", "remember")])
async def test_ask_in_a_session_opened_in_the_sandbox_asks_as_the_configuration_says(
    isolated, written, asks
):
    from gearfifth.config import load_config

    home, workspace, _ = isolated
    (home / ".gearfifth").mkdir(exist_ok=True)
    (home / ".gearfifth/config.toml").write_text(f'approval = "{written}"\nmode = "build"\n')
    # As --approval auto --sandbox workspace does over the user's configuration.
    overrides = {"approval": "auto", "isolation": sandbox_isolation(HOST)}
    config = load_config(workspace, overrides, False, home=home)
    assert config["approval"] == "auto"
    provider = ScriptedProvider([])
    factories = RuntimeFactories(provider=lambda *_args, **_kwargs: provider)
    runtime = await open_runtime(config, workspace, home=home, factories=factories)
    try:
        back = await runtime.agent.set_approval("ask")
        assert back["approval"] == asks and back["enforcement"] == HOST
        assert runtime.tools.policy.approval == asks
    finally:
        await runtime.close()
