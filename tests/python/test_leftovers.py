"""Processes a command leaves running: the run's marker, the search by it, and the stop.

Every command here runs inside the test's temporary folder with a temporary HOME;
``lab`` checks this before anything runs. Processes a test starts are stopped by
the PID it recorded, never by name.
"""

import asyncio
import errno
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest
from test_risk_agent import alive, make_lab, stop_recorded, wait_for, written

import gearfifth.execution as execution
from gearfifth.execution import environment, leftovers, run, stop_running_commands
from gearfifth.execution.leftovers import (
    VARIABLE,
    DarwinScanner,
    Leftovers,
    Marker,
    ProcScanner,
    procargs_environment,
)

LIMITS = {"timeout_ms": 10000, "max_output_bytes": 16 * 1024}
SCANNER = leftovers.default_scanner()
needs_scanner = pytest.mark.skipif(
    SCANNER is None, reason="this platform gives no way to look at other processes"
)
needs_proc = pytest.mark.skipif(
    not Path("/proc/self/fd").is_dir(), reason="Linux /proc is needed for this path"
)
# Starts a process in a new session that keeps the command's descriptors and would
# run for 40 seconds. The process between the two forks, the starter, exits at once;
# the daemon records its PID in daemon.pid only once the starter has exited (it then
# has a new parent; an exiting process lets go of its descriptors and memory before
# that), so when daemon.pid is written, the daemon is all the command left running.
DAEMON = (
    "perl -MPOSIX -e 'exit 0 if fork; POSIX::setsid(); my $starter = $$; exit 0 if fork; "
    "select(undef, undef, undef, 0.01) while getppid() == $starter; "
    'open(F, ">", "daemon.pid"); print F $$; close F; sleep 40\''
)


@pytest.fixture
def lab(tmp_path, monkeypatch):
    return make_lab(tmp_path, monkeypatch)


def shell(lab, text):
    lab.guard()
    return {
        "program": "/bin/sh",
        "args": ["-c", text],
        "cwd": str(lab.workspace),
        "env": environment(),
    }


def needs_perl():
    if shutil.which("perl") is None:
        pytest.skip("perl is needed to start a process in a new session")


def detached(lab, marker, *, keep_descriptor, program=None):
    """Start a process in a new session that carries the marker, as a command would."""
    lab.guard()
    process = subprocess.Popen(
        program or ["/bin/sleep", "30"],
        cwd=lab.workspace,
        env=marker.environment(environment()),
        pass_fds=(marker.descriptor,) if keep_descriptor else (),
        start_new_session=True,
    )
    marker.launched()
    return process


def end(process):
    if process.poll() is None:
        process.kill()
    process.wait()


# The marker


def test_the_marker_descriptor_tells_whether_a_process_still_holds_it(lab):
    marker = Marker()
    process = detached(lab, marker, keep_descriptor=True)
    try:
        assert marker.held()
        end(process)
        assert not marker.held()
    finally:
        end(process)
        marker.close()
    assert not marker.held()


def test_the_marker_descriptor_ignores_what_a_holder_writes_into_it(lab):
    # A few bytes, then a writer that never stops. Python writes, not the shell:
    # dash, Debian's /bin/sh, cannot redirect to a descriptor numbered 10 or more.
    for text in ("os.write(fd, b'data')", "while True: os.write(fd, b'y\\n' * 4096)"):
        marker = Marker()
        fd = marker.descriptor
        code = f"import os, time\nfd = {fd}\n{text}\ntime.sleep(30)"
        program = [sys.executable, "-c", code]
        process = detached(lab, marker, keep_descriptor=True, program=program)
        try:
            time.sleep(0.2)
            started = time.monotonic()
            assert marker.held() and time.monotonic() - started < 2
            # The writer, by the group the test started.
            os.killpg(process.pid, signal.SIGKILL)
            process.wait()
            time.sleep(0.2)
            assert not marker.held()
        finally:
            end(process)
            marker.close()


def test_procargs_environment_reads_only_the_environment():
    record = (
        (3).to_bytes(4, sys.byteorder)
        + b"/bin/tool\0\0\0\0"
        + b"tool\0\0"  # an empty argument
        + b"GEARFIFTH_RUN=argument-not-environment\0"
        + b"A=1\0GEARFIFTH_RUN=abc\0\0\0"
    )
    assert procargs_environment(record) == [b"A=1", b"GEARFIFTH_RUN=abc"]
    assert procargs_environment(b"") == []
    assert procargs_environment((5).to_bytes(4, sys.byteorder) + b"/bin/x\0a\0") == []


