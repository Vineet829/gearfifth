"""Sessions that failed to be written: they are listed truthfully, the reason is in words,
and a wait the time limit ended leaves its trace in the journal."""

import asyncio
import errno
import json
import os
import subprocess
import sys
import time

import httpx
import pytest

from gearfifth.config import default_config
from gearfifth.core import Agent
from gearfifth.protocol import GearFifthError
from gearfifth.providers.common import RetryPolicy
from gearfifth.providers.openai import OpenAiCompatProvider
from gearfifth.runtime_settings import sessions
from gearfifth.session import Session
from gearfifth.tools import ToolRegistry


def first_line_cut(directory, identifier="20260101T000000Z-0000aaaa", keep=0.5):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    event = {
        "v": 1,
        "session": identifier,
        "seq": 1,
        "ts_ms": 1,
        "kind": {"type": "session_started", "workspace": "/tmp"},
    }
    line = json.dumps(event).encode()
    path = directory / f"{identifier}.jsonl"
    path.write_bytes(line[: int(len(line) * keep)])
    path.chmod(0o600)
    return identifier, path


def gearfifth(home, *args):
    env = {"HOME": str(home), "PATH": os.environ.get("PATH", "/usr/bin:/bin"), "LANG": "C.UTF-8"}
    return subprocess.run(
        [sys.executable, "-m", "gearfifth", *args],
        cwd=home,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        stdin=subprocess.DEVNULL,
    )


@pytest.mark.parametrize("keep", [0, 0.5])
def test_a_log_cut_in_its_first_line_is_listed_and_can_be_removed(tmp_path, keep):
    home = tmp_path / "home"
    directory = home / ".gearfifth/sessions"
    identifier, path = first_line_cut(directory, keep=keep)
    rows = sessions(directory, include_damaged=True)
    assert [(row["id"], row.get("empty"), row["error"]) for row in rows] == [
        (identifier, True, "no saved events: Gear Fifth stopped while writing the first line")
    ]
    with pytest.raises(GearFifthError) as refused:
        Session(directory, identifier, resume=True)
    assert refused.value.code == "session_corrupt"
    assert refused.value.message.startswith(f"Session {identifier} holds no saved events")
    listed = gearfifth(home, "sessions")
    assert f"{identifier}  damaged: no saved events" in listed.stdout
    resumed = gearfifth(home, "--resume", identifier, "--", "go on")
    assert "holds no saved events" in resumed.stderr and resumed.returncode == 2
    assert gearfifth(home, "sessions", "--prune", "1", "--yes").stdout == "Removed 0 session(s).\n"
    old = time.time() - 3 * 86400
    os.utime(path, (old, old))
    assert gearfifth(home, "sessions", "--prune", "1", "--yes").stdout == "Removed 1 session(s).\n"
    assert not path.exists()


def test_a_session_starting_in_another_process_is_not_listed_as_damaged(tmp_path):
    directory = tmp_path / "sessions"
    starting = Session(directory)  # Created and locked, its first line not written yet.
    try:
        assert sessions(directory, include_damaged=True) == []
    finally:
        starting.close()
    assert [row["id"] for row in sessions(directory, include_damaged=True)] == [starting.id]


class FailingFile:
    """A session file whose writes fail after ``good`` of them, as on a full disk."""

    def __init__(self, inner, good):
        self.inner, self.good = inner, good

    def write(self, data):
        if self.good <= 0:
            raise OSError(errno.ENOSPC, "No space left on device")
        self.good -= 1
        return self.inner.write(data)

    def __getattr__(self, name):
        return getattr(self.inner, name)


def test_a_failed_write_names_the_file_and_the_cause(tmp_path):
    session = Session(tmp_path / "sessions")
    session._file = FailingFile(session._file, 0)
    with pytest.raises(GearFifthError) as failed:
        session.append({"type": "warning", "message": "x"})
    cause = f"Cannot write the session log {session.path}: No space left on device"
    assert failed.value.message == cause
    with pytest.raises(GearFifthError) as later:
        session.append({"type": "warning", "message": "y"})
    assert later.value.message == cause + "; resume to recover"
    session.close()


def test_a_failed_undo_copy_names_the_folder_and_the_cause(tmp_path):
    session = Session(tmp_path / "sessions")
    folder = session.path.with_suffix(".checkpoints")
    folder.mkdir(mode=0o700)
    folder.chmod(0o500)
    try:
        with pytest.raises(GearFifthError) as failed:
            session.put_blob(b"before")
    finally:
        folder.chmod(0o700)
        session.close()
    assert failed.value.message == f"Cannot save the undo copy in {folder}: Permission denied"


