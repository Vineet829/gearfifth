"""Real-kernel Linux checks of the bubblewrap backend.

They run when the machine has bubblewrap 0.12.0 or newer at /usr/bin/bwrap and
allows unprivileged user namespaces. Otherwise each test is skipped with the
reason that the backend's own self-check gives. Set
GEARFIFTH_LINUX_ISOLATION_REQUIRED=1 to fail instead of skipping, on a machine that
must run them. The container runner sets GEARFIFTH_LINUX_EXPECT_UNAVAILABLE=1 to
check that a kernel without namespaces is reported as unavailable.
"""

import asyncio
import functools
import json
import os
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import pytest

from gearfifth.execution import Executor, default_backend, environment
from gearfifth.execution.bubblewrap import SYSTEM_ROOTS
from gearfifth.protocol import GearFifthError
from gearfifth.tools import ToolRegistry

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="real Linux namespaces required")
LIMITS = {"timeout_ms": 3000, "max_output_bytes": 4096}
EXPECT_UNAVAILABLE = os.environ.get("GEARFIFTH_LINUX_EXPECT_UNAVAILABLE") == "1"
REQUIRED = os.environ.get("GEARFIFTH_LINUX_ISOLATION_REQUIRED") == "1"


def executor(workspace, *, writable=False, network=False):
    return Executor(
        workspace,
        {
            "kind": "os",
            "backend": "bubblewrap",
            "fs": "workspace_write" if writable else "read_only",
            "network": network,
        },
    )


def command(execution, code):
    return execution.prepare_command(
        {
            "program": "/bin/sh",
            "args": ["-c", code],
            "cwd": str(execution.workspace),
            "env": environment(),
        }
    )


async def execute(execution, code, **kwargs):
    return await execution.run(command(execution, code), LIMITS, **kwargs)


@functools.cache
def unavailable():
    """Return why bubblewrap isolation cannot run here, or None when it can."""
    with tempfile.TemporaryDirectory(prefix="gearfifth-bwrap-probe-") as folder:
        try:
            execution = executor(Path(folder))
        except GearFifthError as error:
            return error.message
        try:
            asyncio.run(execution.probe())
        except GearFifthError as error:
            return error.message
        finally:
            execution.close()
    return None


@pytest.fixture(autouse=True)
def bubblewrap_available(request):
    if EXPECT_UNAVAILABLE and request.node.originalname == "test_linux_namespace_capability":
        return
    reason = unavailable()
    if reason is not None:
        message = f"bubblewrap isolation is unavailable here: {reason}"
        if REQUIRED:
            pytest.fail(message)
        pytest.skip(message)


def sandbox_python():
    """Return a Python interpreter that commands inside the sandbox can run.

    The sandbox mounts only system roots such as /usr, so the checkout's .venv
    and the home folder do not exist inside it. The commands below need only
    the standard library.
    """
    for candidate in (sys.executable, "/usr/bin/python3", "/usr/local/bin/python3"):
        path = Path(os.path.realpath(candidate))
        if path.is_file() and os.access(path, os.X_OK):
            if any(path.is_relative_to(root) for root in SYSTEM_ROOTS):
                return str(path)
    pytest.skip(
        "no Python interpreter under the sandbox's system roots "
        f"({', '.join(SYSTEM_ROOTS)}); install python3"
    )


def test_linux_namespace_capability(tmp_path):
    assert default_backend() == "bubblewrap"
    execution = executor(tmp_path)
    try:
        if os.environ.get("GEARFIFTH_LINUX_EXPECT_UNAVAILABLE") == "1":
            with pytest.raises(GearFifthError, match="self-check failed") as error:
                asyncio.run(execution.probe())
            assert error.value.code == "isolation_unavailable"
            print(str(error.value))
        else:
            asyncio.run(execution.probe())
    finally:
        execution.close()