# Linux: /proc


def test_the_proc_scanner_reads_descriptors_and_environments(tmp_path):
    root = tmp_path / "proc"
    for pid, environ, links in (
        ("101", b"A=1\0GEARFIFTH_RUN=abc\0", []),
        ("102", b"A=1\0", ["pipe:[777]"]),
        ("103", b"A=1\0GEARFIFTH_RUN=abcd\0", ["pipe:[778]", "/dev/null"]),
    ):
        (root / pid / "fd").mkdir(parents=True)
        (root / pid / "environ").write_bytes(environ)
        for number, target in enumerate(links):
            os.symlink(target, root / pid / "fd" / str(number))
    (root / "self").mkdir()
    scanner = ProcScanner(root)
    assert scanner.marked(b"GEARFIFTH_RUN=abc", 777) == {101, 102}
    assert scanner.marked(b"GEARFIFTH_RUN=abc", None) == {101}
    assert ProcScanner(tmp_path / "missing").marked(b"GEARFIFTH_RUN=abc", 777) == set()


def test_the_proc_scanner_reads_again_a_process_in_the_middle_of_exec(tmp_path, monkeypatch):
    # During exec Linux shows the environment empty for a moment: the new program's
    # is not set up yet (its end is 0 in stat), or the read met the old one as it
    # went. Such a read is given here on purpose, once for each process.
    root = tmp_path / "proc"

    def process(pid, environ, state, start, end):
        (root / pid / "fd").mkdir(parents=True)
        (root / pid / "environ").write_bytes(environ)
        fields = [state, "1", *["0"] * 45, str(start), str(end), "0"]
        (root / pid / "stat").write_text(f"{pid} (a (b) c) {' '.join(fields)}\n")

    carried = b"A=1\0GEARFIFTH_RUN=abc\0"
    process("201", carried, "R", 0, 0)  # the new environment is not set up yet
    process("202", carried, "R", 4000, 4022)  # the read met the old one
    process("203", b"", "S", 4000, 4000)  # an empty environment
    process("204", b"", "Z", 0, 0)  # ended, not yet waited for
    in_exec = {root / "201" / "environ", root / "202" / "environ"}
    read_bytes = Path.read_bytes

    def during_exec(path):
        if path in in_exec:
            in_exec.discard(path)
            return b""
        return read_bytes(path)

    monkeypatch.setattr(Path, "read_bytes", during_exec)
    started = time.monotonic()
    assert ProcScanner(root).marked(b"GEARFIFTH_RUN=abc", None) == {201, 202}
    assert not in_exec
    # The process with no environment and the ended one are not read again.
    assert time.monotonic() - started < leftovers.EXEC_WAIT


@needs_proc
def test_linux_proc_finds_a_process_by_its_descriptor_or_its_environment(lab):
    for keep in (True, False):
        marker = Marker()
        process = detached(lab, marker, keep_descriptor=keep)
        try:
            pipe = marker.pipe if marker.held() else None
            assert process.pid in ProcScanner().marked(marker.entry, pipe)
        finally:
            end(process)
            marker.close()


# Finding and stopping


@needs_scanner
def test_a_process_that_keeps_the_descriptor_is_found_and_stopped(lab):
    marker = Marker()
    # An environment the system hides on macOS: the descriptor must find it.
    process = detached(lab, marker, keep_descriptor=True)
    try:
        assert leftovers.find(marker) == {process.pid}
        result = leftovers.stop(marker, group=os.getpgid(0))
        assert result.stopped == [process.pid] and result.running == []
        process.wait(timeout=5)
        assert leftovers.find(marker) == set()
    finally:
        end(process)
        marker.close()


@needs_scanner
def test_a_process_that_closes_the_descriptor_is_found_by_its_environment(lab):
    marker = Marker()
    program = [sys.executable, "-c", "import time; time.sleep(30)"]
    process = detached(lab, marker, keep_descriptor=False, program=program)
    try:
        time.sleep(0.5)  # until the program has started
        if isinstance(SCANNER, DarwinScanner):
            buffer = SCANNER.ctypes.create_string_buffer(SCANNER.argmax)
            if marker.entry not in (SCANNER._environment(process.pid, buffer) or []):
                pytest.skip("macOS hides the environment of this Python build")
        assert not marker.held()
        assert leftovers.find(marker) == {process.pid}
        result = leftovers.stop(marker)
        assert result.stopped == [process.pid] and result.running == []
        process.wait(timeout=5)
    finally:
        end(process)
        marker.close()


