"""Regressions for fixed defects: worker and provider cleanup, terminal fallbacks and
completion, extension bounds, streaming, undo and memory contention."""

import asyncio
import io
import os
import subprocess
import sys
from types import SimpleNamespace

import httpx
import pytest
from prompt_toolkit.buffer import Buffer, CompletionState
from prompt_toolkit.completion import Completion
from prompt_toolkit.document import Document
from prompt_toolkit.keys import Keys
from test_core import Provider, answer, call, setup
from test_providers import event, request, sse
from test_teams import tasks

from gearfifth.commands import SessionCommands
from gearfifth.execution.storage import lock_file
from gearfifth.memory import MemoryStore
from gearfifth.model_roles import selected_model
from gearfifth.presentation import Presenter
from gearfifth.protocol import GearFifthError
from gearfifth.providers.openai import ChatStream, OpenAiCompatProvider
from gearfifth.sdk import API_VERSION, Extension, Tool
from gearfifth.sdk_tools import ExtensionTool
from gearfifth.terminal import Terminal
from gearfifth.terminal_style import terminal_columns
from gearfifth.tools import validate_arguments


@pytest.mark.parametrize("outcome", ["success", "failure", "cancel", "setup_failure"])
async def test_p1_owned_worker_provider_closed_on_every_exit(tmp_path, outcome):
    agent, _, session, work, _ = setup(tmp_path, [], teams={"enabled": True})
    closed, entered = [], asyncio.Event()
    cancel = asyncio.Event()

    class Owned(Provider):
        def info(self):
            if outcome == "setup_failure":
                raise RuntimeError("fixture initialization failed")
            return super().info()

        async def stream(self, request, cancel=None):
            entered.set()
            if outcome == "cancel":
                await cancel.wait()
                raise GearFifthError("cancelled", "fixture stopped")
            if outcome == "failure":
                raise GearFifthError("provider_network", "fixture failed")
            async for item in super().stream(request, cancel):
                yield item

        async def aclose(self):
            closed.append(self)

    provider = Owned([answer()])
    agent.provider_factory = lambda: provider
    (work / "source.txt").write_text("unchanged")
    task = asyncio.create_task(agent.run_team(tasks("source.txt"), cancel=cancel))
    try:
        if outcome == "cancel":
            await asyncio.wait_for(entered.wait(), 2)
            cancel.set()
        await asyncio.wait_for(task, 3)
        assert closed == [provider]
        assert (work / "source.txt").read_text() == "unchanged"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        agent.close()
        await agent.tools.close()
        session.close()


async def test_p1_shared_parent_provider_remains_open(tmp_path):
    agent, provider, session, work, _ = setup(tmp_path, [answer()], teams={"enabled": True})
    closed = []
    provider.close = lambda: closed.append(True)
    (work / "source.txt").write_text("unchanged")
    try:
        await agent.run_team(tasks("source.txt"))
        assert not closed
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


async def test_p1_slow_provider_cleanup_is_bounded_and_blocks_new_teams(tmp_path, monkeypatch):
    from gearfifth.core import teams

    monkeypatch.setattr(teams, "PROVIDER_INIT_CANCEL_SECONDS", 0.01)
    agent, _, session, work, _ = setup(tmp_path, [], teams={"enabled": True})
    release, closed = asyncio.Event(), asyncio.Event()

    class SlowClose(Provider):
        async def aclose(self):
            await release.wait()
            closed.set()

    agent.provider_factory = lambda: SlowClose([answer()])
    (work / "source.txt").write_text("unchanged")
    try:
        report = await asyncio.wait_for(agent.run_team(tasks("source.txt")), 2)
        assert report["subagents"][0]["state"] == "failed"
        assert "cleanup is incomplete" in report["subagents"][0]["error"]
        with pytest.raises(GearFifthError, match="cleanup has not stopped"):
            await agent.run_team(tasks("source.txt"))
        release.set()
        await asyncio.wait_for(closed.wait(), 2)
        await asyncio.gather(*agent.teams._provider_cleanup)
        assert (await agent.run_team(tasks("source.txt")))["state"] == "ready"
    finally:
        release.set()
        await asyncio.gather(*agent.teams._provider_cleanup, return_exceptions=True)
        agent.close()
        await agent.tools.close()
        session.close()