def agent_with(tmp_path, provider, **limits):
    workspace, home = tmp_path / "project", tmp_path / "home"
    workspace.mkdir(exist_ok=True)
    home.mkdir(exist_ok=True)
    (workspace / "value.txt").write_text("hello\n")
    config = default_config()
    config.update(mode="build", home=str(home), limits={**config.get("limits", {}), **limits})
    session = Session(home / "sessions")
    agent = Agent(
        config, workspace, provider, ToolRegistry(workspace, config), session, None, lambda _: True
    )
    return agent, session


class Reading:
    """Asks to read a file, then answers."""

    def __init__(self):
        self.sent = 0

    def info(self):
        return {"provider": "scripted", "model": "m"}

    def capabilities(self):
        return {"tool_calls": True, "context_window": 100000}

    async def stream(self, request, cancel=None):
        self.sent += 1
        if self.sent == 1:
            call = {"id": "c1", "name": "read", "arguments": {"path": "value.txt"}}
            yield {"type": "tool_call", "call": call}
            yield {"type": "done", "stop": {"kind": "tool_use"}}
        else:
            yield {"type": "text_delta", "text": "Done"}
            yield {"type": "done", "stop": {"kind": "end_turn"}}


@pytest.mark.parametrize("good", range(1, 6))
def test_a_task_whose_journal_fails_reports_the_first_cause(tmp_path, good):
    agent, session = agent_with(tmp_path, Reading())
    session._file = FailingFile(session._file, good)
    try:
        with pytest.raises(GearFifthError) as failed:
            asyncio.run(agent.run_task("work"))
    finally:
        agent.close()
        session.close()
    assert f"Cannot write the session log {session.path}: No space left on device" in (
        failed.value.message
    )


def stopped_after_retry(tmp_path, second):
    """A 429 first; then ``second`` answers attempt 2. The time limit (300 ms) ends the task."""
    sent = []

    async def respond(_request):
        sent.append(_request)
        if len(sent) == 1:
            wait = "99999" if second is None else "0"
            return httpx.Response(
                429,
                headers={"content-type": "application/json", "retry-after": wait},
                content=b'{"error": {"message": "slow down"}}',
            )
        return await second()

    provider = OpenAiCompatProvider(
        "openai-compatible",
        "http://127.0.0.1:9/v1",
        None,
        "m",
        retry=RetryPolicy(),
        transport=httpx.MockTransport(respond),
    )
    agent, session = agent_with(tmp_path, provider, max_task_duration_ms=300)
    try:
        report = asyncio.run(agent.run_task("work"))
    finally:
        agent.close()
        session.close()
    warnings = [e["kind"]["message"] for e in session.events if e["kind"]["type"] == "warning"]
    return report, warnings, len(sent)


def test_a_retry_wait_ended_by_the_time_limit_is_in_the_journal(tmp_path):
    report, warnings, sent = stopped_after_retry(tmp_path, None)
    assert (report["stop"], sent) == ("time_limit", 1)
    assert warnings == [
        "Stopped while waiting to send the model request again after HTTP 429: "
        "1 of 3 attempts was sent, and attempt 2 was not sent"
    ]


async def never_answers():
    await asyncio.sleep(60)


async def begins_and_stalls():
    async def body():
        yield b'data: {"choices": [{"index": 0, "delta": {"role": "assistant", "content": ""}}]}\n\n'
        await asyncio.sleep(60)

    return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body())


@pytest.mark.parametrize(
    ("second", "state"),
    [
        (never_answers, "no reply had arrived"),
        (begins_and_stalls, "the server had begun its reply, and none of it was shown"),
    ],
)
def test_a_stop_during_a_sent_retry_says_the_attempt_was_sent(tmp_path, second, state):
    report, warnings, sent = stopped_after_retry(tmp_path, second)
    assert (report["stop"], sent) == ("time_limit", 2)
    assert warnings == [
        "Stopped during attempt 2 of 3 of the model request, sent again after HTTP 429: "
        f"2 attempts were sent, and the last one was under way ({state})"
    ]


def test_a_failed_fork_names_the_sessions_and_the_cause(tmp_path):
    from gearfifth.session import fork_into

    directory = tmp_path / "sessions"
    parent = Session(directory)
    parent.append(
        {
            "type": "session_started",
            "workspace": str(tmp_path),
            "model": {"provider": "scripted", "model": "m"},
            "mode": "build",
            "approval": "remember",
            "enforcement": {},
            "limits": {},
            "instructions": [],
            "gearfifth_version": "0",
        }
    )
    parent.append({"type": "user_message", "text": "one"})
    parent.append({"type": "turn_ended", "stop": "completed"})
    parent.close()
    directory.chmod(0o500)
    try:
        with pytest.raises(GearFifthError) as failed:
            fork_into(directory, parent.id, None, "20260101T000000Z-0000bbbb")
    finally:
        directory.chmod(0o700)
    assert failed.value.message == (
        f"Cannot fork session {parent.id} into "
        f"{directory / '20260101T000000Z-0000bbbb.jsonl'}: Permission denied"
    )