@pytest.mark.parametrize("writable", [False, True])
def test_filesystem_scope_and_protected_files(tmp_path, writable):
    workspace = tmp_path / "project"
    workspace.mkdir()
    (workspace / "file.txt").write_text("ordinary")
    (workspace / "nested").mkdir()
    (workspace / "nested/file.txt").write_text("nested")
    external = tmp_path / "external"
    external.write_text("outside secret")
    for name in (
        ".env",
        ".env.example",
        "credentials.toml",
        "key.pem",
        ".git/config",
        ".config/gh/token",
    ):
        path = workspace / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("secret")
    execution = executor(workspace, writable=writable)

    async def scenario():
        await execution.probe()
        assert (await execute(execution, "cat file.txt"))["stdout"] == "ordinary"
        write = await execute(execution, "printf updated > file.txt")
        assert (write["exit_code"] == 0) == writable
        for path in (
            external,
            *[
                workspace / name
                for name in (
                    ".env",
                    ".env.example",
                    "credentials.toml",
                    "key.pem",
                    ".git/config",
                    ".config/gh/token",
                )
            ],
        ):
            assert (await execute(execution, f"cat {shlex.quote(str(path))}"))["exit_code"] != 0
        for code in (
            "echo denied > new.txt",
            "echo denied > nested/.env.new",
            "mv file.txt renamed",
            "rm file.txt",
            "mkdir newdir",
        ):
            assert (await execute(execution, code))["exit_code"] != 0
        scratch = await execute(execution, 'echo scratch > "$TMPDIR/output"; cat "$TMPDIR/output"')
        assert scratch["exit_code"] == 0 and scratch["stdout"] == "scratch\n"
        assert not (workspace / "new.txt").exists()
        assert external.read_text() == "outside secret"

    try:
        asyncio.run(scenario())
        assert (workspace / "file.txt").read_text() == ("updated" if writable else "ordinary")
    finally:
        execution.close()


