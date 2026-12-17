"""A background job's supervisor: what it starts with, and that it stays with its job.

Jobs run inside the test's temporary workspace with a temporary HOME; ``lab``
checks both before anything runs. Each job a test starts is stopped through its
job ID, and the processes it ran are checked, and stopped if need be, by the PIDs
they recorded or by the supervisor's own job folder.
"""

import asyncio
import contextlib
import errno
import fcntl
import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from test_risk_agent import DAEMON, alive, make_lab, stop_recorded

from gearfifth.execution import jobs, leftovers
from gearfifth.execution.storage import lock_file
from gearfifth.protocol import GearFifthError
from gearfifth.tools import ToolRegistry

SECRET = "sk-fixture-supervisor-secret"


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.delenv("GEARFIFTH_RESUME_PREFIX", raising=False)
    value = make_lab(tmp_path, monkeypatch)
    monkeypatch.chdir(value.workspace)
    return value


def eventually(check, timeout=10):
    deadline = time.monotonic() + timeout
    while not check():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.05)


def start_job(lab, registry, command, timeout_ms=30000):
    lab.guard()

    async def start():
        return await registry.execute(
            {
                "id": "b",
                "name": "background",
                "arguments": {"command": command, "timeout_ms": timeout_ms},
            },
            {"mode": "build", "approved": True},
        )

    result = asyncio.run(start())
    assert result["status"] == "success", result
    return json.loads(result["output"])["id"]


def supervisor_of(registry, identifier):
    """The PID of the supervisor of this job, named by its job folder.

    pgrep matches the whole command line, whatever columns ps would print. The
    supervisor has reported the job running before start_job returns, so a job
    that is no longer active has no supervisor to find: its record says why.
    """
    pattern = rf"gearfifth\.execution\.supervisor [^ ]*/{identifier} "
    found = []

    def listed():
        matched = subprocess.run(["pgrep", "-f", pattern], capture_output=True, text=True)
        assert matched.returncode in (0, 1), matched.stderr
        found[:] = [int(pid) for pid in matched.stdout.split()]
        if not found:
            info = registry.jobs.get(identifier)
            assert info["active"], f"the job ended before its supervisor was found: {info}"
        return found

    eventually(listed)
    (pid,) = found
    return pid


def environment_of(pid):
    """The environment a process started with, where this system shows it."""
    if sys.platform.startswith("linux"):
        try:
            return open(f"/proc/{pid}/environ", "rb").read()
        except OSError:
            return None
    shown = subprocess.run(["ps", "eww", "-o", "command=", "-p", str(pid)], capture_output=True)
    return shown.stdout or None


def recorded(path):
    eventually(lambda: path.exists() and path.read_text().strip())
    return int(path.read_text())