def test_a_starting_session_is_never_listed_or_pruned(tmp_path, monkeypatch):
    import threading

    import gearfifth.session as session_module

    home = tmp_path / "home"
    directory = home / ".gearfifth" / "sessions"
    paused, go_on = threading.Event(), threading.Event()
    original = session_module._lock_writer

    def slow_lock(fd, identifier):
        # A process descheduled between creating its log and locking it.
        paused.set()
        go_on.wait(30)
        return original(fd, identifier)

    monkeypatch.setattr(session_module, "_lock_writer", slow_lock)
    holder = {}
    thread = threading.Thread(target=lambda: holder.update(session=Session(directory)))
    thread.start()
    try:
        assert paused.wait(30)
        assert sessions(directory, include_damaged=True) == []
        pruned = gearfifth(home, "sessions", "--prune", "0", "--yes")
        assert pruned.stdout == "Removed 0 session(s).\n"
    finally:
        go_on.set()
        thread.join(30)
    session = holder["session"]
    session.append({"type": "warning", "message": "work"})
    session.close()
    assert session.path.exists() and session.path.read_text().count("\n") == 1
    assert [path.name for path in directory.iterdir()] == [session.path.name]


def test_a_starting_file_left_by_a_stopped_process_is_pruned(tmp_path):
    home = tmp_path / "home"
    directory = home / ".gearfifth" / "sessions"
    directory.mkdir(parents=True, mode=0o700)
    left = directory / ".20260101T000000Z-0000cccc.starting-999999-abcd1234"
    running = directory / f".20260101T000000Z-0000dddd.starting-{os.getpid()}-abcd1234"
    for path in (left, running):
        path.write_bytes(b"")
        old = time.time() - 3 * 86400
        os.utime(path, (old, old))
    assert gearfifth(home, "sessions", "--prune", "1", "--yes").returncode == 0
    assert not left.exists() and running.exists()


class Failing:
    """An adapter whose own code fails while it reads a reply: a defect in Gear Fifth."""

    def __init__(self, error):
        self.error = error

    def info(self):
        return {"provider": "scripted", "model": "m"}

    def capabilities(self):
        return {"tool_calls": True, "context_window": 100000}

    async def stream(self, request, cancel=None):
        yield {"type": "usage", "usage": {"input_tokens": 1}}
        raise self.error


@pytest.mark.parametrize("error", [ValueError("bug"), ZeroDivisionError("bug")])
def test_an_adapter_fault_is_called_ours_and_kept_in_a_crash_record(tmp_path, monkeypatch, error):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    agent, session = agent_with(tmp_path, Failing(error))
    try:
        report = asyncio.run(agent.run_task("work"))
    finally:
        agent.close()
        session.close()
    errors = [e["kind"]["error"] for e in session.events if e["kind"]["type"] == "error"]
    records = list((tmp_path / "home" / ".gearfifth" / "crash").glob("*-model-adapter.txt"))
    assert report["stop"] == "provider_error" and len(records) == 1
    assert errors[0]["code"] == "internal"
    assert errors[0]["message"] == (
        "Gear Fifth could not read the reply because of an error of its own "
        f"({type(error).__name__}); details are in {records[0]}; please report it"
    )
    assert type(error).__name__ in records[0].read_text()


def test_a_failed_read_inside_an_http_adapter_is_called_ours(tmp_path, monkeypatch):
    import gearfifth.providers.openai as openai

    monkeypatch.setenv("HOME", str(tmp_path / "home"))

    def broken(self, delta):
        raise KeyError("bug")

    monkeypatch.setattr(openai.ChatStream, "_delta", broken)

    def respond(_request):
        body = b'data: {"choices": [{"index": 0, "delta": {"content": "x"}}]}\n\ndata: [DONE]\n\n'
        return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)

    provider = OpenAiCompatProvider(
        "openai-compatible",
        "http://127.0.0.1:9/v1",
        None,
        "m",
        retry=RetryPolicy(),
        transport=httpx.MockTransport(respond),
    )

    async def collect():
        return [item async for item in provider.stream({"model": "m", "messages": []})]

    with pytest.raises(GearFifthError) as caught:
        asyncio.run(collect())
    records = list((tmp_path / "home" / ".gearfifth" / "crash").glob("*-model-adapter.txt"))
    assert caught.value.code == "internal" and not caught.value.retryable and len(records) == 1
    assert caught.value.message.startswith(
        "Gear Fifth could not read the reply because of an error of its own (KeyError)"
    )