async def test_p1_registry_cleanup_failure_still_closes_provider_and_session(tmp_path, monkeypatch):
    from gearfifth.core.team_worker import ScopedTools
    from gearfifth.session import Session

    agent, _, session, work, _ = setup(tmp_path, [], teams={"enabled": True})
    closed = []

    class Owned(Provider):
        def close(self):
            closed.append(self)

    provider = Owned([answer()])
    agent.provider_factory = lambda: provider

    async def fail_close(self):
        await self.registry.close()
        raise RuntimeError("fixture registry cleanup failure")

    monkeypatch.setattr(ScopedTools, "close", fail_close, raising=False)
    (work / "source.txt").write_text("unchanged")
    try:
        report = await agent.run_team(tasks("source.txt"))
        assert report["subagents"][0]["state"] == "failed" and closed == [provider]
        folder = agent.teams.store.path(report["id"]).parent / "worker0/sessions"
        # A released session can be reopened; cleanup errors must not strand its lease.
        saved = next(folder.glob("*.jsonl")).stem
        with Session(folder, saved, resume=True):
            pass
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.parametrize("reuse_primary", [False, True])
async def test_p1_sdk_transfers_workers_without_double_close_or_retained_adapters(
    tmp_path, reuse_primary
):
    from gearfifth.config import default_config
    from gearfifth.runtime import open_runtime

    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    (work / "source.txt").write_text("unchanged")
    instances, closed = [], []

    class Owned(Provider):
        async def aclose(self):
            closed.append(self)

    def factory(*args, **kwargs):
        if reuse_primary and instances:
            return instances[0]
        provider = Owned([answer()])
        instances.append(provider)
        return provider

    config = default_config()
    config["teams"] = {"enabled": True}
    extension = Extension("fixture", "1", API_VERSION, frozenset({"providers"}), provider=factory)
    runtime = await open_runtime(
        config, work, home=home, extensions=(extension,), approver=lambda _: True
    )
    try:
        for _ in range(3):
            result = await runtime.agent.run_team(tasks("source.txt"))
            assert result["state"] == ("failed" if reuse_primary else "ready")
            assert instances[0] not in closed
            if reuse_primary:
                assert "fresh adapter" in result["subagents"][0]["error"]
            else:
                assert runtime.extensions.providers == [instances[0]]
                assert closed == instances[1:]
    finally:
        await runtime.close()
    assert len(closed) == len(instances) and set(closed) == set(instances)


async def test_p1_runtime_retains_incomplete_worker_cleanup_until_shutdown_finishes(
    tmp_path, monkeypatch
):
    import gearfifth.runtime as runtime_module
    from gearfifth.config import default_config
    from gearfifth.core import teams

    monkeypatch.setattr(teams, "PROVIDER_INIT_CANCEL_SECONDS", 0.01)
    monkeypatch.setattr(runtime_module, "SHUTDOWN_GRACE_SECONDS", 0.01)
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    (work / "source.txt").write_text("unchanged")
    release = asyncio.Event()
    instances, closed = [], []

    class Owned(Provider):
        async def aclose(self):
            if self is not instances[0]:
                await release.wait()
            closed.append(self)

    def factory(*args, **kwargs):
        value = Owned([answer()])
        instances.append(value)
        return value

    config = default_config()
    config["teams"] = {"enabled": True}
    extension = Extension("fixture", "1", API_VERSION, frozenset({"providers"}), provider=factory)
    runtime = await runtime_module.open_runtime(
        config, work, home=home, extensions=(extension,), approver=lambda _: True
    )
    try:
        result = await runtime.agent.run_team(tasks("source.txt"))
        assert result["subagents"][0]["state"] == "failed"
        with pytest.raises(GearFifthError, match="shutdown is incomplete"):
            await runtime.close()
        assert not closed
        release.set()
        await runtime.close()
        assert len(closed) == len(instances) and set(closed) == set(instances)
    finally:
        release.set()
        await runtime.close()