def stop_from_the_command_line(lab, identifier):
    result = subprocess.run(
        [sys.executable, "-m", "gearfifth", "jobs", identifier, "--stop"],
        cwd=lab.workspace,
        env={"HOME": str(lab.home), "PATH": os.environ["PATH"], "TERM": "dumb"},
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["job"]["stop_requested"] is True


def clean_up(registry, identifier, *pid_files):
    with contextlib.suppress(GearFifthError):
        if registry.jobs.get(identifier)["active"]:
            registry.jobs.stop(identifier)
            eventually(lambda: not registry.jobs.get(identifier)["active"])
    for path in pid_files:
        stop_recorded(path)
    asyncio.run(registry.close())


def test_the_supervisor_holds_no_model_key_and_its_job_stops_from_the_command_line(
    lab, monkeypatch
):
    monkeypatch.setenv("FIXTURE_KEY", SECRET)
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "job.pid"
    identifier = start_job(lab, registry, "echo $$ > job.pid; exec sleep 30")
    try:
        supervisor = supervisor_of(registry, identifier)
        pid = recorded(pid_file)
        shown = environment_of(supervisor)
        if shown is None or f"HOME={lab.home}".encode() not in shown:
            pytest.skip("this system does not show the environment of another process")
        assert SECRET.encode() not in shown and b"FIXTURE_KEY" not in shown
        stop_from_the_command_line(lab, identifier)
        eventually(lambda: not registry.jobs.get(identifier)["active"])
        assert registry.jobs.get(identifier)["state"] == "cancelled"
        eventually(lambda: not alive(pid) and not alive(supervisor))
    finally:
        clean_up(registry, identifier, pid_file)


def test_a_job_started_inside_another_command_outlives_that_commands_clean_up(lab, monkeypatch):
    # This Gear Fifth runs inside an outer command: it carries that command's marker,
    # the variable and the descriptor, as a nested Gear Fifth does.
    outer = leftovers.Marker()
    monkeypatch.setenv(leftovers.VARIABLE, outer.token)
    assert outer.descriptor >= 0
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "job.pid"
    try:
        identifier = start_job(lab, registry, "echo $$ > job.pid; exec sleep 30")
        try:
            supervisor = supervisor_of(registry, identifier)
            pid = recorded(pid_file)
            # The outer command ends, and its clean-up stops what carries its marker.
            left = leftovers.stop(outer)
            assert supervisor not in left.stopped + left.running and pid not in left.stopped
            assert alive(supervisor) and alive(pid)
            assert registry.jobs.get(identifier)["active"]
            # The job and its supervisor stay together, so the printed command stops both.
            stop_from_the_command_line(lab, identifier)
            eventually(lambda: not registry.jobs.get(identifier)["active"])
            assert registry.jobs.get(identifier)["state"] == "cancelled"
            eventually(lambda: not alive(pid) and not alive(supervisor))
        finally:
            clean_up(registry, identifier, pid_file)
    finally:
        outer.close()


def test_a_job_that_ends_while_another_command_closes_its_log_keeps_its_outcome(lab):
    # Every command of this workspace, in the foreground or in the background, takes
    # the output logs' shared lock as it closes its log. A job that ends while another
    # command holds it must still record how it ended, not be reported unknown.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "job.pid"
    identifier = start_job(
        lab, registry, "echo $$ > job.pid; while [ ! -e go ]; do sleep 0.05; done; echo ran; exit 3"
    )
    try:
        assert registry.jobs.get(identifier)["state"] == "running"
        with lock_file(registry.jobs.logs.root / "lock"):
            (lab.workspace / "go").touch()
            eventually(lambda: not registry.jobs.get(identifier)["active"])
        info = registry.jobs.get(identifier)
        assert info["state"] == "exited" and info["exit_code"] == 3, info
        assert info["created_ms"] <= info["started_ms"] <= info["ended_ms"]
        assert registry.jobs.get(identifier)["ended_ms"] == info["ended_ms"]
        assert registry.jobs.read_output(identifier)["text"].strip() == "ran"
    finally:
        clean_up(registry, identifier, pid_file)


def test_a_job_that_ends_while_it_is_looked_at_is_reported_as_it_ended(lab, monkeypatch):
    # A look at a job reads its record, then whether its supervisor still runs. A job
    # that ends between the two must be reported as it ended, not as unknown.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file, go = lab.workspace / "job.pid", lab.workspace / "go"
    identifier = start_job(
        lab, registry, "echo $$ > job.pid; while [ ! -e go ]; do sleep 0.05; done; exit 3"
    )
    worker = registry.jobs.path(identifier) / "worker"
    read = jobs.load_json

    def supervisor_gone():
        try:
            with lock_file(worker):
                return True
        except GearFifthError:
            return False

    def read_then_let_the_job_end(path, *limit):
        value = read(path, *limit)
        if value.get("state") == "running" and not go.exists():
            go.touch()
            eventually(lambda: read(path, *limit)["state"] != "running")
            eventually(supervisor_gone)
        return value

    try:
        with monkeypatch.context() as patch:
            patch.setattr(jobs, "load_json", read_then_let_the_job_end)
            info = registry.jobs.get(identifier)
        assert go.exists(), "the job was not running when it was looked at"
        assert info["state"] == "exited" and info["exit_code"] == 3, info
        assert not info["active"] and info["error"] is None
    finally:
        clean_up(registry, identifier, pid_file)


def prepared(meta):
    """Whether a job's record says its supervisor is ready for the start's confirmation."""
    try:
        return json.loads(meta.read_text()).get("prepared", False)
    except (OSError, ValueError):
        return False


def test_a_job_starts_while_another_command_holds_the_log_lock(lab):
    # The supervisor opens the job's log under the lock that every command's log in
    # this workspace shares; another command that holds it for a moment must not make
    # the job fail to start.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file, taken = lab.workspace / "job.pid", threading.Event()

    def hold_until_the_supervisor_has_begun():
        with lock_file(registry.jobs.logs.root / "lock"):
            taken.set()
            # The supervisor opens the log as soon as the start confirms the job,
            # just after it recorded that it is ready; the lock stays held well past
            # that moment, though less than the wait.
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and not any(
                prepared(path) for path in registry.jobs.root.glob("job-*/meta.json")
            ):
                time.sleep(0.001)
            time.sleep(0.3)

    holder = threading.Thread(target=hold_until_the_supervisor_has_begun)
    holder.start()
    try:
        assert taken.wait(10)
        identifier = start_job(lab, registry, "echo $$ > job.pid; echo ran")
    finally:
        holder.join()
    try:
        eventually(lambda: not registry.jobs.get(identifier)["active"])
        assert registry.jobs.get(identifier)["state"] == "exited"
        assert registry.jobs.read_output(identifier)["text"].strip() == "ran"
    finally:
        clean_up(registry, identifier, pid_file)


@contextlib.contextmanager
def held_for(path, seconds=None):
    """Hold the lock at path from another thread, as another Gear Fifth does, for
    ``seconds`` or until the block ends."""
    taken, release = threading.Event(), threading.Event()

    def hold():
        with lock_file(path):
            taken.set()
            release.wait(seconds)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert taken.wait(10)
        yield
    finally:
        release.set()
        holder.join()


def test_a_job_starts_while_another_gear_fifth_starts_one(lab):
    # Each start takes this folder's job lock for a moment, in every Gear Fifth that
    # works here; one that holds it must delay this start, not refuse it.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "job.pid"
    with held_for(registry.jobs.root / "lock", seconds=0.3):
        identifier = start_job(lab, registry, "echo $$ > job.pid; echo ran")
    try:
        eventually(lambda: not registry.jobs.get(identifier)["active"])
        assert registry.jobs.get(identifier)["state"] == "exited"
        # A holder that keeps the lock delays a start by the bounded wait only.
        with held_for(registry.jobs.root / "lock"):
            began = time.monotonic()
            with pytest.raises(AssertionError, match="conflicting active operation"):
                start_job(lab, registry, "echo never > never.txt")
            waited = time.monotonic() - began
        assert jobs.LOCK_WAIT <= waited < jobs.LOCK_WAIT + 5
        assert not (lab.workspace / "never.txt").exists()
        assert len(registry.jobs.list()) == 1
    finally:
        clean_up(registry, identifier, pid_file)


def test_jobs_that_ended_leave_room_while_their_supervisors_exit(lab):
    # Four quick jobs ended; their supervisors still hold their leases for a moment
    # as they clean up and exit. A fifth start must not be refused as if four ran.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "job.pid"
    ended = [start_job(lab, registry, "true") for _ in range(4)]
    for identifier in ended:
        eventually(lambda: not registry.jobs.get(identifier)["active"])
    with contextlib.ExitStack() as exiting:
        for identifier in ended:
            exiting.enter_context(held_for(registry.jobs.path(identifier) / "worker"))
        assert all(registry.jobs.get(i)["state"] == "exited" for i in ended)
        identifier = start_job(lab, registry, "echo $$ > job.pid; echo ran")
    try:
        eventually(lambda: not registry.jobs.get(identifier)["active"])
        assert registry.jobs.get(identifier)["state"] == "exited"
    finally:
        clean_up(registry, identifier, pid_file)


def test_a_finished_job_is_forgotten_while_another_gear_fifth_looks_at_it(lab):
    # A look at a job holds each of its leases for a moment; forgetting a finished
    # job at that moment, as a start does to keep the number of records bounded,
    # must wait for the look instead of failing.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "job.pid"
    identifier = start_job(lab, registry, "echo $$ > job.pid; echo ran")
    try:
        eventually(lambda: not registry.jobs.get(identifier)["active"])
        with held_for(registry.jobs.path(identifier) / "worker", seconds=0.1):
            registry.jobs.forget(identifier)
        assert registry.jobs.list() == []
    finally:
        stop_recorded(pid_file)
        asyncio.run(registry.close())


def test_a_look_at_a_starting_job_leaves_its_supervisor_free_to_start(lab, monkeypatch):
    # A listing, here or in another Gear Fifth, can look at a job while it starts. Its
    # look must not hold the lease that the supervisor is about to take, even briefly.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file, looked, started = lab.workspace / "job.pid", threading.Event(), threading.Event()
    spawn, lock = jobs.subprocess.Popen, jobs.lock_file
    seen = []

    def spawn_after_the_look(*args, **options):
        assert looked.wait(10), "the job was not looked at while it started"
        return spawn(*args, **options)

    @contextlib.contextmanager
    def slow_look(path, **options):
        # A look that is slow at the worst moment: it holds the lease it probes
        # until the start has ended.
        with lock(path, **options) as fd:
            if path.name == "worker" and not started.is_set():
                looked.set()
                started.wait(10)
            yield fd

    def look():
        folders = []
        deadline = time.monotonic() + 10
        while not folders and time.monotonic() < deadline:
            folders = [path.parent for path in registry.jobs.root.glob("job-*/meta.json")]
            time.sleep(0.001)
        seen.append(registry.jobs.get(folders[0].name))
        looked.set()

    looker = threading.Thread(target=look)
    with monkeypatch.context() as patch:
        patch.setattr(jobs.subprocess, "Popen", spawn_after_the_look)
        patch.setattr(jobs, "lock_file", slow_look)
        looker.start()
        try:
            identifier = start_job(lab, registry, "echo $$ > job.pid; echo ran")
        finally:
            started.set()
            looker.join()
    try:
        assert seen[0]["state"] == "starting" and seen[0]["active"]
        eventually(lambda: not registry.jobs.get(identifier)["active"])
        assert registry.jobs.get(identifier)["state"] == "exited"
    finally:
        clean_up(registry, identifier, pid_file)


def test_the_supervisor_imports_nothing_from_the_folder_it_starts_in(lab):
    # The supervisor starts in Gear Fifth's own folder, here the workspace, and runs
    # outside any sandbox; a module file there must not be imported in its place.
    planted = lab.root / "imported.txt"
    (lab.workspace / "signal.py").write_text(
        f"import pathlib\npathlib.Path({str(planted)!r}).write_text('imported')\n"
    )
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "job.pid"
    identifier = start_job(lab, registry, "echo $$ > job.pid; echo ran")
    try:
        eventually(lambda: not registry.jobs.get(identifier)["active"])
        assert registry.jobs.get(identifier)["state"] == "exited"
        assert registry.jobs.read_output(identifier)["text"].strip() == "ran"
        assert not planted.exists()
    finally:
        clean_up(registry, identifier, pid_file)


# A job whose supervisor is gone


def kill_supervisor(registry, identifier):
    """Kill the job's supervisor, found by its own job folder, as a crash would."""
    pid = supervisor_of(registry, identifier)
    os.kill(pid, signal.SIGKILL)
    eventually(lambda: not alive(pid))


def test_a_job_whose_supervisor_was_killed_is_found_and_stopped(lab):
    # The job's command, a child in its group, and a program that it started in a new
    # session, which only the job's anchor descriptor tells apart. Nothing writes to
    # the job's output after that: without its supervisor, a write would end the
    # writer (SIGPIPE).
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    files = [lab.workspace / name for name in ("job.pid", "child.pid", "daemon.pid")]
    text = f"echo $$ > job.pid; sleep 31 & echo $! > child.pid; {{ {DAEMON}; }} > /dev/null; wait"
    identifier = start_job(lab, registry, text)
    try:
        pids = [recorded(path) for path in files]
        kill_supervisor(registry, identifier)
        info = registry.jobs.get(identifier)
        assert info["state"] == "running" and info["active"] and not info["supervisor"], info
        assert set(pids) <= set(info["processes"]), info
        assert "supervisor is gone" in info["error"] and "still running" in info["error"]
        assert all(alive(pid) for pid in pids)
        # Its command still runs, so TDD cannot start, and the record stays.
        with pytest.raises(GearFifthError, match="background jobs"):
            with registry.tdd_lease():
                pass
        with pytest.raises(GearFifthError, match="still running"):
            registry.jobs.forget(identifier)
        stop_from_the_command_line(lab, identifier)
        assert not any(alive(pid) for pid in pids)
        info = registry.jobs.get(identifier)
        assert info["state"] == "cancelled" and not info["active"] and info["stop_requested"]
        assert "Gear Fifth stopped the command" in info["error"]
        assert info["exit_code"] is None
    finally:
        clean_up(registry, identifier, *files)


def test_a_jobs_time_limit_applies_at_the_next_look_after_its_supervisor_is_gone(lab):
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "job.pid"
    identifier = start_job(lab, registry, "echo $$ > job.pid; exec sleep 30", timeout_ms=1500)
    try:
        pid = recorded(pid_file)
        kill_supervisor(registry, identifier)
        assert registry.jobs.get(identifier)["state"] == "running"
        record = json.loads((registry.jobs.path(identifier) / "meta.json").read_text())
        while time.time() * 1000 < record["started_ms"] + 1500:
            time.sleep(0.05)
        assert alive(pid), "nothing applies the limit until the job is looked at"
        info = registry.jobs.get(identifier)
        assert info["state"] == "timed_out" and not info["active"], info
        assert "s after its time limit" in info["error"] and not alive(pid)
        # When it was stopped, and how long after its limit, is in the record.
        assert info["ended_ms"] >= record["started_ms"] + 1500
        late = (info["ended_ms"] - record["started_ms"] - 1500) / 1000
        assert f"{late:.1f} s after its time limit" in info["error"]
    finally:
        clean_up(registry, identifier, pid_file)


def orphan(lab, registry, timeout_ms=30000):
    """A job whose supervisor was killed while its command runs: its ID, the
    command's PID, and the file that holds it."""
    pid_file = lab.workspace / "job.pid"
    identifier = start_job(lab, registry, "echo $$ > job.pid; exec sleep 30", timeout_ms)
    pid = recorded(pid_file)
    kill_supervisor(registry, identifier)
    return identifier, pid, pid_file


def test_a_look_in_another_gear_fifth_is_never_taken_for_a_supervisor(lab):
    # Another Gear Fifth looks at the job at the moment it is stopped: a look holds
    # the supervisor's leases for that moment, shared. The stop still finds the
    # supervisor gone, and stops the command itself.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    identifier, pid, pid_file = orphan(lab, registry)
    try:
        path = registry.jobs.path(identifier)
        looks = [os.open(path / name, os.O_RDWR) for name in ("launch", "worker")]
        try:
            for fd in looks:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            assert not registry.jobs.get(identifier)["supervisor"]
            stopped = registry.jobs.stop(identifier)
        finally:
            for fd in looks:
                os.close(fd)
        assert stopped["state"] == "cancelled" and not stopped["active"], stopped
        assert not alive(pid)
    finally:
        clean_up(registry, identifier, pid_file)


def test_a_stop_whose_supervisor_goes_meanwhile_still_stops_the_command(lab, monkeypatch):
    # The stop's look still saw the supervisor, which was gone before it saw the
    # request: the stop says what happened, not that a request waits.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    identifier, pid, pid_file = orphan(lab, registry)
    real, probes = jobs.held, []

    def held(path):
        probes.append(path)
        return len(probes) == 1 or real(path)  # Its first probe still found it.

    monkeypatch.setattr(jobs, "held", held)
    try:
        stopped = registry.jobs.stop(identifier)
        assert stopped["state"] == "cancelled" and not stopped["active"], stopped
        assert stopped["stop_requested"] and not alive(pid)
    finally:
        monkeypatch.setattr(jobs, "held", real)
        clean_up(registry, identifier, pid_file)


def test_a_stop_answers_how_the_job_ended(lab):
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "job.pid"
    identifier = start_job(lab, registry, "echo $$ > job.pid; exec sleep 30")
    try:
        pid = recorded(pid_file)
        stopped = registry.jobs.stop(identifier)
        assert stopped["state"] == "cancelled" and not stopped["active"], stopped
        assert stopped["stop_requested"] and not alive(pid)
    finally:
        clean_up(registry, identifier, pid_file)


def test_a_stop_while_a_lease_is_held_for_a_moment_still_ends_with_the_truth(lab):
    # The supervisor is gone, and something holds its launch lease for a moment, as
    # a start or a removal does: the stop waits that moment out and stops the job.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    identifier, pid, pid_file = orphan(lab, registry)
    try:
        with held_for(registry.jobs.path(identifier) / "launch", 0.3):
            stopped = registry.jobs.stop(identifier)
        assert stopped["state"] == "cancelled" and not stopped["active"], stopped
        assert not alive(pid)
    finally:
        clean_up(registry, identifier, pid_file)


def test_a_stop_request_that_its_supervisor_never_saw_is_carried_out_at_the_next_look(lab):
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    identifier, pid, pid_file = orphan(lab, registry)
    try:
        fd = os.open(registry.jobs.path(identifier) / "stop", os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)  # Written as the supervisor went.
        info = registry.jobs.get(identifier)
        assert info["state"] == "cancelled" and info["stop_requested"], info
        assert not info["active"] and not alive(pid)
    finally:
        clean_up(registry, identifier, pid_file)


def test_a_stop_while_another_gear_fifth_handles_the_job_says_so(lab):
    # Another Gear Fifth holds the job's recovery for longer than a moment: the stop
    # leaves its request and says why the job still runs; the next look stops it.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    identifier, pid, pid_file = orphan(lab, registry)
    try:
        with held_for(registry.jobs.path(identifier) / "recover"):
            stopped = registry.jobs.stop(identifier)
            assert stopped["active"] and stopped["stop_requested"], stopped
            assert "Another Gear Fifth" in stopped["error"] and alive(pid)
        info = registry.jobs.get(identifier)
        assert info["state"] == "cancelled" and not alive(pid), info
    finally:
        clean_up(registry, identifier, pid_file)


def test_a_job_is_not_recorded_ended_while_something_still_holds_its_anchor(lab):
    # A process of the job that no rule tells apart, here a stand-in that holds the
    # anchor's lock as the job's processes do: the job is not recorded as ended,
    # and nothing of it is removed, until that process is gone.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    identifier, pid, pid_file = orphan(lab, registry)
    path, holder = registry.jobs.path(identifier), None
    code = (
        "import fcntl, os, sys, time\n"
        f"fd = os.open({str(path / 'anchor')!r}, os.O_RDONLY)\n"
        "fcntl.flock(fd, fcntl.LOCK_SH)\n"
        "print('held', flush=True)\n"
        "time.sleep(60)\n"
    )
    try:
        lab.guard()
        holder = subprocess.Popen(
            [sys.executable, "-c", code], stdout=subprocess.PIPE, start_new_session=True
        )
        assert holder.stdout.readline().strip() == b"held"
        os.killpg(pid, signal.SIGKILL)
        eventually(lambda: not alive(pid))
        info = registry.jobs.get(identifier)
        assert info["state"] == "running" and info["active"], info
        assert "cannot stop it" in info["error"]
        assert recorded_state(path) == "running"
        assert registry.jobs.stop(identifier)["active"]
        holder.kill()
        holder.wait()
        info = registry.jobs.get(identifier)
        assert info["state"] == "unknown" and not info["active"], info
        assert "no longer running" in info["error"] and info["ended_ms"]
    finally:
        if holder is not None and holder.poll() is None:
            holder.kill()
            holder.wait()
        clean_up(registry, identifier, pid_file)


def recorded_state(path):
    return json.loads((path / "meta.json").read_text())["state"]


def test_a_job_ended_with_its_supervisor_by_the_sandbox_says_so(lab):
    # In the Linux sandbox a job's processes end with its supervisor, which records
    # so before the command runs; a look then says what is known.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    identifier, pid, pid_file = orphan(lab, registry)
    try:
        meta = registry.jobs.path(identifier) / "meta.json"
        record = json.loads(meta.read_text())
        assert record["ends_with_supervisor"] is False
        os.killpg(pid, signal.SIGKILL)
        eventually(lambda: not alive(pid))
        meta.write_text(json.dumps({**record, "ends_with_supervisor": True}))
        info = registry.jobs.get(identifier)
        assert info["state"] == "unknown" and not info["active"], info
        assert "the Linux sandbox ended its command with it" in info["error"]
        assert "no longer running" in info["error"]
    finally:
        clean_up(registry, identifier, pid_file)


def test_one_look_waits_once_for_a_process_it_cannot_read(lab, monkeypatch):
    # A process that cannot be read is read again for a moment (leftovers.EXEC_WAIT),
    # once per look, however many jobs without supervisor the look finds.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    identifier, pid, pid_file = orphan(lab, registry)
    os.killpg(pid, signal.SIGKILL)
    eventually(lambda: not alive(pid))
    source = registry.jobs.path(identifier)
    copies = []
    for number in range(12):
        copy = source.with_name(f"job-copy{number:08d}")
        shutil.copytree(source, copy)
        record = json.loads((copy / "meta.json").read_text())
        (copy / "meta.json").write_text(json.dumps({**record, "id": copy.name}))
        copies.append(copy.name)
    real = leftovers.default_scanner()

    class Unreadable:
        def boot(self):
            return real.boot()

        def survey(self, entry, anchor, window=None):
            more = [] if window is None else [window]
            return leftovers._read([2**22 + 1], lambda pid: None, *more)

    monkeypatch.setattr(leftovers, "default_scanner", lambda: Unreadable())
    try:
        started = time.monotonic()
        listed = registry.jobs.list()
        took = time.monotonic() - started
        assert len(listed) == 13
        assert took < 4 * leftovers.EXEC_WAIT, f"one look waited {took:.2f} s"
    finally:
        monkeypatch.undo()
        for name in copies:
            with contextlib.suppress(GearFifthError):
                registry.jobs.forget(name)
        clean_up(registry, identifier, pid_file)


def test_a_process_that_only_reuses_a_jobs_process_id_is_left_alone(lab):
    # The job and its supervisor are gone. Another process now has the ID that its
    # record names, leads a group of its own and holds the job's anchor file, opened
    # by its name, at the anchor's number: nothing proves that it is the job's, so it
    # is not stopped.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "job.pid"
    identifier = start_job(lab, registry, "echo $$ > job.pid; exec sleep 30")
    stranger = None
    try:
        pid = recorded(pid_file)
        kill_supervisor(registry, identifier)
        os.kill(pid, signal.SIGKILL)
        eventually(lambda: not alive(pid))
        meta = registry.jobs.path(identifier) / "meta.json"
        record = json.loads(meta.read_text())
        number = record["owner"]["anchor"][0]
        anchor = str(registry.jobs.path(identifier) / "anchor")
        code = (
            f"import os; fd = os.open({anchor!r}, os.O_RDONLY);"
            f"os.dup2(fd, {number}, inheritable=True); os.execv('/bin/sleep', ['sleep', '30'])"
        )
        lab.guard()
        stranger = subprocess.Popen(
            [sys.executable, "-c", code], cwd=lab.workspace, start_new_session=True
        )
        time.sleep(0.3)
        record["owner"]["pid"] = stranger.pid
        meta.write_text(json.dumps(record))
        info = registry.jobs.get(identifier)
        assert info["state"] == "unknown" and not info["active"] and info["processes"] == []
        assert "no longer running" in info["error"]
        assert registry.jobs.stop(identifier)["state"] == "unknown"
        assert stranger.poll() is None, "a process not proven to be the job's was stopped"
    finally:
        if stranger is not None:
            stranger.kill()
            stranger.wait()
        clean_up(registry, identifier, pid_file)


# Starting, listing and forgetting jobs when something fails midway


def start_result(lab, registry, command, timeout_ms=30000):
    """The background tool's result for a start, whether or not it succeeded."""
    lab.guard()

    async def start():
        return await registry.execute(
            {
                "id": "b",
                "name": "background",
                "arguments": {"command": command, "timeout_ms": timeout_ms},
            },
            {"mode": "build", "approved": True},
        )

    return asyncio.run(start())


def job_folders(registry):
    return sorted(path.name for path in registry.jobs.root.iterdir() if path.is_dir())


def test_a_start_that_fails_before_its_record_exists_leaves_nothing_in_the_way(lab, monkeypatch):
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file, save, failed = lab.workspace / "job.pid", jobs.save_json, []

    def full_disk_once(path, data):
        if path.name == "meta.json" and "job-" in path.parent.name and not failed:
            failed.append(path.parent.name)
            raise OSError(errno.ENOSPC, "No space left on device")
        return save(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "save_json", full_disk_once)
        assert start_result(lab, registry, "echo never > never.txt")["status"] == "failed"
    assert failed and job_folders(registry) == []
    # What a Gear Fifth that stopped midway leaves: a folder still being made, and a
    # job folder without its record. Neither holds a lease any more.
    for name in (".new-job-aaaaaaaaaaaa", "job-bbbbbbbbbbbb"):
        (registry.jobs.root / name).mkdir(mode=0o700)
        for lease in ("launch", "worker"):
            (registry.jobs.root / name / lease).touch(mode=0o600)
    assert registry.jobs.list() == []
    identifier = start_job(lab, registry, "echo $$ > job.pid; echo ran")
    try:
        assert job_folders(registry) == [identifier]
        eventually(lambda: not registry.jobs.get(identifier)["active"])
        assert registry.jobs.get(identifier)["state"] == "exited"
        assert not (lab.workspace / "never.txt").exists()
    finally:
        clean_up(registry, identifier, pid_file)


def test_a_listing_never_sees_a_job_half_made_or_half_removed(lab, monkeypatch):
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file, save, rmtree, listed = lab.workspace / "job.pid", jobs.save_json, shutil.rmtree, []

    def save_while_listed(path, data):
        if path.name == "meta.json" and "job-" in path.parent.name and not listed:
            listed.append(registry.jobs.list())  # Another Gear Fifth lists the jobs.
        return save(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "save_json", save_while_listed)
        identifier = start_job(lab, registry, "echo $$ > job.pid; echo ran")
    try:
        assert listed == [[]]
        eventually(lambda: not registry.jobs.get(identifier)["active"])

        def remove_while_listed(path, *args, **options):
            (Path(path) / "meta.json").unlink()  # Its record goes first.
            listed.append(registry.jobs.list())
            return rmtree(path, *args, **options)

        with monkeypatch.context() as patch:
            patch.setattr(jobs.shutil, "rmtree", remove_while_listed)
            registry.jobs.forget(identifier)
        assert listed[1] == [] and job_folders(registry) == []
        with pytest.raises(GearFifthError, match="No background job with this ID"):
            registry.jobs.get(identifier)
    finally:
        stop_recorded(pid_file)
        asyncio.run(registry.close())


def test_a_look_at_a_job_creates_nothing(lab):
    # A look checks the job's leases. Were it to make a missing lease file, as in a
    # folder that a removal is emptying, the removal would fail ("Directory not
    # empty") and leave a job folder without a record.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "job.pid"
    identifier = start_job(lab, registry, "echo $$ > job.pid; echo ran")
    folder = registry.jobs.path(identifier)
    try:
        eventually(lambda: not registry.jobs.get(identifier)["active"])
        for lease in ("launch", "worker"):
            (folder / lease).unlink()
        assert registry.jobs.get(identifier)["state"] == "exited"
        assert [info["id"] for info in registry.jobs.list()] == [identifier]
        assert not (folder / "launch").exists() and not (folder / "worker").exists()
    finally:
        stop_recorded(pid_file)
        asyncio.run(registry.close())


def test_a_job_can_be_stopped_after_its_log_can_no_longer_be_written(lab):
    # The disk that holds the log fills up or refuses writes while the job runs.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "job.pid"
    identifier = start_job(lab, registry, "echo $$ > job.pid; exec sleep 30")
    folder = registry.jobs.logs.root / registry.jobs.get(identifier)["log_id"]
    try:
        pid = recorded(pid_file)
        folder.chmod(0o500)
        time.sleep(0.6)  # Past a few of the supervisor's publishes, which now fail.
        registry.jobs.stop(identifier)
        eventually(lambda: not registry.jobs.get(identifier)["active"], timeout=5)
        assert registry.jobs.get(identifier)["state"] == "cancelled"
        assert not alive(pid)
    finally:
        folder.chmod(0o700)
        clean_up(registry, identifier, pid_file)


def test_a_quick_job_that_ran_is_never_reported_as_not_started(lab, monkeypatch):
    # The starting Gear Fifth is held up between reading the record, which said
    # "starting", and its next step, long enough for the job to run and end.
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    marker, read = lab.workspace / "ran.txt", jobs.load_json

    def held_up(path, *args):
        value = read(path, *args)
        if path.name != "meta.json" or value.get("state") != "starting":
            return value
        deadline, fresh = time.monotonic() + 2, value
        while fresh == value and time.monotonic() < deadline:
            time.sleep(0.005)
            fresh = read(path, *args)
        if fresh["state"] == "starting":
            return fresh  # Only its supervisor's readiness changed.
        # The job left "starting": the stale read is kept until the job has ended
        # and its supervisor has exited.
        while read(path, *args)["state"] == "running" and time.monotonic() < deadline:
            time.sleep(0.005)
        time.sleep(0.3)
        return value

    with monkeypatch.context() as patch:
        patch.setattr(jobs, "load_json", held_up)
        result = start_result(lab, registry, "echo ran > ran.txt")
    assert result["status"] == "success", result
    (info,) = registry.jobs.list()
    assert marker.exists() and info["state"] == "exited" and info["exit_code"] == 0
    asyncio.run(registry.close())


def test_a_job_that_the_log_store_refuses_is_recorded_as_never_run(lab):
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    held = [registry.logs.begin(f"long-{n}") for n in range(32)]
    try:
        result = start_result(lab, registry, "echo ran > ran.txt")
    finally:
        for capture in held:
            capture.finish(None)
    assert result["status"] == "failed"
    assert "All command log slots are active" in result["output"]
    assert result["error"]["side_effect"] == "none"
    (info,) = registry.jobs.list()
    assert info["state"] == "failed" and "did not run" in info["error"], info
    assert info["ended_ms"] >= info["created_ms"] and "started_ms" not in info
    assert registry.jobs.stop(info["id"])["state"] == "failed"
    # A log store that cannot be written is refused the same way.
    registry.logs.root.chmod(0o500)
    try:
        result = start_result(lab, registry, "echo ran > ran.txt")
    finally:
        registry.logs.root.chmod(0o700)
    assert result["status"] == "failed" and result["error"]["side_effect"] == "none"
    assert all(info["state"] == "failed" for info in registry.jobs.list())
    assert not (lab.workspace / "ran.txt").exists()
    asyncio.run(registry.close())


def test_a_job_whose_start_is_not_confirmed_never_runs(lab, monkeypatch):
    # The starting Gear Fifth is killed right after it spawned the supervisor.
    lab.guard()
    starter = (
        "import asyncio, os, signal, subprocess, sys\n"
        "from gearfifth.execution import jobs\n"
        "from gearfifth.tools import ToolRegistry\n"
        "real = subprocess.Popen\n"
        "class KilledAfterSpawn(real):\n"
        "    def __init__(self, *a, **k):\n"
        "        super().__init__(*a, **k)\n"
        "        os.kill(os.getpid(), signal.SIGKILL)\n"
        "jobs.subprocess.Popen = KilledAfterSpawn\n"
        "registry = ToolRegistry(sys.argv[1], {'home': sys.argv[2], 'mode': 'build'})\n"
        "asyncio.run(registry.execute({'id': 'b', 'name': 'background', 'arguments':"
        " {'command': 'echo ran > ran.txt', 'timeout_ms': 10000}},"
        " {'mode': 'build', 'approved': True}))\n"
    )
    ended = subprocess.run(
        [sys.executable, "-c", starter, str(lab.workspace), str(lab.home)],
        cwd=lab.workspace,
        env={**os.environ, "HOME": str(lab.home)},
        timeout=30,
    )
    assert ended.returncode == -signal.SIGKILL
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    eventually(lambda: registry.jobs.list() and not registry.jobs.list()[0]["active"])
    time.sleep(0.5)
    (info,) = registry.jobs.list()
    assert info["state"] == "failed" and "did not run" in info["error"], info
    assert not (lab.workspace / "ran.txt").exists()
    # A start that gives up waiting does not confirm either.
    monkeypatch.setattr(jobs, "READY_WAIT", 0.0, raising=False)
    result = start_result(lab, registry, "echo late > late.txt")
    assert result["status"] == "failed" and result["error"]["side_effect"] == "none"
    time.sleep(1)
    assert not (lab.workspace / "late.txt").exists()
    asyncio.run(registry.close())


def test_a_jobs_request_never_rests_in_a_file(lab, monkeypatch):
    # A variable passed to commands with [shell] pass_env reaches the job's command
    # through the supervisor, and no file under HOME ever holds it.
    secret = "value-passed-with-pass-env"
    monkeypatch.setenv("FIXTURE_PASSED", secret)
    config = {"home": str(lab.home), "mode": "build", "shell": {"pass_env": ["FIXTURE_PASSED"]}}
    registry = ToolRegistry(lab.workspace, config)
    seen, stop = [], threading.Event()

    def watch():
        while not stop.is_set():
            for path in lab.home.rglob("*"):
                with contextlib.suppress(OSError):
                    if path.is_file() and secret.encode() in path.read_bytes():
                        seen.append(path)

    watcher = threading.Thread(target=watch)
    watcher.start()
    try:
        identifier = start_job(lab, registry, 'printf %s "$FIXTURE_PASSED" > passed.txt')
        eventually(lambda: not registry.jobs.get(identifier)["active"])
        with monkeypatch.context() as patch:

            def no_processes(*args, **options):
                raise BlockingIOError(errno.EAGAIN, "Resource temporarily unavailable")

            patch.setattr(jobs.subprocess, "Popen", no_processes)
            assert start_result(lab, registry, "echo never")["status"] == "failed"
    finally:
        stop.set()
        watcher.join()
    assert (lab.workspace / "passed.txt").read_text() == secret
    assert seen == [], seen
    assert sorted(info["state"] for info in registry.jobs.list()) == ["exited", "failed"]
    asyncio.run(registry.close())


def test_completed_job_carries_test_report(lab, monkeypatch):
    from test_core import project_python

    project_python(lab.root, monkeypatch)
    (lab.workspace / "test_ok.py").write_text("def test_one(): pass\n")
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    identifier = start_job(lab, registry, "python3 -m pytest -q")
    eventually(lambda: not registry.jobs.get(identifier)["active"])
    info = registry.jobs.get(identifier)
    assert info.get("test_counts") == {"passed": 1, "failed": 0, "skipped": 0}, info