def test_symlinks_special_files_and_hardlinks(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    outside = tmp_path / "secret"
    outside.write_text("secret")
    (workspace / "link").symlink_to(outside)
    os.mkfifo(workspace / "pipe")
    execution = executor(workspace)
    try:
        result = asyncio.run(execute(execution, "test ! -e link && test ! -e pipe"))
        assert result["exit_code"] == 0
        os.link(outside, workspace / "hardlink")
        with pytest.raises(GearFifthError, match="hardlinked"):
            asyncio.run(execute(execution, "echo must-not-run"))
    finally:
        execution.close()


def test_new_host_secrets_and_replaced_files_do_not_enter_pinned_view(tmp_path):
    (tmp_path / "safe").write_text("safe")
    execution = executor(tmp_path)

    async def scenario():
        from gearfifth.execution import run

        async with execution.launch(command(execution, "cat safe; test ! -e .env.new")) as wrapped:
            # Simulate host changes after the filtered view was acquired.
            (tmp_path / "safe").rename(tmp_path / "old")
            (tmp_path / "safe").write_text("replacement")
            (tmp_path / ".env.new").write_text("new secret")
            outcome = await run(wrapped, LIMITS)
            assert outcome["exit_code"] == 0 and outcome["stdout"] == "safe"

    try:
        asyncio.run(scenario())
    finally:
        execution.close()


def test_network_namespace_blocks_host_loopback(tmp_path):
    python = sandbox_python()

    async def scenario():
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        code = shlex.join(
            [
                python,
                "-c",
                f"import socket; socket.create_connection(('127.0.0.1',{port}),timeout=.3).close()",
            ]
        )
        try:
            for network in (False, True):
                execution = executor(tmp_path, network=network)
                try:
                    result = await execute(execution, code)
                    assert (result["exit_code"] == 0) == network, result
                finally:
                    execution.close()
        finally:
            server.close()
            await server.wait_closed()

    asyncio.run(scenario())


@pytest.mark.parametrize("timeout", [False, True])
def test_cancellation_reaps_session_escaping_descendants(tmp_path, timeout):
    python = sandbox_python()
    marker = tmp_path / "heartbeat"
    marker.write_text("")
    execution = executor(tmp_path, writable=True)

    async def scenario():
        cancel = asyncio.Event()
        ready = asyncio.Event()

        async def emit(event):
            if "ready" in event["chunk"]:
                ready.set()
                if not timeout:
                    cancel.set()

        code = "import os,time; pid=os.fork(); os.setsid() if pid==0 else None; print('ready',flush=True);\nwhile True:\n open('heartbeat','a').write('x'); time.sleep(.02)"
        result = await execution.run(
            command(execution, shlex.join([python, "-c", code])),
            {**LIMITS, "timeout_ms": 250 if timeout else 3000},
            cancel,
            emit,
        )
        assert ready.is_set()
        assert result["timed_out" if timeout else "cancelled"]
        content = marker.read_bytes()
        await asyncio.sleep(0.15)
        assert marker.read_bytes() == content

    try:
        asyncio.run(scenario())
    finally:
        execution.close()


def test_background_uses_same_scope_and_survives_parent_close(tmp_path):
    workspace = tmp_path / "project"
    workspace.mkdir()
    marker = workspace / "marker"
    marker.write_text("")
    home = tmp_path / "home"
    home.mkdir()
    registry = ToolRegistry(
        workspace,
        {
            "home": str(home),
            "mode": "build",
            "enforcement": {
                "kind": "os",
                "backend": "bubblewrap",
                "fs": "workspace_write",
                "network": False,
            },
        },
    )

    async def scenario():
        await registry.executor.probe()
        result = await registry.execute(
            {
                "id": "background",
                "name": "background",
                "arguments": {
                    "command": "echo ready; echo started > marker; sleep 20",
                    "timeout_ms": 30000,
                },
            },
            {"mode": "build", "approved": True},
        )
        assert result["status"] == "success", result
        identifier = json.loads(result["output"])["id"]
        scratch = registry.executor.sandbox.scratch_root
        try:
            deadline = time.monotonic() + 5
            while not marker.read_text() and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert marker.read_text() == "started\n"
            registry.executor.close()
            assert scratch.exists()
            with pytest.raises(GearFifthError):
                with registry.tdd_lease():
                    pass
            registry.jobs.stop(identifier)
            while registry.jobs.get(identifier)["active"] and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            assert registry.jobs.get(identifier)["state"] == "cancelled"
            assert not scratch.exists()
        finally:
            registry.jobs.stop(identifier)

    try:
        asyncio.run(scenario())
    finally:
        asyncio.run(registry.close())


def test_mount_authority_descriptors_do_not_leak_to_command(tmp_path):
    (tmp_path / "file").write_text("safe")
    execution = executor(tmp_path)
    code = "import os,json; print(json.dumps({name:os.readlink('/proc/self/fd/'+name) for name in os.listdir('/proc/self/fd') if name not in ('0','1','2') and os.path.exists('/proc/self/fd/'+name)}))"
    try:
        outcome = asyncio.run(execute(execution, shlex.join([sandbox_python(), "-c", code])))
        assert outcome["exit_code"] == 0
        assert json.loads(outcome["stdout"]) == {}
    finally:
        execution.close()


# Outside the sandbox: keeps every descriptor it is sent until it is stopped.
RECEIVER = """import socket, sys, time
server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
server.bind("\\0" + sys.argv[1]); server.listen(1); server.settimeout(10)
print("ready", flush=True)
connection, _ = server.accept()
kept = socket.recv_fds(connection, 16, 16)
connection.sendall(b"k")
time.sleep(30)
"""
# Inside: sends every descriptor it holds besides 0, 1 and 2, then waits for the answer.
SENDER = """import os, socket, sys
held = [int(name) for name in os.listdir("/proc/self/fd") if int(name) > 2]
held = [fd for fd in held if os.path.exists(f"/proc/self/fd/{fd}")]
client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
client.connect("\\0" + sys.argv[1])
socket.send_fds(client, [b"x"], held) if held else client.sendall(b"x")
print(len(held), client.recv(1).decode())
"""


def test_a_sandboxed_command_cannot_have_the_stop_end_a_process_outside(tmp_path):
    # With the network on, the sandbox shares abstract Unix sockets with this
    # computer. Holding the run's marker descriptor, a command could hand it to a
    # process outside that accepts descriptors, and the stop would end that process.
    name = f"gearfifth-test-{os.getpid()}-{time.monotonic_ns()}"
    receiver = subprocess.Popen(
        [sys.executable, "-c", RECEIVER, name], stdout=subprocess.PIPE, text=True
    )
    execution = executor(tmp_path, network=True)
    try:
        assert receiver.stdout.readline() == "ready\n"
        text = shlex.join([sandbox_python(), "-c", SENDER, name])
        outcome = asyncio.run(execute(execution, text))
        assert outcome["exit_code"] == 0 and outcome["stdout"] == "0 k\n", outcome
        assert outcome["left_running"] == {"stopped": [], "running": []}
        assert receiver.poll() is None
    finally:
        execution.close()
        receiver.kill()
        receiver.wait()


def test_bounded_view_failure_closes_descriptors(tmp_path, monkeypatch):
    import gearfifth.execution.bubblewrap as backend

    for index in range(4):
        (tmp_path / f"file{index}").write_text("x")
    execution = executor(tmp_path)
    monkeypatch.setattr(backend, "MAX_FILES", 2)

    async def scenario():
        before = len(list(Path("/proc/self/fd").iterdir()))
        for _ in range(5):
            with pytest.raises(GearFifthError, match="descriptor budget"):
                await execute(execution, "echo must-not-run")
        assert len(list(Path("/proc/self/fd").iterdir())) == before

    try:
        asyncio.run(scenario())
    finally:
        execution.close()


def test_cancel_during_view_preparation_joins_worker_and_closes_descriptors(tmp_path, monkeypatch):
    from gearfifth.tools.search import Walker

    (tmp_path / "file").write_text("safe")
    entered = threading.Event()
    original = Walker.walk

    def paused_walk(self, *args, **kwargs):
        for entry in original(self, *args, **kwargs):
            yield entry
            entered.set()
            # Deterministic readiness: cancellation must reach this worker while
            # the event loop remains free to process the cancellation request.
            while not self.cancel.is_set():
                time.sleep(0.001)
            raise GearFifthError("cancelled", "Test traversal cancelled")

    monkeypatch.setattr(Walker, "walk", paused_walk)
    execution = executor(tmp_path)

    async def scenario():
        before = len(list(Path("/proc/self/fd").iterdir()))
        task = asyncio.create_task(execute(execution, "echo must-not-run"))
        async with asyncio.timeout(3):
            while not entered.is_set():
                await asyncio.sleep(0.001)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        assert len(list(Path("/proc/self/fd").iterdir())) == before

    try:
        asyncio.run(scenario())
    finally:
        execution.close()


def test_each_command_and_job_has_its_own_temporary_folder_and_home(tmp_path):
    workspace, home = tmp_path / "project", tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    gate = workspace / "gate"  # the view admits files that exist at launch
    gate.write_text("")
    registry = ToolRegistry(
        workspace,
        {
            "home": str(home),
            "mode": "build",
            "enforcement": {
                "kind": "os",
                "backend": "bubblewrap",
                "fs": "workspace_write",
                "network": False,
            },
        },
    )

    async def shell(code, call_id):
        result = await registry.execute(
            {"id": call_id, "name": "shell", "arguments": {"command": code}},
            {"mode": "build", "approved": True},
        )
        return result["output"]

    async def scenario():
        root = registry.executor.sandbox.scratch_root
        # Some tools leave read-only folders behind, such as Go's module cache in HOME.
        first = await shell(
            'echo "$TMPDIR"; echo "$HOME"; echo left > "$TMPDIR/note"; echo home > "$HOME/.rc";'
            ' mkdir -p "$HOME/go/mod"; touch "$HOME/go/mod/file"; chmod 500 "$HOME/go/mod" "$HOME/go"',
            "a",
        )
        folder, first_home = (Path(line) for line in first.splitlines()[:2])
        second = await shell(
            f'echo "$TMPDIR"; echo "$HOME"; cat "$TMPDIR/note" "$HOME/.rc"; ls {folder}', "b"
        )
        other, other_home = (Path(line) for line in second.splitlines()[:2])
        assert folder == first_home and other == other_home
        assert folder != other and folder.parent == root == other.parent
        assert "left" not in second and "\nhome\n" not in second
        assert not folder.exists() and not other.exists()  # each went with its command
        result = await registry.execute(
            {
                "id": "j",
                "name": "background",
                "arguments": {
                    "command": 'echo "$TMPDIR"; while [ "$(cat gate)" != go ]; do sleep 0.05; done',
                    "timeout_ms": 20000,
                },
            },
            {"mode": "build", "approved": True},
        )
        assert result["status"] == "success", result
        job = json.loads(result["output"])["id"]
        deadline = time.monotonic() + 10
        while not (text := registry.jobs.read_output(job)["text"]) and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        job_folder = Path(text.splitlines()[0])
        assert job_folder.parent == root and job_folder.is_dir()
        assert job_folder not in (folder, other)
        gate.write_text("go")
        while registry.jobs.get(job)["active"] and time.monotonic() < deadline:
            await asyncio.sleep(0.05)
        assert registry.jobs.get(job)["state"] == "exited"
        assert not job_folder.exists() and root.is_dir()
        return root

    try:
        root = asyncio.run(scenario())
    finally:
        gate.write_text("go")
        registry.executor.close()
    assert not root.exists()


def test_toolchains_in_the_home_folder_run_read_only_and_their_secrets_read_as_empty(
    tmp_path, monkeypatch
):
    # Made-up toolchain folders and secrets at their usual places in a temporary home.
    home = (tmp_path / "home").resolve()
    tool = home / ".cargo/bin/tool"
    tool.parent.mkdir(parents=True)
    tool.write_text("#!/bin/sh\necho tool runs\n")
    tool.chmod(0o755)
    secrets = [
        home / ".cargo/credentials.toml",
        home / ".cargo/config.toml",
        home / ".nvm/versions/node/v22.0.0/etc/npmrc",
        home / ".local/share/uv/tools/example/pip.conf",
    ]
    closed = [home / ".ssh/id_ed25519", home / "Documents/notes.txt", home / ".gearfifth/x"]
    for path in (*secrets, *closed):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("made-up secret\n")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    workspace = tmp_path / "project"
    workspace.mkdir()
    execution = executor(workspace, writable=True)

    async def scenario():
        # Through sh, in case the temporary folder does not allow running programs.
        outcome = await execute(execution, f"/bin/sh {shlex.quote(str(tool))}")
        assert outcome["stdout"] == "tool runs\n", outcome
        for path in secrets:
            outcome = await execute(execution, f"cat {shlex.quote(str(path))}")
            assert "made-up" not in outcome["stdout"], path
        for path in closed:
            assert (await execute(execution, f"cat {shlex.quote(str(path))}"))["exit_code"] != 0
        for target in (home / ".cargo/bin/new", tool, home / "new"):
            code = f"echo changed > {shlex.quote(str(target))}"
            assert (await execute(execution, code))["exit_code"] != 0, target
        assert tool.read_text() == "#!/bin/sh\necho tool runs\n"
        names = await execute(execution, 'echo "$CARGO_HOME"; echo "${RUSTUP_HOME-none}"')
        assert names["stdout"] == f"{home / '.cargo'}\nnone\n"

    try:
        asyncio.run(scenario())
    finally:
        execution.close()


def test_caches_and_build_output_go_to_the_workspace_cache_and_last(tmp_path):
    execution = executor(tmp_path, writable=True)

    async def scenario():
        names = "GOCACHE CARGO_TARGET_DIR PYTHONPYCACHEPREFIX UV_CACHE_DIR npm_config_cache"
        first = await execute(
            execution,
            f'for name in {names}; do eval "echo \\$$name"; done; '
            'mkdir -p "$GOCACHE" && echo kept > "$GOCACHE/entry"',
        )
        assert first["exit_code"] == 0, first
        folders = {Path(line).parent for line in first["stdout"].splitlines()}
        assert len(folders) == 1 and not folders.pop().is_relative_to(tmp_path)
        second = await execute(execution, 'cat "$GOCACHE/entry"')
        assert second["stdout"] == "kept\n"

    try:
        asyncio.run(scenario())
    finally:
        execution.close()


def test_a_command_that_creates_a_file_in_the_folder_is_told_why_it_failed(tmp_path):
    execution = executor(tmp_path, writable=True)
    try:
        prepared = command(execution, "echo 1 > job.pid")
        outcome = asyncio.run(execution.run(prepared, LIMITS))
        assert outcome["exit_code"] != 0
        note = execution.sandbox.explain(
            outcome, prepared, {"isolation_after_ask": {"kind": "host"}}
        )
        assert note.startswith(
            "[Sandbox: on Linux, commands here cannot create, rename or delete files in this folder"
        ), (outcome, note)
        assert note.endswith(
            "Switch to Ask or Auto (Shift-Tab, /ask or /auto) to run it on this computer.]"
        )
    finally:
        execution.close()
