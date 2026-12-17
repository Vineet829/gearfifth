"""A task ends when the same call fails the same way three times in a row.

Commands run on this machine inside the test's temporary workspace, with a
temporary HOME; ``lab`` checks both before anything runs.
"""

import os
import shlex
import signal
import sys

import pytest
from test_core import answer, call
from test_risk_agent import Run, User, alive, make_lab, shell

from gearfifth.execution import leftovers

STOPPED = "Stopped the task: the same call failed the same way 3 times in a row (Run: {command})"


@pytest.fixture
def lab(tmp_path, monkeypatch):
    return make_lab(tmp_path, monkeypatch)


@pytest.fixture
async def agent_for(lab):
    made = []

    def make(replies, user, **options):
        made.append(Run(lab, replies, user, **options))
        return made[-1]

    yield make
    for value in made:
        await value.close()


def warnings(run):
    return [kind["message"] for kind in run.kinds("warning")]


async def test_the_third_identical_failure_ends_the_task_with_one_line(lab, agent_for):
    replies = [shell("false", f"c{n}") for n in range(6)]
    user = User("s")
    run = agent_for(replies, user, approval="remember", limits={"max_turns": 20})
    report = await run.run()
    assert report["stop"] == "repeated_failure"
    assert len(report["commands"]) == 3 and len(user.asked) == 1
    assert warnings(run) == [STOPPED.format(command="false")]
    assert report["unresolved"] == [STOPPED.format(command="false")]
    assert run.kinds("turn_ended")[-1]["stop"] == "repeated_failure"


async def test_calls_after_the_third_failure_in_the_same_reply_are_not_run(lab, agent_for):
    commands = ["false", "false", "false", "touch after.txt"]
    reply = [
        {
            "type": "tool_call",
            "call": {"id": f"c{n}", "name": "shell", "arguments": {"command": text}},
        }
        for n, text in enumerate(commands)
    ]
    reply += call("shell", {"command": "unused"}, "unused")[1:]
    user = User("s", "y")
    run = agent_for([reply], user, approval="remember")
    report = await run.run()
    assert report["stop"] == "repeated_failure" and len(report["commands"]) == 3
    assert not (lab.workspace / "after.txt").exists() and len(user.asked) == 1
    told = run.results()
    assert told[-1]["output"] == (
        "Not run: Task stopped: the same call failed the same way 3 times in a row"
    )


async def test_a_success_in_between_starts_the_count_again(lab, agent_for):
    commands = ["false", "false", "true", "false", "false"]
    replies = [shell(text, f"c{n}") for n, text in enumerate(commands)] + [answer("Done")]
    run = agent_for(replies, User("s", "s"), approval="remember")
    report = await run.run()
    assert report["stop"] == "completed" and len(report["commands"]) == 5
    assert warnings(run) == []


async def test_a_command_that_fails_differently_each_time_is_not_stopped(lab, agent_for):
    text = 'n=$(cat n 2>/dev/null || echo 0); echo $((n + 1)) > n; echo "try $n"; exit 1'
    replies = [shell(text, f"c{n}") for n in range(4)] + [answer("Done")]
    run = agent_for(replies, User("s"), approval="remember")
    report = await run.run()
    assert report["stop"] == "completed" and len(report["commands"]) == 4


async def test_a_new_saved_output_id_does_not_make_a_failure_differ(lab, agent_for):
    text = "yes | head -c 40000; exit 1"
    replies = [shell(text, f"c{n}") for n in range(5)]
    run = agent_for(replies, User("s"), approval="remember")
    report = await run.run()
    outputs = [kind["result"]["output"] for kind in run.kinds("tool_finished")]
    assert len({output for output in outputs}) == 3, "each run names its own saved output"
    assert report["stop"] == "repeated_failure" and len(report["commands"]) == 3


async def test_a_failure_that_leaves_a_process_is_the_same_failure_each_time(lab, agent_for):
    if leftovers.default_scanner() is None:
        pytest.skip("this platform gives no way to look at other processes")
    # Each run leaves a process in a new session; the note names a new ID each time.
    text = (
        f'{shlex.quote(sys.executable)} -c "import subprocess, sys; p = subprocess.Popen('
        "[sys.executable, '-c', 'import time; time.sleep(30)'], start_new_session=True); "
        "open('kids.txt', 'a').write(str(p.pid) + chr(10))\"; exit 3"
    )
    replies = [shell(text, f"c{n}") for n in range(5)]
    # The interpreter is an absolute path outside the workspace. Approve
    # each invocation so this exercises process cleanup and failure detection.
    run = agent_for(replies, User("y", "y", "y"))
    try:
        report = await run.run()
        outputs = [kind["result"]["output"] for kind in run.kinds("tool_finished")]
        assert all("left running was stopped (PID " in output for output in outputs), outputs
        assert len(set(outputs)) == 3, "each run names its own process"
        assert report["stop"] == "repeated_failure" and len(report["commands"]) == 3
    finally:
        kids = lab.workspace / "kids.txt"
        for line in kids.read_text().split() if kids.exists() else ():
            if alive(int(line)):
                os.kill(int(line), signal.SIGKILL)


async def test_the_same_refused_call_ends_the_task_too(lab, agent_for):
    (lab.workspace / ".git").mkdir()
    write = {"path": ".git/config", "content": "x"}
    replies = [call("write", write, f"w{n}") for n in range(5)]
    user = User()
    run = agent_for(replies, user)
    report = await run.run()
    assert report["stop"] == "repeated_failure" and not user.asked
    assert len(run.kinds("tool_call_rejected")) == 3
    assert warnings(run) == [
        "Stopped the task: the same call failed the same way 3 times in a row (Write .git/config)"
    ]


async def test_declined_questions_are_not_counted_as_repeated_failures(lab, agent_for):
    replies = [shell("touch made.txt", f"c{n}") for n in range(3)] + [answer("Done")]
    run = agent_for(replies, User("n", "n", "n"))
    report = await run.run()
    assert report["stop"] != "repeated_failure"
    assert warnings(run) == [] and not (lab.workspace / "made.txt").exists()