@pytest.mark.skipif(not isinstance(SCANNER, DarwinScanner), reason="macOS libproc and sysctl")
def test_a_process_in_the_middle_of_exec_is_read_again_and_stopped(lab):
    # During exec macOS answers EIO, and for a shorter moment EINVAL, for the
    # environment. python.org's Python execs a second time a few milliseconds in,
    # as the command that started it ends; the scan met those answers and let the
    # process run. Here the system's answers during exec are given on purpose.
    marker = Marker()
    program = [sys.executable, "-c", "import time; time.sleep(30)"]
    process = detached(lab, marker, keep_descriptor=False, program=program)
    scanner = DarwinScanner()
    sysctl, answers = scanner.sysctl, [errno.EIO, errno.EINVAL]

    def in_exec(mib, length, *rest):
        if length == 3 and mib[1] == scanner.KERN_PROCARGS2 and mib[2] == process.pid:
            if answers:
                scanner.ctypes.set_errno(answers.pop(0))
                return -1
        return sysctl(mib, length, *rest)

    lab.guard()
    ended = subprocess.Popen(["/usr/bin/true"], cwd=lab.workspace)
    try:
        time.sleep(0.5)  # until the program has started
        buffer = scanner.ctypes.create_string_buffer(scanner.argmax)
        if marker.entry not in (scanner._environment(process.pid, buffer) or []):
            pytest.skip("macOS hides the environment of this Python build")
        scanner.sysctl = in_exec
        result = leftovers.stop(marker, scanner=scanner)
        assert result.stopped == [process.pid] and result.running == []
        assert answers == []
        process.wait(timeout=5)
        # A process that ended, here one not yet waited for, is not read again.
        deadline = time.monotonic() + 5
        while scanner._running(ended.pid) and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not scanner._running(ended.pid)
        assert scanner._environment(ended.pid, buffer) == []
    finally:
        end(process)
        ended.wait()
        marker.close()


def test_members_of_the_commands_group_are_not_reported(lab):
    class Scanner:
        def marked(self, entry, pipe):
            return {process.pid} if process.poll() is None else set()

    marker = Marker()
    process = detached(lab, marker, keep_descriptor=True)
    try:
        result = leftovers.stop(marker, group=process.pid, scanner=Scanner())
        process.wait(timeout=5)
        assert not result and result.as_dict() == {"stopped": [], "running": []}
    finally:
        end(process)
        marker.close()


def test_a_process_gone_before_its_group_is_read_is_not_reported(lab):
    # As a member of the command's group that is still exiting: the scan sees it,
    # and it is gone before its group can be read. Nothing was left running.
    lab.guard()
    process = subprocess.Popen(["/bin/sh", "-c", "exit 0"], cwd=lab.workspace)
    process.wait()

    class Scanner:
        calls = 0

        def marked(self, entry, pipe):
            self.calls += 1
            return {process.pid} if self.calls == 1 else set()

    def gone(pid, number):
        raise ProcessLookupError(3, "No such process")

    marker = Marker()
    try:
        result = leftovers.stop(marker, group=os.getpgid(0), scanner=Scanner(), kill=gone)
        assert result.as_dict() == {"stopped": [], "running": []} and result.note() == ""
    finally:
        marker.close()


def test_a_process_that_cannot_be_stopped_is_reported_with_its_id(lab):
    class Scanner:
        def marked(self, entry, pipe):
            return {process.pid}

    def refuse(pid, number):
        raise PermissionError(1, "Operation not permitted")

    marker = Marker()
    process = detached(lab, marker, keep_descriptor=True)
    try:
        result = leftovers.stop(marker, scanner=Scanner(), kill=refuse, timeout=0.2)
        assert result.running == [process.pid] and result.stopped == []
        assert result.warning() == (
            "Gear Fifth could not stop 1 process this command started; it is still "
            f"running (PID {process.pid})"
        )
    finally:
        end(process)
        marker.close()


def test_the_note_names_each_process_in_plain_words():
    assert Leftovers(stopped=[7]).note() == (
        "[1 process this command left running was stopped (PID 7). Use the background tool "
        "for work that must keep running after a command.]"
    )
    two = Leftovers(stopped=[7, 8], running=[9, 10])
    assert two.note().splitlines() == [
        "[2 processes this command left running were stopped (PIDs 7, 8). Use the background "
        "tool for work that must keep running after a command.]",
        "[Gear Fifth could not stop 2 processes this command started; they are still running "
        "(PIDs 9, 10)]",
    ]
    assert Leftovers().note() == "" and not Leftovers()