def test_p2_unsized_terminal_uses_readable_fallback(monkeypatch):
    monkeypatch.setattr(os, "get_terminal_size", lambda _: os.terminal_size((0, 0)))
    assert terminal_columns(SimpleNamespace(fileno=lambda: 1)) == 80


def test_p2_unsized_real_terminal_shows_mode_hint_and_accepts_commands(tmp_path):
    from test_terminal_interactive import PtyClient

    class UnsizedTerminal(PtyClient):
        def resize(self, columns, rows=36):
            super().resize(0, 0)

    client = UnsizedTerminal(tmp_path)
    try:
        client.until("Tab mode")
        client.send("/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


def test_p3_model_status_omits_unconfigured_effort_but_keeps_role_override():
    config = {"mode": "plan", "model": {"provider": "scripted", "model": "fixture"}, "effort": None}
    assert selected_model(config) == {"provider": "scripted", "model": "fixture"}
    config["model_roles"] = {"planner": {"model": "planner", "effort": "low"}}
    assert selected_model(config)["effort"] == "low"


@pytest.mark.parametrize("screen", [False, True])
def test_p5_enter_runs_the_selected_completion_never_the_partial_command(screen):
    ui = Terminal.__new__(Terminal)
    ui.screen = object() if screen else None
    submissions = []
    ui._screen_submit = lambda: submissions.append("screen")
    buffer = Buffer()
    buffer.document = Document("/re", 3)
    buffer.complete_state = CompletionState(buffer.document, [Completion("/review", -3)], 0)
    buffer.validate_and_handle = lambda: submissions.append(buffer.text)
    enter = ui._keys().get_bindings_for_keys((Keys.ControlM,))[-1].handler
    event = SimpleNamespace(current_buffer=buffer)
    enter(event)
    # One Enter: the highlighted /review is what is sent, never the partial /re.
    assert buffer.text == "/review" and buffer.complete_state is None
    assert submissions == (["screen"] if screen else ["/review"])


def test_p5_real_terminal_runs_the_completion_without_sending_partial_command(tmp_path):
    from test_terminal_interactive import PtyClient

    client = PtyClient(tmp_path)
    try:
        client.until("Tab mode")
        client.send("/s\t")
        client.until_condition(
            lambda: (
                "Model, permissions, sandbox, limits and what is set up"
                in "\n".join(client.screen())
            )
        )
        client.send("\r")
        client.until_condition(
            lambda: (
                "› /status" in "\n".join(client.screen())
                and "Model, permissions, sandbox, limits and what is set up"
                not in "\n".join(client.screen())
            )
        )
        assert "Unknown command" not in "\n".join(client.screen())
        assert not (client.project / "requests.jsonl").exists()
        client.send("\x03/quit\r")
        client.until("Saved.")
        assert client.wait() == 0
    finally:
        client.close()


@pytest.mark.parametrize("field,value", [("count", 6), ("label", "abcde"), ("items", [1, 2, 3])])
async def test_p7_extension_schema_bounds_reject_before_approval_or_execution(
    tmp_path, field, value
):
    definition = Tool(
        "bounded",
        "Bound input",
        {
            "type": "object",
            "properties": {
                "count": {"type": "integer", "minimum": 0, "maximum": 5},
                "label": {"type": "string", "maxLength": 4},
                "items": {"type": "array", "maxItems": 2},
            },
            "additionalProperties": False,
        },
        lambda *_: "must not execute",
    )
    extension = Extension("fixture", "1", API_VERSION, frozenset({"tools"}), tools=(definition,))
    tool = ExtensionTool(extension, definition)
    with pytest.raises(GearFifthError, match="schema|bound"):
        await tool.prepare(
            {"id": "bounded", "name": "fixture__bounded", "arguments": {field: value}},
            {"workspace": tmp_path},
        )
    valid = {"count": 5, "label": "🎨" * 4, "items": [1, 2]}
    action = await tool.prepare(
        {"id": "bounded", "name": "fixture__bounded", "arguments": valid}, {"workspace": tmp_path}
    )
    assert action["call"]["arguments"]["label"] == valid["label"]


@pytest.mark.parametrize(
    "arguments,expected",
    [
        (
            {"timeout_ms": 30000},
            "timeout_ms 30000 is outside its bounds (at least 1, at most 5000); "
            "omit timeout_ms to use its default 1200",
        ),
        ({"label": "abcde"}, "label length 5 is outside its bounds (at most 4)."),
        ({"items": [1, 2, 3]}, "items item count 3 is outside its bounds (at most 2)."),
    ],
)
def test_p7_bounds_error_names_the_limit_so_the_model_can_correct_it(arguments, expected):
    spec = {
        "input_schema": {
            "type": "object",
            "properties": {
                "timeout_ms": {"type": "integer", "minimum": 1, "maximum": 5000, "default": 1200},
                "label": {"type": "string", "maxLength": 4},
                "items": {"type": "array", "maxItems": 2},
            },
        }
    }
    with pytest.raises(GearFifthError) as error:
        validate_arguments({"arguments": arguments}, spec)
    assert error.value.code == "invalid_arguments"
    assert expected in error.value.message
    assert error.value.message.endswith("The call did not run.")


@pytest.mark.parametrize("url", [123, ["https://example.com"], {"value": "https://example.com"}])
def test_p8_nonstring_mcp_url_is_a_structured_input_error(url):
    from gearfifth.mcp import validate_servers

    with pytest.raises(GearFifthError) as error:
        validate_servers({"fixture": {"url": url}})
    assert error.value.code == "invalid_arguments"


def test_p9_streamed_refusal_keeps_explanation_and_stop_reason():
    stream = ChatStream()
    result = stream.on_event(
        event(
            {
                "choices": [
                    {
                        "delta": {"refusal": "I cannot help with that."},
                        "finish_reason": "content_filter",
                    }
                ]
            }
        )
    )
    assert result == [{"type": "text_delta", "text": "I cannot help with that."}]
    assert stream.on_end()[-1]["stop"]["kind"] == "refusal"


@pytest.mark.parametrize(
    "names",
    [["read", "read", "read"], ["re", "ad", None], ["read", None, None]],
    ids=["repeated", "split", "once"],
)
def test_s1_streamed_tool_name_survives_repeated_or_split_name_chunks(names):
    stream = ChatStream()
    for name, arguments in zip(names, ['{"path"', ': "a.txt"', "}"], strict=True):
        function = {"arguments": arguments} | ({"name": name} if name is not None else {})
        part = {"index": 0, "id": "call-1", "function": function}
        assert stream.on_event(event({"choices": [{"delta": {"tool_calls": [part]}}]})) == []
    stream.on_event(event({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}))
    (call,) = [item["call"] for item in stream.on_end() if item["type"] == "tool_call"]
    assert call["name"] == "read"
    assert call["arguments"] == {"path": "a.txt"}


async def test_p10_unsuccessful_ollama_probe_is_not_repeated_each_turn():
    paths = []

    def respond(message):
        paths.append(message.url.path)
        if message.url.path == "/api/ps":
            return httpx.Response(503)
        return httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            content=sse({"choices": [{"delta": {"content": "ok"}, "finish_reason": "stop"}]}),
        )

    provider = OpenAiCompatProvider(
        "ollama",
        "http://localhost:11434/v1",
        None,
        "fixture",
        transport=httpx.MockTransport(respond),
    )
    for _ in range(3):
        assert [item async for item in provider.stream(request())][-1]["type"] == "done"
    assert paths.count("/api/ps") == 1


