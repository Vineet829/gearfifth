"""What leaving Gear Fifth says about background jobs that are still running.

Jobs run inside the test's temporary workspace with a temporary HOME; ``lab``
checks both before anything runs. Each job a test starts is stopped through its
job ID, and a process a job leaves is checked by the PID it recorded.
"""

import asyncio
import json
import shutil
import time

import pytest
from test_risk_agent import alive, make_lab, stop_recorded

from gearfifth import cli
from gearfifth.execution.jobs import JobStore
from gearfifth.tools import ToolRegistry


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.delenv("GEARFIFTH_RESUME_PREFIX", raising=False)
    return make_lab(tmp_path, monkeypatch)


def start_job(lab, registry, command):
    lab.guard()

    async def start():
        return await registry.execute(
            {
                "id": "b",
                "name": "background",
                "arguments": {"command": command, "timeout_ms": 30000},
            },
            {"mode": "build", "approved": True},
        )

    result = asyncio.run(start())
    assert result["status"] == "success", result
    return json.loads(result["output"])["id"]


def stop_job(registry, identifier):
    registry.jobs.stop(identifier)
    deadline = time.monotonic() + 10
    while registry.jobs.get(identifier)["active"] and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not registry.jobs.get(identifier)["active"]


def test_exit_lists_each_running_job_with_the_command_that_stops_it(lab, monkeypatch):
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    identifier = start_job(lab, registry, "sleep 20")
    try:
        monkeypatch.chdir(lab.workspace)
        assert cli.running_jobs(lab.home, lab.workspace) == [
            f"Background job {identifier} is still running: sleep 20 · stop it with: "
            f"gearfifth jobs {identifier} --stop"
        ]
        monkeypatch.chdir(lab.outside)
        (line,) = cli.running_jobs(lab.home, lab.workspace)
        assert line.endswith(f"gearfifth jobs {identifier} --stop --workspace {lab.workspace}")
    finally:
        stop_job(registry, identifier)
        asyncio.run(registry.close())
    assert cli.running_jobs(lab.home, lab.workspace) == []


def test_a_damaged_job_record_is_left_out_instead_of_failing(lab):
    store = JobStore(lab.home, lab.workspace)
    (store.root / "job-aaaaaaaaaaaa").mkdir(parents=True)
    (store.root / "job-aaaaaaaaaaaa" / "meta.json").write_text("{not json")
    assert store.active() == []
    assert cli.running_jobs(lab.home, lab.workspace) == []


def test_stopping_a_job_also_stops_what_its_command_left_running(lab):
    if shutil.which("perl") is None:
        pytest.skip("perl is needed to start a process in a new session")
    daemon = (
        "perl -MPOSIX -e 'exit 0 if fork; POSIX::setsid(); exit 0 if fork; "
        'open(F, ">", "daemon.pid"); print F $$; close F; sleep 40\'; sleep 20'
    )
    registry = ToolRegistry(lab.workspace, {"home": str(lab.home), "mode": "build"})
    pid_file = lab.workspace / "daemon.pid"
    identifier = start_job(lab, registry, daemon)
    try:
        deadline = time.monotonic() + 10
        while not (pid_file.exists() and pid_file.read_text().strip()):
            assert time.monotonic() < deadline, "the job did not start its process"
            time.sleep(0.05)
        pid = int(pid_file.read_text())
        # The job outlives the task that started it, and so does what it runs.
        assert alive(pid) and registry.jobs.get(identifier)["active"]
        stop_job(registry, identifier)
        deadline = time.monotonic() + 5
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert not alive(pid)
    finally:
        if registry.jobs.get(identifier)["active"]:
            stop_job(registry, identifier)
        stop_recorded(pid_file)
        asyncio.run(registry.close())
