import asyncio
import contextlib
import fcntl
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import gearfifth.execution as execution
from gearfifth.execution import (
    Executor,
    bubblewrap,
    environment,
    passed_variables,
    run,
    withheld_count,
    without_own_environment,
)
from gearfifth.execution import logs as command_logs
from gearfifth.execution.logs import LogStore
from gearfifth.execution.storage import lock_file
from gearfifth.protocol import GearFifthError
from gearfifth.tools import ToolRegistry


def command(workspace, code):
    return {"program": "/bin/sh", "args": ["-c", code], "cwd": str(workspace), "env": environment()}


def test_shell_exit_streams_and_secret_environment(tmp_path, monkeypatch):
    monkeypatch.setenv("GEARFIFTH_TEST_SECRET", "not-for-commands")
    result = asyncio.run(
        run(
            command(
                tmp_path, 'printf "%s" "${GEARFIFTH_TEST_SECRET-unset}"; printf bad >&2; exit 7'
            ),
            {"timeout_ms": 1000, "max_output_bytes": 1000},
        )
    )
    assert result["exit_code"] == 7
    assert result["stdout"] == "unset" and result["stderr"] == "bad"


def test_pass_env_reaches_commands_but_provider_keys_never_do(tmp_path, monkeypatch):
    monkeypatch.setenv("JAVA_HOME", "/opt/example-jdk")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "default-provider-key")
    monkeypatch.setenv("CUSTOM_MODEL_KEY", "configured-provider-key")
    monkeypatch.setenv("GEARFIFTH_TEST_UNLISTED", "unlisted")
    # Configuration refuses these names; an embedder's own dictionary skips that check.
    config = {
        "home": str(tmp_path),
        "mode": "build",
        "api_key_env": "CUSTOM_MODEL_KEY",
        "shell": {"pass_env": ["JAVA_HOME", "ANTHROPIC_API_KEY", "CUSTOM_MODEL_KEY"]},
    }
    assert passed_variables(config) == ("JAVA_HOME",)
    assert passed_variables({}) == ()
    registry = ToolRegistry(tmp_path, config)
    script = (
        'printf "%s|%s|%s|%s" "${JAVA_HOME-unset}" "${ANTHROPIC_API_KEY-unset}" '
        '"${CUSTOM_MODEL_KEY-unset}" "${GEARFIFTH_TEST_UNLISTED-unset}"'
    )

    async def scenario():
        result = await registry.execute(
            {"id": "a", "name": "shell", "arguments": {"command": script}},
            {"mode": "build", "approved": True},
        )
        await registry.close()
        return result

    result = asyncio.run(scenario())
    assert result["status"] == "success"
    assert "/opt/example-jdk|unset|unset|unset" in result["output"]
    default = withheld_count()
    assert withheld_count(("JAVA_HOME",)) == default - 1
    assert default == len(set(os.environ) - set(environment()))


def test_timeout_and_cancellation_stop_process_groups(tmp_path):
    async def scenario(cancelled):
        cancellation = asyncio.Event()

        async def stop():
            while not (tmp_path / "ready").exists():
                await asyncio.sleep(0.01)
            cancellation.set()

        task = asyncio.create_task(stop()) if cancelled else None
        try:
            result = await run(
                command(tmp_path, "touch ready; sleep 10 & wait"),
                # Cancellation is triggered by readiness, not a race with the
                # short deadline used for the separate timeout case.
                {"timeout_ms": 5000 if cancelled else 150, "max_output_bytes": 1000},
                cancellation,
            )
            if task:
                await asyncio.wait_for(task, 1)
            return result
        finally:
            if task:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    assert asyncio.run(scenario(False))["timed_out"]
    (tmp_path / "ready").unlink(missing_ok=True)
    assert asyncio.run(scenario(True))["cancelled"]


def test_offloaded_originals_and_selective_recall_never_reexecute(tmp_path):
    registry = ToolRegistry(
        tmp_path,
        {"home": str(tmp_path), "mode": "build", "limits": {"tool_output_max_bytes": 1024}},
    )

    async def scenario():
        result = await registry.execute(
            {
                "id": "a",
                "name": "shell",
                "arguments": {
                    "command": "echo once >> marker; i=0; while [ $i -lt 500 ]; do echo abcdefghijklmnop; i=$((i+1)); done; echo UNIQUE_RESULT >&2"
                },
            },
            {"mode": "build", "approved": True},
        )
        assert result["status"] == "success"
        assert result["truncated"] and len(result["output"].encode()) <= 1024
        identifier = re.search(r"id=(cmd-[a-z0-9]+)", result["output"])[1]
        page = registry.logs.read(identifier, "stderr", query="UNIQUE_RESULT", max_bytes=1024)
        assert page["query_found"] and page["capture_complete"]
        assert "UNIQUE_RESULT" in page["text"]
        registry.logs.read(identifier, "stdout", offset=500)
        assert (tmp_path / "marker").read_text() == "once\n"
        raw = registry.logs.path(identifier) / "stdout"
        raw.write_bytes(b"tampered")
        with pytest.raises(GearFifthError):
            registry.logs.read(identifier)

    asyncio.run(scenario())


def test_log_bounds_and_incomplete_capture(tmp_path, monkeypatch):
    monkeypatch.setattr("gearfifth.execution.logs.STREAM_LIMIT", 1024)
    logs = LogStore(tmp_path, tmp_path)
    capture = logs.begin("test")
    capture.append("stdout", b"x" * 3000)
    capture.finish({"cancelled": False, "timed_out": False, "exit_code": 0})
    page = logs.read(capture.id, max_bytes=1024)
    assert page["stored_bytes"] == 1024 and page["observed_bytes"] == 3000
    assert not page["capture_complete"]
    assert len(json.dumps(page, separators=(",", ":")).encode()) <= 1024


def test_output_tool_returns_exact_match_excerpts_and_continuation(tmp_path):
    registry = ToolRegistry(tmp_path, {"home": str(tmp_path), "mode": "build"})
    capture = registry.logs.begin("lookup")
    raw = "preview 港港港\n".encode() + b"." * 6000 + "\nfinal 港港".encode()
    capture.append("stderr", raw)
    capture.finish({"cancelled": False, "timed_out": False, "exit_code": 0})
    args = {"id": capture.id, "stream": "stderr", "query": "港港"}

    def lookup(**extra):
        return asyncio.run(
            registry.execute({"id": "read", "name": "output", "arguments": {**args, **extra}})
        )

    plain = json.loads(lookup()["output"])
    assert "matches" not in plain and "preview" in plain["text"] and "final" not in plain["text"]
    first = lookup(max_matches=2)
    assert first["status"] == "success" and first["truncated"]
    page = json.loads(first["output"])
    assert page["query_found"] and page["mode"] == "matches" and "text" not in page
    assert [hit["match_offset"] for hit in page["matches"]] == [8, 11]
    assert page["next_match_offset"] == raw.rindex(args["query"].encode())
    second = lookup(max_matches=2, offset=page["next_match_offset"])
    assert not second["truncated"]
    tail = json.loads(second["output"])
    assert tail["next_match_offset"] is None and tail["matches"][0]["text"] == "final 港港"
    for match in page["matches"] + tail["matches"]:
        assert not match["utf8_lossy"]
        assert raw[match["offset"] : match["end_offset"]] == match["text"].encode()
    for bad in ({"query": None, "max_matches": 2}, {"max_matches": 0}, {"max_matches": 5}):
        assert lookup(**bad)["error"]["code"] == "invalid_arguments"
    registry.policy.denied_tools = {"output"}
    assert lookup(max_matches=2)["error"]["code"] == "policy_denied"