async def test_p11_undo_stop_records_restored_prefix_and_can_resume(tmp_path):
    agent, _, session, work, _ = setup(
        tmp_path,
        [
            call("write", {"path": "a", "content": "new"}),
            call("write", {"path": "b", "content": "new"}),
            answer(),
        ],
    )
    for path in (work / "a", work / "b"):
        path.write_text("old")
    # Writes require an observed base; use normal reads before the writes.
    agent.provider = Provider(
        [
            call("read", {"path": "a"}),
            call("write", {"path": "a", "content": "new"}),
            call("read", {"path": "b"}),
            call("write", {"path": "b", "content": "new"}),
            answer(),
        ]
    )
    terminal = SimpleNamespace(active_cancel=None)
    ui = SessionCommands(
        agent, agent.config, agent.tools, session, Presenter(output=io.StringIO()), terminal, None
    )
    original = agent.tools.checkpoint_restore
    calls, errors = [], []
    original_undo = agent.undo

    async def observed_undo(**options):
        try:
            return await original_undo(**options)
        except GearFifthError as error:
            errors.append(error)
            raise

    agent.undo = observed_undo

    def restore(path, data, digest):
        original(path, data, digest)
        calls.append(str(path))
        assert terminal.active_cancel is not None
        terminal.active_cancel.set()

    try:
        await agent.run_task("Edit two files")
        assert (work / "a").read_text() == (work / "b").read_text() == "new"
        agent.tools.checkpoint_restore = restore
        await ui.run("/undo")
        assert len(calls) == 1 and terminal.active_cancel is None
        assert errors[0].code == "cancelled" and errors[0].side_effect == "possible"
        restored = [e["kind"] for e in session.events if e["kind"]["type"] == "files_restored"]
        assert restored[-1]["files"] == calls
        agent.tools.checkpoint_restore = original
        await ui.run("/undo")
        assert (work / "a").read_text() == (work / "b").read_text() == "old"
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