# Commands


def test_ordinary_commands_get_the_marker_and_no_note(lab):
    outcome = asyncio.run(run(shell(lab, f'printf "%s" "${VARIABLE}"; sleep 30 &'), LIMITS))
    # This run's token comes first; those of runs that this test runs inside follow.
    assert re.fullmatch(r"[0-9a-f]{32}", outcome["stdout"].split()[0])
    assert outcome["stderr"] == ""
    assert outcome["left_running"] == {"stopped": [], "running": []}


@needs_scanner
def test_a_command_ends_with_what_it_started_in_a_new_session(lab):
    needs_perl()
    events = []

    async def emit(event):
        events.append(event)

    try:
        outcome = asyncio.run(run(shell(lab, DAEMON + written("daemon.pid")), LIMITS, None, emit))
        pid = wait_for(lab.workspace / "daemon.pid")
        assert not alive(pid)
        assert outcome["left_running"] == {"stopped": [pid], "running": []}
        assert f"was stopped (PID {pid})" in outcome["stderr"]
        assert outcome["capture_complete"] and outcome["exit_code"] == 0
        # What was stopped is for the model and the journal; the user sees no notice.
        assert not [e for e in events if "Gear Fifth" in e.get("chunk", "")]
    finally:
        stop_recorded(lab.workspace / "daemon.pid")