def test_log_matches_preserve_wire_budget_and_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(command_logs, "STREAM_LIMIT", 1024)
    logs = LogStore(tmp_path, tmp_path)
    capture = logs.begin("bounded")
    raw = (b"\x00" * 60 + b"TAG" + b"\xff" + b"\x00" * 70 + b"\n") * 10 + b"unretained"
    capture.append("stdout", raw)
    capture.finish({"cancelled": False, "timed_out": False, "exit_code": 0})
    cursor, offsets = 0, []
    while cursor is not None:
        page = logs.read(capture.id, query="TAG", offset=cursor, max_matches=4, max_bytes=550)
        assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()) <= 550
        assert page["query_found"] and not page["capture_complete"]
        assert page["stored_bytes"] == 1024 and page["observed_bytes"] == len(raw)
        for match in page["matches"]:
            offsets.append(match["match_offset"])
            data = raw[match["offset"] : match["end_offset"]]
            assert match["text"] == data.decode(errors="replace")
            assert match["utf8_lossy"] == (data != match["text"].encode())
        cursor = page["next_match_offset"]
        assert cursor is None or cursor > offsets[-1]
    assert offsets == [m.start() for m in re.finditer(b"TAG", raw[:1024])]
    assert logs.read(capture.id, query="TAG", max_matches=1)["matches"][0]["utf8_lossy"]
    missing = logs.read(capture.id, query="unretained", max_matches=2)
    assert missing["matches"] == [] and missing["next_match_offset"] is None
    assert not missing["query_found"] and not missing["capture_complete"]
    with pytest.raises(GearFifthError, match="budget"):
        logs.read(capture.id, query="TAG", max_matches=1, max_bytes=20)
    (logs.path(capture.id) / "stdout").write_bytes(b"altered")
    with pytest.raises(GearFifthError, match="integrity"):
        logs.read(capture.id, query="TAG", max_matches=2)


@pytest.mark.parametrize("options", [{}, {"max_matches": 2}])
def test_log_capture_counts_distinguish_unverified_and_lost_bytes(tmp_path, monkeypatch, options):
    monkeypatch.setattr(command_logs, "STREAM_LIMIT", 8)
    logs = LogStore(tmp_path, tmp_path)
    capture = logs.begin("progress")
    try:
        capture.append("stdout", b"first")
        capture.publish()
        live = logs.read(capture.id, query="tail", **options)
        assert live["stored_bytes"] == live["observed_bytes"] == 5
        assert not live["capture_complete"] and not live["query_found"]

        capture.append("stdout", b"---tail")
        capture.finish({"cancelled": False, "timed_out": False, "exit_code": 0})
        limited = logs.read(capture.id, query="tail", **options)
        assert (limited["stored_bytes"], limited["observed_bytes"]) == (8, 12)
        assert not limited["capture_complete"] and not limited["query_found"]

        drained = logs.read(capture.id, stream="stderr", query="tail", **options)
        assert drained["stored_bytes"] == drained["observed_bytes"] == 0
        assert drained["capture_complete"] and not drained["query_found"]
    finally:
        capture.finish()


def test_log_matches_read_the_original_stream_once(tmp_path, monkeypatch):
    store = LogStore(tmp_path, tmp_path)
    capture = store.begin("full")
    block = b"begin\n" + b"x" * (command_logs.STREAM_LIMIT - 10) + b"end\n"
    capture.append("stdout", block)
    capture.finish({"cancelled": False, "timed_out": False, "exit_code": 0})
    original = command_logs.open_private
    opens = []

    def count_stream(path, *args, **kwargs):
        if path.name == "stdout":
            opens.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(command_logs, "open_private", count_stream)
    for options in ({}, {"max_matches": 4}):
        page = store.read(capture.id, query="end", **options)
        assert page["query_found"] and page["stored_bytes"] == command_logs.STREAM_LIMIT
        assert len(opens) == 1
        opens.clear()