@pytest.mark.parametrize("command", ["undo", "rewind"])
async def test_p11_cancel_before_recovery_keeps_files_and_history(tmp_path, command):
    agent, _, session, work, _ = setup(
        tmp_path, [call("write", {"path": "new.txt", "content": "new"}), answer()]
    )
    try:
        await agent.run_task("Create one file")
        before = session.path.read_bytes()
        cancel = asyncio.Event()
        cancel.set()
        with pytest.raises(GearFifthError) as caught:
            await getattr(agent, command)(cancel=cancel)
        assert caught.value.code == "cancelled"
        assert session.path.read_bytes() == before
        assert (work / "new.txt").read_text() == "new"
        assert not agent._busy
    finally:
        agent.close()
        await agent.tools.close()
        session.close()


def test_p13_short_cross_process_memory_contention_waits_then_commits(tmp_path):
    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    store = MemoryStore(home, work)
    store.remember("before")
    script = """import fcntl, sys, time
with open(sys.argv[1], 'r+') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    print('locked', flush=True)
    time.sleep(0.05)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(store.root / "lock")], stdout=subprocess.PIPE, text=True
    )
    try:
        assert process.stdout.readline().strip() == "locked"
        store.remember("after")
        assert [entry["text"] for entry in store.entries()] == ["before", "after"]
    finally:
        process.stdout.close()
        process.wait(timeout=2)


def test_p13_long_contention_remains_bounded_without_losing_notes(tmp_path):
    import time

    store = MemoryStore(tmp_path, tmp_path)
    store.remember("before")
    with lock_file(store.root / "lock"):
        start = time.monotonic()
        with pytest.raises(GearFifthError, match="conflicting"):
            store.remember("must not commit")
        assert 0.4 < time.monotonic() - start < 2
    assert [entry["text"] for entry in store.entries()] == ["before"]
    store.remember("after")
    assert [entry["text"] for entry in store.entries()] == ["before", "after"]


async def test_p13_memory_wait_keeps_server_responsive(tmp_path, monkeypatch):
    import threading

    from test_runtime_server import make_server

    from gearfifth.config import default_config

    home, work = tmp_path / "home", tmp_path / "work"
    home.mkdir()
    work.mkdir()
    server, _ = make_server((home, work, default_config()), [])
    entered, release = asyncio.Event(), threading.Event()
    loop, original = asyncio.get_running_loop(), MemoryStore.remember

    def delayed(store, *args):
        loop.call_soon_threadsafe(entered.set)
        assert release.wait(timeout=2)
        return original(store, *args)

    monkeypatch.setattr(MemoryStore, "remember", delayed)
    await server.dispatch("open", {"workspace": str(work)})
    pending = asyncio.create_task(server.dispatch("memory", {"action": "add", "text": "note"}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        assert not pending.done()
        assert (await asyncio.wait_for(server.dispatch("status", {}), 0.5))["busy"]
        release.set()
        assert (await pending)["text"] == "note"
    finally:
        release.set()
        await asyncio.gather(pending, return_exceptions=True)
        await server.close()