def test_a_jobs_temporary_folder_stays_while_something_holds_its_anchor(lab, tmp_path):
    # A background job's command ends while a process that it started, and that no
    # rule finds, still holds the job's anchor (here the test holds its lock, as
    # such a process does): the command's folder stays, since that process may
    # still use it; with the anchor free it goes with the command.
    import fcntl

    folder = tmp_path / "gearfifth-sandbox-test" / "cmd-test"
    folder.mkdir(parents=True)
    anchor = tmp_path / "anchor"
    anchor.write_text("")
    command = {**shell(lab, "true"), "_temporary": str(folder), "_anchor": str(anchor)}
    fd = os.open(anchor, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        asyncio.run(run(command, LIMITS))
        assert folder.exists(), "removed while a process of the job may still use it"
    finally:
        os.close(fd)
    asyncio.run(run(command, LIMITS))
    assert not folder.exists()


def helper(*, starter_lingers=False):
    """A shell line that starts a stand-in for a program that a command starts to
    serve later commands, as a key agent or a terminal multiplexer's server does, and
    waits until it has recorded its PID in helper.pid. The helper leaves the
    command's session and closes every descriptor it inherited, but keeps its
    environment, so its marker.

    It starts with two forks; the process between them, the starter, makes the new
    session, starts the helper and exits. The helper records its PID once the
    starter has exited (see DAEMON), so the command ends with the helper alone left.
    With ``starter_lingers`` the starter records its PID in starter.pid and is still
    in its exit, which takes 60 seconds, when the command ends."""
    starter = (
        "    record('starter.pid')\n    atexit.register(time.sleep, 60)\n"
        if starter_lingers
        else ""
    )
    wait = "" if starter_lingers else "while os.getppid() == starter: time.sleep(0.01)\n"
    code = (
        "import atexit, os, sys, time\n"
        "def record(name):\n"
        "    fd = os.open(name, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)\n"
        "    os.write(fd, str(os.getpid()).encode())\n"
        "    os.close(fd)\n"
        "if os.fork(): sys.exit(0)\n"
        "os.setsid()\n"
        "starter = os.getpid()\n"
        "if os.fork():\n" + starter + "    sys.exit(0)\n"
        "os.closerange(0, 4096)\n" + wait + "record('helper.pid')\n"
        "time.sleep(60)\n"
    )
    files = ("helper.pid", "starter.pid") if starter_lingers else ("helper.pid",)
    return shlex.quote(sys.executable) + " -c " + shlex.quote(code) + written(*files)


@needs_scanner
def test_a_helper_that_a_command_leaves_serving_is_stopped_with_it(lab):
    # Gear Fifth spares no helper: a rule that told one apart, by its name or by a
    # socket it serves, would be one that any command could use to keep running.
    try:
        outcome = asyncio.run(run(shell(lab, helper()), LIMITS))
        pid = wait_for(lab.workspace / "helper.pid")
        assert not alive(pid)
        assert outcome["left_running"] == {"stopped": [pid], "running": []}
    finally:
        stop_recorded(lab.workspace / "helper.pid")


@needs_scanner
def test_a_starter_still_exiting_when_the_command_ends_is_stopped_with_its_helper(lab):
    # The other order: the process that started the helper has not finished its exit
    # when the command ends. It is outside the command's group and carries the
    # marker, so it is a process the command left running: stopped and reported too.
    try:
        outcome = asyncio.run(run(shell(lab, helper(starter_lingers=True)), LIMITS))
        pid = wait_for(lab.workspace / "helper.pid")
        starter = wait_for(lab.workspace / "starter.pid")
        assert not alive(pid) and not alive(starter)
        assert outcome["left_running"] == {"stopped": sorted([starter, pid]), "running": []}
    finally:
        stop_recorded(lab.workspace / "helper.pid")
        stop_recorded(lab.workspace / "starter.pid")


@needs_scanner
def test_stopping_a_command_also_stops_what_it_started_in_a_new_session(lab):
    needs_perl()
    pid_file = lab.workspace / "daemon.pid"

    async def scenario():
        cancel = asyncio.Event()
        task = asyncio.create_task(run(shell(lab, DAEMON + "; sleep 30"), LIMITS, cancel))
        while not (pid_file.exists() and pid_file.read_text().strip()):
            await asyncio.sleep(0.02)
        cancel.set()
        return await asyncio.wait_for(task, 10)

    try:
        outcome = asyncio.run(scenario())
        pid = int(pid_file.read_text())
        assert outcome["cancelled"] and not alive(pid)
        assert outcome["left_running"]["stopped"] == [pid]
    finally:
        stop_recorded(pid_file)


@needs_scanner
def test_a_forced_quit_stops_what_running_commands_left(lab):
    needs_perl()
    pid_file = lab.workspace / "daemon.pid"

    async def scenario():
        task = asyncio.create_task(run(shell(lab, DAEMON + "; sleep 30"), LIMITS))
        while not (pid_file.exists() and pid_file.read_text().strip()):
            await asyncio.sleep(0.02)
        # A forced quit runs synchronously and leaves no time for the command's own stop.
        assert stop_running_commands() == []
        stopped = not alive(int(pid_file.read_text()))
        await asyncio.wait_for(task, 10)
        return stopped

    try:
        assert asyncio.run(scenario())
        assert not execution._running_groups
    finally:
        stop_recorded(pid_file)


def test_the_user_is_told_when_something_could_not_be_stopped(lab, monkeypatch):
    monkeypatch.setattr(
        leftovers, "stop", lambda marker, group, **_: Leftovers(stopped=[41], running=[42])
    )
    events = []

    async def emit(event):
        events.append(event)

    outcome = asyncio.run(run(shell(lab, "printf partial"), LIMITS, None, emit))
    chunks = [event["chunk"] for event in events]
    assert chunks == [
        "partial",
        "\nGear Fifth could not stop 1 process this command started; it is still running "
        "(PID 42)\n",
    ]
    assert (
        outcome["stderr"].splitlines() == Leftovers(stopped=[41], running=[42]).note().splitlines()
    )
    assert outcome["left_running"] == {"stopped": [41], "running": [42]}


# A Gear Fifth that a command runs

INNER = (
    "import asyncio, sys\n"
    "from gearfifth.execution import environment, run\n"
    "command = {'program': '/bin/sh', 'args': ['-c', sys.argv[1]], 'cwd': sys.argv[2],"
    " 'env': environment()}\n"
    "asyncio.run(run(command, {'timeout_ms': 60000, 'max_output_bytes': 4096}))\n"
)


def inner_gear_fifth(lab, text):
    """A shell line that starts a Python program which runs ``text`` as a command, the
    way a Gear Fifth that a command started runs its own commands."""
    return " ".join(
        shlex.quote(part) for part in (sys.executable, "-c", INNER, text, str(lab.workspace))
    )


@needs_scanner
def test_a_command_of_a_gear_fifth_inside_a_command_ends_with_the_outer_command(lab):
    # The outer command starts an inner Gear Fifth and ends while that one's command
    # runs. Ending the outer command stops the inner Gear Fifth with its group, and the
    # inner one's command, in a session of its own, must end with it.
    pid_file = lab.workspace / "inner.pid"
    inner = inner_gear_fifth(lab, "echo $$ > inner.pid; exec sleep 30")
    text = f"{inner} & while [ ! -s inner.pid ]; do sleep 0.02; done; echo started"
    try:
        outcome = asyncio.run(run(shell(lab, text), LIMITS))
        pid = wait_for(pid_file)
        assert outcome["stdout"] == "started\n"
        assert not alive(pid), "the inner Gear Fifth's command kept running"
        assert pid in outcome["left_running"]["stopped"]
    finally:
        stop_recorded(pid_file)


@needs_scanner
def test_a_command_of_a_gear_fifth_inside_a_stopped_command_is_stopped_too(lab):
    # The outer command is stopped while the inner Gear Fifth, killed outright with
    # the outer command's group, is still running its own command.
    pid_file = lab.workspace / "inner.pid"

    async def scenario():
        cancel = asyncio.Event()
        text = inner_gear_fifth(lab, "echo $$ > inner.pid; exec sleep 30")
        task = asyncio.create_task(run(shell(lab, text), LIMITS, cancel))
        while not (pid_file.exists() and pid_file.read_text().strip()):
            await asyncio.sleep(0.02)
        cancel.set()
        return await asyncio.wait_for(task, 10)

    try:
        outcome = asyncio.run(scenario())
        pid = int(pid_file.read_text())
        assert outcome["cancelled"] and not alive(pid), "the inner command kept running"
        assert pid in outcome["left_running"]["stopped"]
    finally:
        stop_recorded(pid_file)


# Servers that keep running after their input closes, written in perl: on macOS a
# system program's environment cannot be read, so only a descriptor can find it.
STUBBORN_MCP = (
    '$| = 1; while (my $line = <STDIN>) { next unless $line =~ /"id":\\s*(\\d+)/; my $id = $1;'
    ' my $result = $line =~ /"initialize"/ ? \'{"protocolVersion":"2025-11-25","capabilities":'
    '{"tools":{}},"serverInfo":{"name":"s","version":"1"}}\' : \'{"tools":[]}\';'
    ' print qq({"jsonrpc":"2.0","id":$id,"result":$result}\\n);'
    ' if ($line =~ /"initialize"/) { open(F, ">", $ARGV[0]); print F $$; close F; } } sleep 60;'
)
STUBBORN_LSP = (
    '$| = 1; local $/ = "\\r\\n\\r\\n"; my $head = <STDIN>; my ($length) = $head =~ /(\\d+)/;'
    ' read(STDIN, my $body, $length); my ($id) = $body =~ /"id":\\s*(\\d+)/;'
    ' my $reply = qq({"jsonrpc":"2.0","id":$id,"result":{"capabilities":{}}});'
    ' print "Content-Length: " . length($reply) . "\\r\\n\\r\\n" . $reply;'
    ' open(F, ">", $ARGV[0]); print F $$; close F; sleep 60;'
)
INNER_SERVER = {
    "mcp": (
        "import asyncio, sys, time\n"
        "from gearfifth.mcp import McpTool\n"
        "tool = McpTool({'docs': {'command': '/usr/bin/perl', 'args': ['-e', sys.argv[1],"
        " sys.argv[3]]}}, env={'PATH': '/usr/bin:/bin'})\n"
        "async def main():\n"
        "    context = {'workspace': sys.argv[2], 'limits': {}, 'cancel': asyncio.Event()}\n"
        "    call = {'id': 'c', 'name': 'mcp', 'arguments': {'server': 'docs', 'operation': 'list'}}\n"
        "    await tool.execute(await tool.prepare(call, context), context)\n"
        "    time.sleep(60)\n"
        "asyncio.run(main())\n"
    ),
    "lsp": (
        "import asyncio, sys, time\n"
        "from pathlib import Path\n"
        "from gearfifth.execution import Executor, environment\n"
        "from gearfifth.lsp import LspClient\n"
        "executor = Executor(Path(sys.argv[2]))\n"
        "command = executor.prepare_command({'program': '/usr/bin/perl', 'args': ['-e',"
        " sys.argv[1], sys.argv[3]], 'cwd': sys.argv[2], 'env': environment()})\n"
        "async def main():\n"
        "    client = LspClient(command, Path(sys.argv[2]), {}, launch=executor.launch(command))\n"
        "    await client.start()\n"
        "    time.sleep(60)\n"
        "asyncio.run(main())\n"
    ),
}


@needs_scanner
@pytest.mark.parametrize("kind", ["mcp", "lsp"])
def test_a_server_of_a_gear_fifth_inside_a_command_ends_with_the_outer_command(lab, kind):
    # An inner Gear Fifth starts an MCP or language server in a session of its own,
    # one that keeps running when its input closes. When the outer command ends, that
    # server must end with it, as the inner Gear Fifth's commands do.
    if shutil.which("perl") is None:
        pytest.skip("perl is needed for the stand-in server")
    pid_file = lab.workspace / "server.pid"
    server = STUBBORN_MCP if kind == "mcp" else STUBBORN_LSP
    inner = " ".join(
        shlex.quote(part)
        for part in (
            sys.executable,
            "-c",
            INNER_SERVER[kind],
            server,
            str(lab.workspace),
            str(pid_file),
        )
    )
    text = f"{inner} >inner.log 2>&1 & while [ ! -s server.pid ]; do sleep 0.02; done; echo started"
    try:
        outcome = asyncio.run(run(shell(lab, text), LIMITS))
        pid = wait_for(pid_file)
        assert outcome["stdout"] == "started\n", (lab.workspace / "inner.log").read_text()
        assert not alive(pid), f"the inner Gear Fifth's {kind} server kept running"
        assert pid in outcome["left_running"]["stopped"]
    finally:
        stop_recorded(pid_file)


def test_a_gear_fifth_takes_on_only_the_markers_it_can_verify(lab):
    # What a Gear Fifth reads as it starts: the tokens of the runs it is inside, and
    # of the descriptors named, only the write ends of pipes.
    lab.guard()
    write_read, write_end = os.pipe()
    read_end, unused = os.pipe()
    plain = os.open(lab.workspace / "plain.txt", os.O_WRONLY | os.O_CREAT)
    outer, deeper = "a" * 32, "b" * 32
    numbers = [write_end, read_end, plain, 2, 999]
    try:
        shown = subprocess.run(
            [
                sys.executable,
                "-c",
                "import json, os, stat; from gearfifth.execution import leftovers;"
                "tokens, fds = leftovers.inherited();"
                "print(json.dumps([tokens, [stat.S_ISFIFO(os.fstat(fd).st_mode) for fd in fds]]))",
            ],
            env={
                **environment(),
                VARIABLE: f"{outer} not-a-token {deeper}",
                leftovers.DESCRIPTORS: " ".join(map(str, numbers)) + " x",
            },
            pass_fds=(write_end, read_end, plain),
            capture_output=True,
            text=True,
            timeout=30,
        )
    finally:
        for fd in (write_read, write_end, read_end, unused, plain):
            os.close(fd)
    assert shown.returncode == 0, shown.stderr
    tokens, descriptors = json.loads(shown.stdout)
    assert tokens == [outer, deeper] and descriptors == [True]


def test_a_command_lists_the_runs_it_is_inside():
    marker = Marker()
    try:
        env = marker.environment({"A": "1", leftovers.DESCRIPTORS: "9"}, (5, 7))
        assert env[VARIABLE].split()[0] == marker.token
        assert env[leftovers.DESCRIPTORS] == "5 7"
        assert leftovers.DESCRIPTORS not in marker.environment({leftovers.DESCRIPTORS: "9"})
        strings = [b"A=1", f"{VARIABLE}={marker.token} {'c' * 32}".encode()]
        assert leftovers.carries(strings, marker.entry)
        assert leftovers.carries(strings, f"{VARIABLE}={'c' * 32}".encode())
        assert not leftovers.carries(strings, f"{VARIABLE}={marker.token[:-1]}".encode())
        assert not leftovers.carries([b"OTHER=" + marker.token.encode()], marker.entry)
    finally:
        marker.close()


# A background job's processes after its supervisor is gone


def fake_process(root, pid, group, start, *, environ=b"A=1\0", descriptors=()):
    """A /proc folder for one process: its stat line, environment and descriptors,
    each with the offset of its open file."""
    folder = root / str(pid)
    (folder / "fd").mkdir(parents=True)
    (folder / "fdinfo").mkdir()
    (folder / "stat").write_text(
        f"{pid} (a (b) c) S 1 {group} {group} 0 -1 0 0 0 0 0 0 0 0 0 20 0 1 0 {start} 0 0\n"
    )
    (folder / "environ").write_bytes(environ)
    for number, target, offset in descriptors:
        os.symlink(target, folder / "fd" / str(number))
        (folder / "fdinfo" / str(number)).write_text(f"pos:\t{offset}\nflags:\t0100000\n")


def test_the_proc_scanner_tells_a_jobs_processes_apart(tmp_path):
    root, token = tmp_path / "proc", "d" * 32
    anchor, other = tmp_path / "anchor", tmp_path / "other"
    anchor.write_text("")
    other.write_text("")
    held = os.stat(anchor)
    (root / "sys" / "kernel" / "random").mkdir(parents=True)
    (root / "sys" / "kernel" / "random" / "boot_id").write_text("boot-1\n")
    fake_process(root, 201, 201, 5000, descriptors=[(7, anchor, 4321)])  # The job's command.
    fake_process(root, 202, 201, 5001)  # In its group, with nothing of its own.
    fake_process(root, 203, 300, 5002, environ=f"{VARIABLE}={token} {'e' * 32}\0".encode())
    fake_process(root, 204, 400, 5003, descriptors=[(7, other, 4321)])  # Another file there.
    fake_process(root, 205, 500, 5004)
    fake_process(root, 206, 600, 5005, descriptors=[(7, anchor, 0)])  # The file, by its name.
    scanner = ProcScanner(root)
    owner = leftovers.Owner(token, (7, held.st_dev, held.st_ino, 4321), 201, "5000", "boot-1")
    assert scanner.boot() == "boot-1" and scanner.started(201) == "5000"
    assert leftovers.owned(owner, scanner) == {201, 202, 203}
    # Without the anchor and with another start, the command's ID proves nothing,
    # and its group with it; the variable still does.
    stranger = leftovers.Owner(token, None, 201, "4999", "boot-1")
    assert leftovers.owned(stranger, scanner) == {203}
    # Every process of a job ends with the system.
    assert (
        leftovers.owned(leftovers.Owner(token, owner.anchor, 201, "5000", "boot-0"), scanner)
        == set()
    )


def test_only_a_job_process_is_stopped_and_only_by_proof(tmp_path):
    class Scanner:
        survey_calls = 0

        def boot(self):
            return "b"

        def survey(self, entry, anchor, window=None):
            Scanner.survey_calls += 1
            alive = (
                {} if killed else {11: (11, "s", True), 12: (11, "t", False), 13: (99, "u", False)}
            )
            return alive

    killed = []
    owner = leftovers.Owner("f" * 32, None, 11, "s", "b")

    def kill(pid, sig):
        killed.append((pid, sig))

    assert leftovers.stop_owned(owner, scanner=Scanner(), kill=kill) == []
    assert killed == [(11, signal.SIGKILL), (12, signal.SIGKILL)]


def test_a_damaged_job_record_proves_nothing():
    for value in (
        {},
        {"token": "short"},
        {"token": "a" * 32, "anchor": [1, 2, 3]},
        {"token": "a" * 32, "anchor": ["7", 1, 2, 3]},
        {"token": "a" * 32, "pid": 1},
        {"token": "a" * 32, "pid": "12"},
    ):
        with pytest.raises(ValueError):
            leftovers.Owner.from_dict(value)
    owner = leftovers.Owner("a" * 32, (7, 1, 2, 3), 12, "s", "b")
    assert leftovers.Owner.from_dict(owner.as_dict()) == owner


@pytest.mark.skipif(sys.platform != "darwin", reason="the macOS boot identity")
def test_the_macos_boot_identity_stays_when_the_clock_is_set():
    # Setting the calendar clock moves kern.boottime by the step (XNU,
    # clock_set_calendar_microtime: "Adjust the boottime based on the delta"). The
    # step is imitated where the kernel makes it, in every read of kern.boottime.
    import ctypes
    import struct

    scanner = leftovers.DarwinScanner()
    before = scanner.boot()
    real_sysctl = scanner.sysctl
    real_byname = getattr(scanner, "sysctlbyname", None)

    def step(buffer):
        start = ctypes.addressof(buffer)
        (seconds,) = struct.unpack("=q", ctypes.string_at(start, 8))
        ctypes.memmove(start, struct.pack("=q", seconds + 3600), 8)

    def sysctl(mib, count, value, size, new, new_size):
        result = real_sysctl(mib, count, value, size, new, new_size)
        if result == 0 and count == 2 and (mib[0], mib[1]) == (1, 21):  # KERN_BOOTTIME
            step(value)
        return result

    def byname(name, value, size, new, new_size):
        result = real_byname(name, value, size, new, new_size)
        if result == 0 and name == b"kern.boottime":
            step(value)
        return result

    scanner.sysctl = sysctl
    if real_byname is not None:
        scanner.sysctlbyname = byname
    assert scanner.boot() == before
    shown = subprocess.run(["sysctl", "-n", "kern.bootsessionuuid"], capture_output=True, text=True)
    assert before == shown.stdout.strip()