def test_background_lifecycle_and_tdd_exclusion(tmp_path):
    registry = ToolRegistry(tmp_path, {"home": str(tmp_path), "mode": "build"})

    async def scenario():
        with registry.tdd_lease():
            result = await registry.execute(
                {"id": "a", "name": "background", "arguments": {"command": "echo must-not-run"}},
                {"mode": "build", "approved": True},
            )
            assert result["status"] == "failed"
        result = await registry.execute(
            {
                "id": "b",
                "name": "background",
                "arguments": {
                    "command": "echo begun; echo marker >> count; sleep 20",
                    "timeout_ms": 30000,
                },
            },
            {"mode": "build", "approved": True},
        )
        assert result["status"] == "success", result
        identifier = json.loads(result["output"])["id"]
        try:
            with pytest.raises(GearFifthError):
                with registry.tdd_lease():
                    pass
            with pytest.raises(GearFifthError):
                registry.jobs.forget(identifier)
            deadline = time.monotonic() + 5
            while not (tmp_path / "count").exists() and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            registry.jobs.stop(identifier)
            while registry.jobs.get(identifier)["active"] and time.monotonic() < deadline:
                await asyncio.sleep(0.02)
            info = registry.jobs.get(identifier)
            assert info["state"] == "cancelled", info
            page = registry.jobs.read_output(identifier)
            assert "begun" in page["text"]
            assert (tmp_path / "count").read_text() == "marker\n"
            with registry.tdd_lease():
                pass
            registry.jobs.forget(identifier)
        finally:
            if registry.jobs.path(identifier).exists():
                registry.jobs.stop(identifier)

    asyncio.run(scenario())


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
def test_seatbelt_write_scope_and_protected_paths(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external = tmp_path / "external"
    external.write_text("safe")
    (workspace / ".env").write_text("secret")

    executor = Executor(
        workspace,
        {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": False},
    )
    readonly = Executor(
        workspace, {"kind": "os", "backend": "seatbelt", "fs": "read_only", "network": False}
    )

    async def scenario():
        await executor.probe()

        async def execute(code):
            return await executor.run(
                executor.prepare_command(command(workspace, code)),
                {"timeout_ms": 3000, "max_output_bytes": 4096},
            )

        assert (await execute("echo allowed > inside"))["exit_code"] == 0
        assert (await execute(f"echo bad > '{external}'"))["exit_code"] != 0
        assert (await execute("cat .env"))["exit_code"] != 0
        assert external.read_text() == "safe"
        outcome = await readonly.run(
            readonly.prepare_command(command(workspace, "echo no > denied")),
            {"timeout_ms": 3000, "max_output_bytes": 4096},
        )
        assert outcome["exit_code"] != 0

    try:
        asyncio.run(scenario())
    finally:
        executor.close()
        readonly.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
def test_seatbelt_refuses_shell_histories_and_credential_stores(tmp_path, monkeypatch):
    home = tmp_path / "home"
    names = (
        ".zsh_history",
        ".psql_history",
        ".zsh_sessions/A1.history",
        "app/credentials.json",
        "Library/Keychains/login.keychain-db",
        ".pgpass",
        ".azure/msal_token_cache.json",
        ".vault-token",
        ".terraform.d/credentials.tfrc.json",
        ".config/rclone/rclone.conf",
        ".s3cfg",
        ".boto",
        ".my.cnf",
        ".local/share/keyrings/login.keyring",
        ".ssh/config",
    )
    for name in (*names, "notes.txt", "Library/Notes.txt"):
        (home / name).parent.mkdir(parents=True, exist_ok=True)
        (home / name).write_text("private value\n")
    # The kernel checks the names stored on disk, so an equivalent spelling that a
    # case-insensitive volume accepts (long s for s) is refused as well.
    if (home / ".ssh/CONFIG").exists():
        names += (".\u017f\u017fh/config",)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    executor = Executor(
        home, {"kind": "os", "backend": "seatbelt", "fs": "read_only", "network": False}
    )

    async def scenario():
        await executor.probe()

        async def read(name):
            return await executor.run(
                executor.prepare_command(command(home, f"cat '{name}'")),
                {"timeout_ms": 3000, "max_output_bytes": 4096},
            )

        for name in names:
            assert (await read(name))["exit_code"] != 0, name
        for name in ("notes.txt", "Library/Notes.txt"):
            assert (await read(name))["stdout"] == "private value\n", name

    try:
        asyncio.run(scenario())
    finally:
        executor.close()


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
@pytest.mark.skipif(
    not any(Path(prefix, "etc/openssl@3").is_dir() for prefix in ("/opt/homebrew", "/usr/local")),
    reason="Needs a Homebrew OpenSSL that reads its configuration at startup",
)
def test_seatbelt_lets_homebrew_openssl_tools_read_their_configuration(tmp_path):
    # Homebrew's Node and Python read openssl.cnf at startup; without it no JavaScript
    # or TypeScript test can run inside the folder's sandbox.
    node = shutil.which("node", path="/opt/homebrew/bin:/usr/local/bin")
    if node is None:
        pytest.skip("Homebrew Node is not installed")
    executor = Executor(
        tmp_path,
        {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": False},
    )

    async def scenario():
        return await executor.run(
            executor.prepare_command(command(tmp_path, f"{node} -e 'console.log(6 * 7)'")),
            {"timeout_ms": 10000, "max_output_bytes": 4096},
        )

    try:
        outcome = asyncio.run(scenario())
    finally:
        executor.close()
    assert outcome["exit_code"] == 0, outcome["stderr"]
    assert outcome["stdout"].strip() == "42"


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
def test_seatbelt_resolves_localhost_without_opening_name_lookups(tmp_path):
    # Test runners such as Vite look up localhost; network access stays off.
    node = shutil.which("node", path="/opt/homebrew/bin:/usr/local/bin")
    if node is None:
        pytest.skip("Homebrew Node is not installed")
    workspace = tmp_path.resolve()

    async def lookup(host):
        executor = Executor(
            workspace,
            {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": False},
        )
        script = f"require('dns').lookup('{host}', (e, a) => console.log(e ? e.code : 'found'))"
        try:
            return await executor.run(
                executor.prepare_command(command(workspace, f'{node} -e "{script}"')),
                {"timeout_ms": 10000, "max_output_bytes": 4096},
            )
        finally:
            executor.close()

    assert asyncio.run(lookup("localhost"))["stdout"].strip() == "found"
    assert asyncio.run(lookup("example.com"))["stdout"].strip() == "ENOTFOUND"


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
def test_only_a_strictly_narrower_read_only_context_passes_policy(tmp_path):
    from gearfifth.policy import fingerprint
    from gearfifth.tools.specs import BUILTINS

    enforcement = {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": False}
    registry = ToolRegistry(tmp_path, {"enforcement": enforcement, "mode": "build"})
    call = {"id": "c1", "name": "shell", "arguments": {"command": "ls"}}

    async def prepare():
        return await registry.prepare(call)

    try:
        action = asyncio.run(prepare())
        explored = registry.read_only(action)
        registry.policy.check(explored, BUILTINS["shell"])
        wider = {
            **explored,
            "exec": {
                **explored["exec"],
                "enforcement": {**explored["exec"]["enforcement"], "network": True},
            },
        }
        wider["fingerprint"] = fingerprint(wider)
        with pytest.raises(GearFifthError, match="does not match"):
            registry.policy.check(wider, BUILTINS["shell"])
        unmarked = {key: value for key, value in explored.items() if key != "read_only"}
        with pytest.raises(GearFifthError, match="does not match"):
            registry.policy.check(unmarked, BUILTINS["shell"])
    finally:
        asyncio.run(registry.close())


def test_parent_exit_does_not_wait_for_background_pipe_holders(tmp_path):
    start = time.monotonic()
    outcome = asyncio.run(
        run(command(tmp_path, "sleep 30 &"), {"timeout_ms": 2000, "max_output_bytes": 1024})
    )
    assert time.monotonic() - start < 1
    assert outcome["exit_code"] == 0 and not outcome["timed_out"]


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
def test_sandbox_scratch_cleanup(tmp_path):
    executor = Executor(
        tmp_path, {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": False}
    )
    root = executor.sandbox.scratch_root
    assert root.is_dir()
    executor.close()
    assert not root.exists()


def test_log_capacity_bounds_active_captures_and_private_ancestors(tmp_path, monkeypatch):
    monkeypatch.setattr("gearfifth.execution.logs.RETAINED_LOGS", 2)
    store = LogStore(tmp_path, tmp_path)
    first, second = store.begin("a"), store.begin("b")
    try:
        with pytest.raises(GearFifthError, match="All command log slots"):
            store.begin("c")
        assert len(list(store.root.glob("cmd-*"))) == 2
        assert store.root.parent.stat().st_mode & 0o077 == 0
        first.finish({"cancelled": False, "timed_out": False, "exit_code": 0})
        third = store.begin("c")
        third.finish()
        assert len(list(store.root.glob("cmd-*"))) == 2
    finally:
        first.finish()
        second.finish()


def test_corrupt_log_metadata_fails_as_structured_error(tmp_path):
    store = LogStore(tmp_path, tmp_path)
    capture = store.begin("c")
    capture.finish()
    metadata = store.path(capture.id) / "meta.json"
    packet = json.loads(metadata.read_text())
    packet["stdout"] = {"bytes": 0}
    metadata.write_text(json.dumps(packet))
    with pytest.raises(GearFifthError, match="integrity"):
        store.read(capture.id)


@contextlib.contextmanager
def log_lock_held(store, seconds=None):
    """Hold the lock that all of a workspace's command logs share, from another
    thread, as another command or a job's supervisor does while it opens or closes
    its log; for ``seconds``, or until the block ends."""
    taken, release = threading.Event(), threading.Event()

    def hold():
        with lock_file(store.root / "lock"):
            taken.set()
            release.wait(seconds)

    holder = threading.Thread(target=hold)
    holder.start()
    try:
        assert taken.wait(10)
        yield release
    finally:
        release.set()
        holder.join()


def shell_call(registry, code, call_id="c"):
    return asyncio.run(
        registry.execute(
            {"id": call_id, "name": "shell", "arguments": {"command": code}},
            {"mode": "build", "approved": True},
        )
    )


def test_a_command_opens_its_log_while_another_command_holds_the_log_lock(tmp_path):
    registry = ToolRegistry(tmp_path, {"home": str(tmp_path), "mode": "build"})
    # Another command holds the lock for a moment, as it does to open or close its log.
    with log_lock_held(registry.logs, seconds=0.2):
        result = shell_call(registry, "echo kept")
    assert result["status"] == "success" and "kept" in result["output"]
    assert "command log unavailable" not in result["output"]
    (log,) = registry.logs.list()
    assert log["termination"] == "exited"
    assert registry.logs.read(log["id"])["text"] == "kept\n"
    # A holder that keeps the lock delays a command by the bounded wait only: the
    # command runs and says that its log is missing.
    with log_lock_held(registry.logs):
        began = time.monotonic()
        result = shell_call(registry, "echo ran", "d")
        waited = time.monotonic() - began
    assert result["status"] == "success" and "ran" in result["output"]
    assert "command log unavailable" in result["output"]
    assert command_logs.LOCK_WAIT <= waited < command_logs.LOCK_WAIT + 5


def test_a_command_closes_its_log_while_another_command_holds_the_log_lock(tmp_path):
    registry = ToolRegistry(tmp_path, {"home": str(tmp_path), "mode": "build"})
    go, held, ended = tmp_path / "go", threading.Event(), threading.Event()

    def hold_while_the_command_ends():
        try:
            deadline = time.monotonic() + 10
            while not list(registry.logs.root.glob("cmd-*")) and time.monotonic() < deadline:
                time.sleep(0.005)
            # The command's log folder appears while it still holds the lock to open it.
            with lock_file(registry.logs.root / "lock", timeout=5):
                held.set()
                go.touch()
                ended.wait(10)
        finally:
            go.touch()

    holder = threading.Thread(target=hold_while_the_command_ends)
    holder.start()
    try:
        result = shell_call(registry, "while [ ! -e go ]; do sleep 0.02; done; echo ended")
    finally:
        ended.set()
        holder.join()
    assert held.is_set(), "the lock was not held while the command ended"
    assert result["status"] == "success" and "ended" in result["output"]
    assert "command log unavailable" not in result["output"]
    (log,) = registry.logs.list()
    assert log["termination"] == "exited" and log["stdout"]["eof"]
    assert registry.logs.read(log["id"])["text"] == "ended\n"


def own_environment_fixture(tmp_path):
    """A stand-in for Gear Fifth's virtual environment, with its own python3."""
    own = tmp_path / "gearfifth/.venv"
    (own / "bin").mkdir(parents=True)
    stub = own / "bin/python3"
    stub.write_text("#!/bin/sh\nexit 0\n")
    stub.chmod(0o755)
    return own


def test_commands_leave_out_gear_fifths_own_environment(tmp_path):
    own = own_environment_fixture(tmp_path)
    project = tmp_path / "project"
    project.mkdir()
    env = {
        "PATH": f"{own}/bin:/usr/local/bin:{own}/bin/:/usr/bin:/bin",
        "VIRTUAL_ENV": str(own),
        "HOME": "/home/example",
    }
    result = without_own_environment(env, project, own)
    assert result == {"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": "/home/example"}
    assert env["VIRTUAL_ENV"] == str(own), "the caller's mapping is not changed"
    only_own = without_own_environment({"PATH": f"{own}/bin"}, project, own)
    assert only_own == {"PATH": "/usr/bin:/bin"}
    other = {"PATH": "/opt/project-env/bin:/usr/bin", "VIRTUAL_ENV": "/opt/project-env"}
    assert without_own_environment(other, project, own) == other


@pytest.mark.parametrize(
    ("folder", "kept"),
    [
        ("gearfifth", True),  # the checkout that holds the environment
        ("gearfifth/src", True),  # a folder in the checkout
        ("gearfifth/.venv", True),
        (".", False),  # the folder that holds the checkout is outside it
        ("/", False),
        ("gearfifth-notes", False),  # a sibling whose name starts the same
    ],
)
def test_only_gear_fifths_checkout_and_its_folders_keep_its_environment(tmp_path, folder, kept):
    own = own_environment_fixture(tmp_path)
    workspace = tmp_path / folder
    workspace.mkdir(parents=True, exist_ok=True)
    env = {"PATH": f"{own}/bin:/usr/bin:/bin", "VIRTUAL_ENV": str(own)}
    expected = env if kept else {"PATH": "/usr/bin:/bin"}
    assert without_own_environment(env, workspace, own) == expected


@pytest.mark.parametrize(
    ("prefix", "package", "found"),
    [
        ("checkout/.venv", "checkout/src/gearfifth", True),
        # Gear Fifth installed into a project's environment kept outside the
        # project, as Poetry and pipenv do: the project's commands need it.
        ("envs/project", "envs/project/lib/python3.12/site-packages/gearfifth", False),
        ("envs/project", "checkout/src/gearfifth", False),
    ],
)
def test_only_the_checkouts_own_environment_is_left_out(
    tmp_path, monkeypatch, prefix, package, found
):
    tmp_path = Path(os.path.realpath(tmp_path))
    monkeypatch.setattr(sys, "prefix", str(tmp_path / prefix))
    monkeypatch.setattr(sys, "base_prefix", "/usr/local")
    monkeypatch.setattr(execution, "__file__", str(tmp_path / package / "execution/__init__.py"))
    assert execution.own_environment() == (tmp_path / prefix if found else None)
    work = tmp_path / "work"
    work.mkdir()
    env = {"PATH": f"{tmp_path / prefix}/bin:/usr/bin:/bin", "VIRTUAL_ENV": str(tmp_path / prefix)}
    assert (without_own_environment(env, work) == env) is not found
    monkeypatch.setattr(sys, "base_prefix", sys.prefix)
    assert execution.own_environment() is None


@pytest.mark.parametrize("kind", ["uv tool install", "uvx"])
def test_an_environment_that_uv_made_for_gear_fifth_is_left_out(tmp_path, monkeypatch, kind):
    tmp_path = Path(os.path.realpath(tmp_path))
    if kind == "uvx":
        prefix = tmp_path / "cache/archive-v0/x1"
        marker = tmp_path / "cache/CACHEDIR.TAG"
    else:
        prefix, marker = tmp_path / "tools/gearfifth", tmp_path / "tools/gearfifth/uv-receipt.toml"
    (prefix / "bin").mkdir(parents=True)
    marker.write_text("written by uv\n")
    package = prefix / "lib/python3.13/site-packages/gearfifth"
    monkeypatch.setattr(sys, "prefix", str(prefix))
    monkeypatch.setattr(sys, "base_prefix", "/usr/local")
    monkeypatch.setattr(execution, "__file__", str(package / "execution/__init__.py"))
    assert execution.own_environment() == prefix
    work = tmp_path / "work"
    work.mkdir()
    # uvx and uv tool run put the environment first on PATH.
    env = {"PATH": f"{prefix}/bin:/usr/bin:/bin"}
    assert without_own_environment(env, work) == {"PATH": "/usr/bin:/bin"}
    # Without uv's marker it is another environment, such as a project's own.
    marker.unlink()
    assert execution.own_environment() is None


@pytest.mark.parametrize("inside", [False, True])
def test_executor_runs_commands_without_gear_fifths_python_outside_its_checkout(
    tmp_path, monkeypatch, inside
):
    own = own_environment_fixture(tmp_path)
    monkeypatch.setattr(execution, "own_environment", lambda: own)
    workspace = own.parent if inside else tmp_path / "project"
    workspace.mkdir(exist_ok=True)
    executor = Executor(workspace)
    prepared = executor.prepare_command(
        {
            "program": "/bin/sh",
            "args": ["-c", "command -v python3 || echo no-python3"],
            "cwd": str(workspace),
            "env": {"PATH": f"{own}/bin:/usr/bin:/bin", "VIRTUAL_ENV": str(own)},
        }
    )
    result = asyncio.run(executor.run(prepared, {"timeout_ms": 5000, "max_output_bytes": 4096}))
    assert (result["stdout"].strip() == f"{own}/bin/python3") is inside, result
    assert ("VIRTUAL_ENV" in prepared["env"]) is inside


def test_sandbox_isolation_keeps_scoped_isolation_and_has_the_network_on(monkeypatch):
    sandbox = {"kind": "os", "backend": "seatbelt", "fs": "read_only", "network": False}
    # The session's own sandbox, from --sandbox or [isolation], is kept as it is.
    assert execution.sandbox_isolation(sandbox) == sandbox
    assert execution.sandbox_isolation({**sandbox, "network": True}) == {
        **sandbox,
        "network": True,
    }
    monkeypatch.setattr(execution, "default_backend", lambda: "bubblewrap")
    assert execution.sandbox_isolation({"kind": "host"}) == {
        "kind": "os",
        "backend": "bubblewrap",
        "fs": "workspace_write",
        "network": True,
    }
    monkeypatch.setattr(execution, "default_backend", lambda: None)
    with pytest.raises(GearFifthError, match="no supported sandbox") as raised:
        execution.sandbox_isolation({"kind": "host"})
    assert raised.value.code == "isolation_unavailable"


def test_adopt_takes_the_other_isolation_once_and_only_for_its_workspace(tmp_path):
    class Sandbox:
        closed = False

        def close(self):
            self.closed = True

    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    executor = Executor(first)
    other = Executor(second)
    other.enforcement, other.sandbox = {"kind": "os", "fs": "read_only"}, Sandbox()
    with pytest.raises(GearFifthError, match="another workspace"):
        executor.adopt(other)
    assert executor.enforcement == {"kind": "host"} and executor.sandbox is None
    replacement, old = Executor(first), Sandbox()
    replacement.enforcement, replacement.sandbox = other.enforcement, other.sandbox
    executor.sandbox = old
    executor.adopt(replacement)
    assert executor.enforcement == other.enforcement and executor.sandbox is other.sandbox
    assert old.closed and replacement.sandbox is None
    replacement.close()  # Used up: closing it leaves the adopted sandbox open.
    assert not executor.sandbox.closed


DONE = {"cancelled": False, "timed_out": False, "exit_code": 0, "capture_complete": True}


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def test_a_half_made_or_damaged_log_folder_does_not_break_the_listing(tmp_path, monkeypatch):
    store = LogStore(tmp_path, tmp_path)
    kept = store.begin("kept")
    kept.append("stdout", b"kept\n")
    kept.finish(DONE)
    real = command_logs.save_json

    def full_disk(path, data):
        raise OSError(28, "No space left on device")

    # The first save of a new log's metadata fails, as on a full disk.
    monkeypatch.setattr(command_logs, "save_json", full_disk)
    with pytest.raises(OSError):
        store.begin("full")
    monkeypatch.setattr(command_logs, "save_json", real)
    assert [path.name for path in store.root.glob("cmd-*")] == [kept.id]
    # Folders that another program damaged or that a killed Gear Fifth left half made.
    damaged = store.begin("damaged")
    damaged.finish(DONE)
    (store.path(damaged.id) / "meta.json").write_text("{not json")
    half = store.root / "cmd-000000000000"
    half.mkdir(mode=0o700)
    (half / "lease").touch(mode=0o600)
    assert [entry["id"] for entry in store.list()] == [kept.id]
    with pytest.raises(GearFifthError):
        store.read(damaged.id)


def test_the_log_listing_shows_only_saved_logs_whose_recorder_has_finished(tmp_path):
    store = LogStore(tmp_path, tmp_path)
    finished = store.begin("finished")
    finished.finish(DONE)
    active = store.begin("active")
    active.append("stdout", b"so far\n")
    active.publish()  # a background job's supervisor saves its output as it runs
    assert [entry["id"] for entry in store.list()] == [finished.id]
    assert store.read(active.id)["text"] == "so far\n"  # still readable by its ID
    # A Gear Fifth stopped abruptly: its files close with nothing saved.
    abandoned = store.begin("abandoned")
    abandoned.append("stdout", b"printed\n")
    for stream in abandoned.streams.values():
        stream.close()
    abandoned.lease.__exit__(None, None, None)
    assert {entry["id"] for entry in store.list()} == {finished.id}
    active.finish(DONE)
    assert {entry["id"] for entry in store.list()} == {finished.id, active.id}


def test_a_log_read_holds_the_log_so_a_prune_cannot_remove_it(tmp_path, monkeypatch):
    store, other = LogStore(tmp_path, tmp_path), LogStore(tmp_path, tmp_path)
    capture = store.begin("read")
    capture.append("stdout", b"page\n")
    capture.finish(DONE)
    monkeypatch.setattr(command_logs, "RETAINED_LOGS", 0)  # every finished log may go
    real = command_logs.load_json
    pruned = []

    def prune_during_read(path, *args):
        value = real(path, *args)
        if path.name == "meta.json" and not pruned:
            pruned.append(True)
            other.prune()  # another command closes its log and prunes
        return value

    monkeypatch.setattr(command_logs, "load_json", prune_during_read)
    page = store.read(capture.id)
    assert pruned and page["text"] == "page\n"
    monkeypatch.setattr(command_logs, "load_json", real)
    other.prune()
    with pytest.raises(GearFifthError, match="unavailable or expired"):
        store.read(capture.id)


def test_a_second_cancellation_still_stops_what_the_command_left_running(tmp_path):
    # perl leaves the command's process group and keeps its inherited descriptors.
    if shutil.which("perl") is None:
        pytest.skip("perl is needed to start a process outside the command's group")
    pids = tmp_path / "pids.txt"
    code = f"perl -e 'setpgrp(0,0); sleep 60' & echo $! > {pids}; sleep 60"

    async def scenario():
        task = asyncio.create_task(
            run(command(tmp_path, code), {"timeout_ms": 60000, "max_output_bytes": 4096})
        )
        while not pids.exists() or not pids.read_text().strip():
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.5)  # perl has left the group
        task.cancel()
        await asyncio.sleep(0.1)  # the stop has begun
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    started = time.monotonic()
    asyncio.run(scenario())
    pid = int(pids.read_text())
    try:
        deadline = time.monotonic() + 1
        while alive(pid) and time.monotonic() < deadline:
            time.sleep(0.02)
        assert not alive(pid), "the process the command left running was not stopped"
        assert time.monotonic() - started < 10
    finally:
        if alive(pid):
            os.kill(pid, 9)


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
def test_each_sandboxed_command_and_job_has_its_own_temporary_folder(tmp_path):
    workspace, home = tmp_path / "project", tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    gate = workspace / "gate"
    gate.write_text("")
    registry = ToolRegistry(
        workspace,
        {
            "home": str(home),
            "mode": "build",
            "enforcement": {
                "kind": "os",
                "backend": "seatbelt",
                "fs": "workspace_write",
                "network": False,
            },
        },
    )
    root = registry.executor.sandbox.scratch_root
    try:
        # Some tools leave read-only folders behind, such as Go's module cache.
        first = shell_call(
            registry,
            'echo "$TMPDIR"; echo left > "$TMPDIR/note"; mkdir -p "$TMPDIR/ro/sub";'
            ' touch "$TMPDIR/ro/sub/file"; chmod 500 "$TMPDIR/ro/sub" "$TMPDIR/ro"',
            "a",
        )
        folder = Path(first["output"].splitlines()[0])
        second = shell_call(
            registry, f'echo "$TMPDIR"; cat "$TMPDIR/note"; ls "$TMPDIR"; ls {folder}', "b"
        )
        other = Path(second["output"].splitlines()[0])
        assert folder != other and folder.parent == root == other.parent
        assert "left" not in second["output"]
        assert not folder.exists() and not other.exists()  # each went with its command
        result = asyncio.run(
            registry.execute(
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
        )
        assert result["status"] == "success", result
        job = json.loads(result["output"])["id"]
        deadline = time.monotonic() + 10
        while not (text := registry.jobs.read_output(job)["text"]) and time.monotonic() < deadline:
            time.sleep(0.05)
        job_folder = Path(text.splitlines()[0])
        assert job_folder.parent == root and job_folder.is_dir()
        assert job_folder not in (folder, other)
        gate.write_text("go")
        while registry.jobs.get(job)["active"] and time.monotonic() < deadline:
            time.sleep(0.05)
        assert registry.jobs.get(job)["state"] == "exited"
        assert not job_folder.exists() and root.is_dir()
    finally:
        gate.write_text("go")
        registry.executor.close()
    assert not root.exists()


LEFT_OUT = {
    fcntl: (
        "F_ADD_SEALS",
        "F_GET_SEALS",
        "F_SEAL_SEAL",
        "F_SEAL_SHRINK",
        "F_SEAL_GROW",
        "F_SEAL_WRITE",
    ),
    os: ("MFD_CLOEXEC", "MFD_ALLOW_SEALING", "O_PATH"),
}


def without_linux_constants(monkeypatch):
    """Take away what a Python built against older C headers leaves out."""
    for module, names in LEFT_OUT.items():
        for name in names:
            monkeypatch.delattr(module, name, raising=False)


def test_the_linux_sandbox_takes_left_out_constants_from_the_kernel_headers(monkeypatch):
    without_linux_constants(monkeypatch)
    monkeypatch.setattr(bubblewrap.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(os, "memfd_create", lambda name, flags: -1, raising=False)
    interface = bubblewrap.linux_interface()
    assert interface.add_seals == 1033 and interface.get_seals == 1034
    assert interface.seals == 0xF and interface.memfd_flags == 0x3
    assert interface.o_path == 0o10000000
    assert interface.sources["F_ADD_SEALS"] == interface.sources["O_PATH"] == "kernel number"


@pytest.mark.parametrize("missing", ["O_PATH", "memfd_create"])
def test_the_linux_sandbox_refuses_plainly_without_what_it_cannot_replace(monkeypatch, missing):
    without_linux_constants(monkeypatch)
    if missing == "O_PATH":
        # Elsewhere than the generic machines the kernel numbers O_PATH otherwise.
        monkeypatch.setattr(bubblewrap.platform, "machine", lambda: "sparc64")
        monkeypatch.setattr(os, "memfd_create", lambda name, flags: -1, raising=False)
    else:
        monkeypatch.delattr(os, "memfd_create", raising=False)
        monkeypatch.setattr(bubblewrap, "_libc_memfd_create", lambda: None)
    with pytest.raises(GearFifthError) as raised:
        bubblewrap.linux_interface()
    assert raised.value.code == "isolation_unavailable"
    assert "The Linux sandbox cannot run on this Python" in raised.value.message
    assert missing in raised.value.message and "uv tool install --reinstall" in raised.value.message


def test_the_arguments_for_bubblewrap_stay_sealed_with_the_kernel_numbers(monkeypatch):
    without_linux_constants(monkeypatch)
    monkeypatch.delattr(os, "memfd_create", raising=False)  # the C library's, if any
    if sys.platform != "linux":
        # No memory files here, in Python or the C library: a plain refusal.
        with pytest.raises(GearFifthError, match="cannot run on this Python"):
            bubblewrap.linux_interface()
        return
    interface = bubblewrap.linux_interface()
    fd = bubblewrap.sealed_arguments(b"--ro-bind\0/usr\0/usr\0", interface)
    try:
        assert os.read(fd, 100) == b"--ro-bind\0/usr\0/usr\0"
        with pytest.raises(PermissionError):
            os.write(fd, b"--bind\0/\0/\0")
        with pytest.raises(PermissionError):
            os.ftruncate(fd, 0)
    finally:
        os.close(fd)


def test_a_memory_file_that_cannot_be_sealed_refuses_the_sandbox(tmp_path, monkeypatch):
    without_linux_constants(monkeypatch)
    opened = []

    def ordinary_file(name, flags):  # no memory file: sealing it fails
        opened.append(os.open(tmp_path / name, os.O_RDWR | os.O_CREAT, 0o600))
        return opened[-1]

    monkeypatch.setattr(bubblewrap.platform, "machine", lambda: "x86_64")
    monkeypatch.setattr(os, "memfd_create", ordinary_file, raising=False)
    monkeypatch.setattr(bubblewrap, "_means_o_path", lambda flag: True)
    interface = bubblewrap.linux_interface()
    with pytest.raises(GearFifthError, match="cannot seal what it passes to bubblewrap"):
        bubblewrap.sealed_arguments(b"payload", interface)
    with pytest.raises(OSError):
        os.fstat(opened[0])  # closed again


def old_bubblewrap(monkeypatch, says=b"bubblewrap 0.9.0\n"):
    """This machine as a Linux with a root-owned /usr/bin/bwrap that says ``says`` when
    asked its version, as Ubuntu 24.04's bubblewrap 0.9.0 does."""

    class RootOwnedBinary(type(Path())):
        def stat(self, **options):
            return os.stat_result((0o100755, 0, 0, 1, 0, 0, 0, 0, 0, 0))

    def version(command, **options):
        return subprocess.CompletedProcess(command, 0, says, b"")

    monkeypatch.setattr(bubblewrap, "sys", type("Linux", (), {"platform": "linux"}))
    monkeypatch.setattr(bubblewrap, "Path", RootOwnedBinary)
    monkeypatch.setattr(bubblewrap.subprocess, "run", version)


@pytest.mark.parametrize("says", [b"bubblewrap 0.9.0\n", b"bwrap, unknown version\n"])
def test_a_bubblewrap_too_old_is_one_line_with_what_is_there_and_how_to_get_one(monkeypatch, says):
    """What a person on Ubuntu 24.04, which ships bubblewrap 0.9.0, reads wherever the
    sandbox is needed: for Auto, --sandbox, or a hook in TDD."""
    old_bubblewrap(monkeypatch, says)
    with pytest.raises(GearFifthError) as raised:
        bubblewrap._binary()
    message = raised.value.message
    assert raised.value.code == "isolation_unavailable"
    assert "\n" not in message
    assert ("bubblewrap 0.9.0 is installed" in message) == (says == b"bubblewrap 0.9.0\n")
    assert "the Linux sandbox needs bubblewrap 0.12.0 or newer at /usr/bin/bwrap" in message
    assert "https://github.com/containers/bubblewrap/releases" in message, message


# --------------------------------------- certificate bundles with the network on


def tree(root, files=(), folders=(), links=()):
    """A file system below ``root``: empty files, folders, and (link, target) pairs."""
    for name in files:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("public\n")
    for name in folders:
        (root / name).mkdir(parents=True, exist_ok=True)
    for name, target in links:
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).symlink_to(target)
    return root.resolve()


PYTHON_ORG = "Library/Frameworks/Python.framework/Versions/3.14"
CERTIFI = "lib/python3.14/site-packages/certifi/cacert.pem"


def test_the_macos_trust_stores_are_the_public_bundles_and_what_their_links_name(tmp_path):
    from gearfifth.execution.seatbelt import trust_stores

    root = tree(
        tmp_path / "root",
        files=(
            "private/etc/ssl/cert.pem",
            "private/etc/ssl/openssl.cnf",
            "opt/homebrew/etc/ca-certificates/cert.pem",
            "opt/homebrew/etc/openssl@3/ct_log_list.cnf",
            "opt/homebrew/etc/gitconfig",
            "usr/local/etc/openssl@3/cert.pem",
            f"{PYTHON_ORG}/{CERTIFI}",
        ),
        folders=("private/etc/ssl/certs", "opt/homebrew/etc/openssl@3/certs"),
        links=(
            ("opt/homebrew/etc/openssl@3/cert.pem", "../ca-certificates/cert.pem"),
            ("opt/homebrew/etc/gnutls/cert.pem", "../ca-certificates/cert.pem"),
            (f"{PYTHON_ORG}/etc/openssl/cert.pem", f"../../{CERTIFI}"),
        ),
    )
    found = {(str(path.relative_to(root)), folder) for path, folder in trust_stores(root)}
    assert found == {
        ("private/etc/ssl/cert.pem", False),
        ("private/etc/ssl/certs", True),
        ("opt/homebrew/etc/ca-certificates/cert.pem", False),
        ("opt/homebrew/etc/openssl@3/cert.pem", False),
        ("opt/homebrew/etc/openssl@3/certs", True),
        ("opt/homebrew/etc/gnutls/cert.pem", False),
        ("usr/local/etc/openssl@3/cert.pem", False),
        (f"{PYTHON_ORG}/etc/openssl/cert.pem", False),
        (f"{PYTHON_ORG}/{CERTIFI}", False),
    }


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
def test_with_the_network_on_the_macos_profile_reads_the_trust_stores_and_nothing_more(tmp_path):
    from gearfifth.execution.seatbelt import Seatbelt

    enforcement = {"kind": "os", "backend": "seatbelt", "fs": "workspace_write"}
    trustd = '(allow mach-lookup (global-name "com.apple.trustd.agent"))'
    for network in (True, False):
        sandbox = Seatbelt(tmp_path, {**enforcement, "network": network})
        try:
            profile, params = sandbox.profile({"PATH": "/usr/bin:/bin"})
        finally:
            sandbox.close()
        stores = {key: path for key, path in params if key.startswith("CA_")}
        assert bool(stores) is network
        assert (trustd in profile) is network and ("certifi" in profile) is network
        if not network:
            continue
        assert Path("/private/etc/ssl/cert.pem") in stores.values()
        assert Path("/private/etc/ssl/certs") in stores.values()
        # Read only, and after the protected names, which close every .pem file.
        protected = profile.index("(deny file-read-data file-write*")
        for key in stores:
            rules = re.findall(rf"^.*\(param \"{key}\"\).*$", profile, re.M)
            assert rules and all(
                rule.startswith("(allow file-read* file-read-data ") for rule in rules
            )
            assert all(profile.index(rule) > protected for rule in rules)
        bundle = profile.index('(regex #"/certifi/cacert[.]pem$")')
        assert bundle > protected and "file-write" not in profile[bundle - 40 : bundle]


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
def test_sandboxed_commands_read_certificate_bundles_only_with_the_network_on(tmp_path):
    workspace = tmp_path / "workspace"
    bundle = workspace / ".venv/lib/python3.13/site-packages/certifi/cacert.pem"
    bundle.parent.mkdir(parents=True)
    bundle.write_text("public\n")
    (workspace / "server.pem").write_text("private\n")
    homebrew = Path("/opt/homebrew/etc/openssl@3/cert.pem")
    codes = {
        "cat /etc/ssl/cert.pem > /dev/null": True,
        f"cat '{bundle}'": True,
        "cat server.pem": False,
        f"printf x >> '{bundle}'": False,
        **({f"cat {homebrew} > /dev/null": True} if homebrew.exists() else {}),
    }
    for network in (True, False):
        executor = Executor(
            workspace,
            {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": network},
        )

        async def scenario():
            await executor.probe()
            ran = {}
            for code in codes:
                outcome = await executor.run(
                    executor.prepare_command(command(workspace, code)),
                    {"timeout_ms": 3000, "max_output_bytes": 4096},
                )
                ran[code] = outcome["exit_code"] == 0
            return ran

        try:
            ran = asyncio.run(scenario())
        finally:
            executor.close()
        assert ran == {code: opens and network for code, opens in codes.items()}, network
    assert bundle.read_text() == "public\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
def test_git_in_the_macos_sandbox_leaves_the_system_configuration_unread(tmp_path):
    """Homebrew's Git reads its system configuration, which the sandbox closes, and
    stops when it cannot; sandboxed commands run Git without it."""
    from gearfifth.execution.seatbelt import Seatbelt

    sandbox = Seatbelt(tmp_path, {"kind": "os", "fs": "workspace_write", "network": True})
    try:
        prepared = sandbox.prepare(command(tmp_path.resolve(), "git status"))
    finally:
        sandbox.close()
    assert prepared["env"]["GIT_CONFIG_NOSYSTEM"] == "1"


def test_with_the_network_on_the_linux_sandbox_shows_each_distributions_certificates(tmp_path):
    root = tree(
        tmp_path / "root",
        files=(
            "etc/ssl/certs/ca-certificates.crt",
            "etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem",
            "etc/pki/tls/private/server.key",
            "etc/ssl/private/server.key",
            "etc/ca-certificates/extracted/tls-ca-bundle.pem",
            "var/lib/ca-certificates/ca-bundle.pem",
        ),
        links=(
            # Alpine and Arch; openSUSE; Fedora and RHEL.
            ("etc/ssl/cert.pem", "certs/ca-certificates.crt"),
            ("etc/ssl/ca-bundle.pem", "../../var/lib/ca-certificates/ca-bundle.pem"),
            ("etc/pki/tls/certs/ca-bundle.crt", "../../ca-trust/extracted/pem/tls-ca-bundle.pem"),
            ("etc/pki/tls/cert.pem", "certs/ca-bundle.crt"),
        ),
    )
    args = bubblewrap.certificate_binds(root)
    assert set(args[0::3]) == {"--ro-bind"}
    shown = dict(zip(args[2::3], args[1::3]))
    assert set(shown) == {
        "/etc/ssl/cert.pem",
        "/etc/ssl/ca-bundle.pem",
        "/etc/pki/tls/cert.pem",
        "/etc/pki/tls/certs",
        "/etc/pki/ca-trust/extracted",
        "/etc/ca-certificates/extracted",
        "/var/lib/ca-certificates",
    }
    # Each is shown as what its link names; private keys beside them stay out.
    assert shown["/etc/ssl/cert.pem"] == str(root / "etc/ssl/certs/ca-certificates.crt")
    assert shown["/etc/pki/tls/cert.pem"] == str(
        root / "etc/pki/ca-trust/extracted/pem/tls-ca-bundle.pem"
    )
    assert not any("private" in place for place in shown)


def test_certifi_bundles_in_the_workspace_are_public_and_other_pem_files_are_not():
    from gearfifth.execution.sandbox import public_bundle

    assert public_bundle((".venv", "lib", "site-packages", "certifi", "cacert.pem"))
    assert not public_bundle((".venv", "lib", "site-packages", "certifi", "other.pem"))
    assert not public_bundle(("keys", "cacert.pem"))
    assert not public_bundle(("certifi", "cacert.pem", "x"))


# ------------------------------------------- package downloads with the network on


def test_with_the_network_on_go_and_cargo_download_into_the_sandbox_cache(tmp_path):
    from gearfifth.execution.sandbox import download_environment

    cache = tmp_path / "cache"
    assert download_environment(cache, network=False) == {}
    assert download_environment(cache, network=True) == {
        # Go's checksum database keeps its state in GOPATH/pkg/sumdb.
        "GOPATH": str(cache / "go"),
        "GOMODCACHE": str(cache / "go/pkg/mod"),
        # Cargo's registry and Git checkouts; its settings and tokens are not read there.
        "CARGO_HOME": str(cache / "cargo"),
    }


def test_the_linux_sandbox_gives_downloads_the_cache_only_with_the_network_on(tmp_path):
    box = object.__new__(bubblewrap.Bubblewrap)
    box.scratch, box.cache, box.home = tmp_path / "scratch", tmp_path / "cache", tmp_path / "home"
    (box.home / "go/pkg/mod").mkdir(parents=True)  # read-only in the sandbox
    box.check = lambda command: None
    for network in (True, False):
        box.enforcement = {"network": network}
        env = box.prepare({"env": {"PATH": "/usr/bin:/bin"}})["env"]
        if network:
            assert env["GOMODCACHE"] == str(box.cache / "go/pkg/mod")
            assert env["GOPATH"] == str(box.cache / "go")
            assert env["CARGO_HOME"] == str(box.cache / "cargo")
        else:
            assert env["GOMODCACHE"] == str(box.home / "go/pkg/mod")
            assert "GOPATH" not in env and "CARGO_HOME" not in env


@pytest.mark.skipif(sys.platform != "darwin", reason="Seatbelt requires macOS")
def test_sandboxed_downloads_land_in_the_cache_and_cargo_settings_stay_closed(
    tmp_path, monkeypatch
):
    home = tmp_path / "home"
    (home / ".cargo").mkdir(parents=True)
    (home / ".cargo/config.toml").write_text("[registry]\ntoken = 'made-up'\n")
    monkeypatch.setenv("HOME", str(home))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    # What go get and cargo fetch write: the checksum database's state, the module
    # cache, and the registry.
    writes = (
        'mkdir -p "$GOPATH/pkg/sumdb/sum.golang.org" "$GOMODCACHE/cache/download" '
        '"$CARGO_HOME/registry/index" && echo x > "$GOPATH/pkg/sumdb/sum.golang.org/latest" '
        '&& echo x > "$CARGO_HOME/registry/index/entry"'
    )
    codes = {writes: True, f"cat '{home}/.cargo/config.toml'": False}
    for network in (True, False):
        executor = Executor(
            workspace,
            {"kind": "os", "backend": "seatbelt", "fs": "workspace_write", "network": network},
        )

        async def scenario():
            await executor.probe()
            ran = {}
            for code in codes:
                outcome = await executor.run(
                    executor.prepare_command(command(workspace, code)),
                    {"timeout_ms": 3000, "max_output_bytes": 4096},
                )
                ran[code] = outcome["exit_code"] == 0
            return ran

        try:
            ran = asyncio.run(scenario())
        finally:
            executor.close()
        assert ran == {code: works and network for code, works in codes.items()}, network
