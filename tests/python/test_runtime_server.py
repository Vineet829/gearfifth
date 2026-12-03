"""Every frontend shares policy construction, lifecycle and a bounded protocol."""

import asyncio
import json
import os
import sys
from dataclasses import replace

import pytest

from gearfifth.config import default_config
from gearfifth.execution.jobs import JobStore
from gearfifth.presentation import approval_line
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.runtime_settings import resolve_open
from gearfifth.server import MAX_REQUEST, JsonServer, serve, visible_history
from gearfifth.session import load
from gearfifth.tools import ToolRegistry


@pytest.fixture
def setup(tmp_path):
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    home.mkdir()
    workspace.mkdir()
    config = default_config()
    config["model"] = {"provider": "scripted", "model": "scripted-model"}
    config["mode"] = "build"
    config["limits"].update(max_task_duration_ms=3000)
    return home, workspace, config


def factories(replies):
    return RuntimeFactories(provider=lambda config, **_: ScriptedProvider(replies))


async def test_runtime_shared_factory_lifecycle_and_attachments(setup):
    home, workspace, config = setup
    events = []
    (workspace / "a.txt").write_text("Attachment evidence")
    runtime = await open_runtime(
        config,
        workspace,
        home=home,
        factories=factories([text_reply("done")]),
        event_sink=events.append,
    )
    try:
        report = await runtime.send("Review @a.txt @./a.txt")
        assert report["stop"] == "completed"
        assert not report["usage"].get("input_tokens")
        user = next(
            event["kind"] for event in events if event.get("kind", {}).get("type") == "user_message"
        )
        assert len(user["attachments"]) == 1
        assert runtime.status()["session_id"] == runtime.session.id
        assert runtime.agent.provider_factory() is not runtime.provider
        identifier = runtime.session.id
    finally:
        await runtime.close()
    await runtime.close()
    assert load(home / ".gearfifth/sessions" / f"{identifier}.jsonl")["events"]
    with pytest.raises(GearFifthError, match="not open"):
        runtime.status()


async def test_live_correction_control_keeps_original_task_and_rejects_sender_spoofing(setup):
    home, workspace, config = setup
    entered, proceed = asyncio.Event(), asyncio.Event()

    class PausedProvider(ScriptedProvider):
        async def stream(self, request, cancel=None):
            if not self.requests():
                entered.set()
                await proceed.wait()
            async for event in super().stream(request, cancel):
                yield event

    provider = PausedProvider([text_reply("first"), text_reply("corrected")])

    async def factory(**options):
        return await open_runtime(
            **options, factories=RuntimeFactories(provider=lambda *args, **kwargs: provider)
        )

    async def emit(packet):
        pass

    server = JsonServer(
        emit,
        home=home,
        factory=factory,
        resolver=lambda *args, **kwargs: {"config": config, "workspace": workspace, "home": home},
    )
    await server.dispatch("open", {})
    task = asyncio.create_task(server.dispatch("send", {"text": "Start"}))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        with pytest.raises(GearFifthError, match="parameters"):
            await server.dispatch("steer", {"text": "spoof", "by": "Sample User"})
        assert (await server.dispatch("steer", {"text": "Use the corrected brief"}))["accepted"]
        assert (await server.dispatch("status", {}))["busy"]
        proceed.set()
        assert (await task)["final_text"] == "corrected"
        history = await server.dispatch("history", {})
        assert any(row["text"] == "Use the corrected brief" for row in history["items"])
        with pytest.raises(GearFifthError, match="No running"):
            await server.dispatch("steer", {"text": "Too late"})
    finally:
        proceed.set()
        await server.close()


async def test_runtime_rejects_settings_and_probe_before_session_files(setup):
    home, workspace, config = setup
    config["limits"]["max_spend_usd"] = 1
    with pytest.raises(GearFifthError, match="spending limit"):
        await open_runtime(config, workspace, home=home, factories=factories([]))
    assert not (home / ".gearfifth/sessions").exists()
    config["limits"].pop("max_spend_usd")
    closed = []

    class FailedTools(ToolRegistry):
        async def probe(self):
            raise GearFifthError("isolation_unavailable", "probe refused")

        async def close(self):
            closed.append(True)
            await super().close()

    with pytest.raises(GearFifthError, match="probe refused"):
        await open_runtime(
            config, workspace, home=home, factories=replace(factories([]), registry=FailedTools)
        )
    assert closed == [True]
    assert not (home / ".gearfifth/sessions").exists()


async def test_runtime_tdd_lease_precedes_new_log_and_validates_mode(setup):
    home, workspace, config = setup
    for mode in ("wrong", "tdd"):
        with JobStore(home, workspace).mode_lease(False):
            with pytest.raises(GearFifthError):
                await open_runtime(
                    config, workspace, home=home, startup_mode=mode, factories=factories([])
                )
    assert not (home / ".gearfifth/sessions").exists()


async def test_runtime_registers_lsp_without_start_and_modes_remain_shared(setup):
    home, workspace, config = setup
    config["lsp_servers"] = {
        "fixture": {"command": str(workspace / "not-installed"), "languages": {".py": "python"}}
    }
    runtime = await open_runtime(config, workspace, home=home, factories=factories([]))
    try:
        assert runtime.status()["integrations"]["lsp"][0]["available"] is False
        assert "lsp" in {item["name"] for item in runtime.tools.definitions("build")}
        assert "lsp" not in {item["name"] for item in runtime.tools.definitions("tdd")}
    finally:
        await runtime.close()


class Capture:
    def __init__(self):
        self.packets = []
        self.changed = asyncio.Event()

    async def emit(self, packet):
        self.packets.append(packet)
        self.changed.set()

    async def until(self, predicate):
        async with asyncio.timeout(3):
            while True:
                self.changed.clear()
                matches = [packet for packet in self.packets if predicate(packet)]
                if matches:
                    return matches[-1]
                await self.changed.wait()


def make_server(setup, replies):
    home, workspace, config = setup
    capture = Capture()

    async def factory(**kwargs):
        return await open_runtime(**kwargs, factories=factories(replies))

    def resolver(params, *, home):
        assert params == {"workspace": str(workspace)}
        return {"config": config, "workspace": workspace, "home": home}

    return JsonServer(capture.emit, home=home, factory=factory, resolver=resolver), capture


async def test_protocol_approval_exact_request_and_no_side_effect_before_approval(setup):
    _, workspace, _ = setup
    server, capture = make_server(
        setup,
        [
            tool_reply("write1", "write", {"path": "new.txt", "content": "approved"}),
            text_reply("saved"),
        ],
    )
    await server.dispatch("open", {"workspace": str(workspace)})
    pending = asyncio.create_task(server.dispatch("send", {"text": "Save the file"}))
    approval = (await capture.until(lambda packet: "approval" in packet))["approval"]
    assert not (workspace / "new.txt").exists()
    assert (await server.dispatch("status", {}))["busy"]
    with pytest.raises(GearFifthError, match="active operation"):
        await server.dispatch("mode", {"mode": "plan"})
    with pytest.raises(GearFifthError, match="expired"):
        await server.dispatch(
            "approve", {"request_id": "fake", "response": {"decision": "approve"}}
        )
    await server.dispatch(
        "approve",
        {
            "request_id": approval["request_id"],
            "response": {"decision": "approve", "scope": "once"},
        },
    )
    assert (await pending)["stop"] == "completed"
    assert (workspace / "new.txt").read_text() == "approved"
    with pytest.raises(GearFifthError, match="expired"):
        await server.dispatch(
            "approve", {"request_id": approval["request_id"], "response": {"decision": "approve"}}
        )
    await server.close()


@pytest.mark.parametrize("action", ["deny", "cancel", "close"])
async def test_protocol_refusal_cancellation_and_disconnect_do_not_write(setup, action):
    _, workspace, _ = setup
    server, capture = make_server(
        setup,
        [
            tool_reply("write1", "write", {"path": "new.txt", "content": "forbidden"}),
            text_reply("stopped"),
        ],
    )
    await server.dispatch("open", {"workspace": str(workspace)})
    pending = asyncio.create_task(server.dispatch("send", {"text": "Save"}))
    approval = (await capture.until(lambda packet: "approval" in packet))["approval"]
    if action == "deny":
        await server.dispatch(
            "approve", {"request_id": approval["request_id"], "response": {"decision": "deny"}}
        )
    else:
        await server.dispatch(action, {})
    report = await pending
    assert report["stop"] in {"completed", "cancelled"}
    assert not (workspace / "new.txt").exists()
    assert not server.approvals
    await server.close()


async def test_protocol_history_memory_and_mode_remain_local(setup):
    _, workspace, _ = setup
    server, _ = make_server(setup, [text_reply("hello")])
    await server.dispatch("open", {"workspace": str(workspace)})
    await server.dispatch("send", {"text": "Say hello"})
    assert (await server.dispatch("mode", {"mode": "plan"}))["mode"] == "plan"
    note = await server.dispatch("memory", {"action": "add", "text": "Project preference"})
    assert (await server.dispatch("memory", {"action": "show", "id": note["id"]}))[
        "text"
    ] == "Project preference"
    with pytest.raises(GearFifthError):
        await server.dispatch(
            "memory", {"action": "set", "id": note["id"], "revision": 999, "text": "stale"}
        )
    history = await server.dispatch("history", {})
    assert [(row["role"], row["text"]) for row in history["items"]] == [
        ("user", "Say hello"),
        ("assistant", "hello"),
    ]
    assert not history["truncated"]
    assert len(server.runtime.provider.requests()) == 1
    await server.close()


async def test_protocol_memory_catalogue_and_exact_pages_remain_local(setup):
    _, workspace, config = setup
    config["automatic_memory"] = {"enabled": True, "max_bytes": 1024, "max_sources": 1}
    server, _ = make_server(setup, [])
    await server.dispatch("open", {"workspace": str(workspace)})
    agent = server.runtime.agent
    text = "# First\n" + "é🙂 travel note\n" * 70 + "# Second\nKeep the original receipt.\n"
    try:
        await agent._record({"type": "user_message", "text": text})
        await agent._record({"type": "user_message", "text": "# Procedure\nNotify the desk.\n"})
        source_ids = list(agent.session_memory.sources)
        first = await server.dispatch("memory", {"action": "recall", "view": "catalogue"})
        assert [entry["id"] for entry in first["entries"]] == source_ids[:1]
        second = await server.dispatch(
            "memory", {"action": "recall", "view": "catalogue", "cursor": first["next_cursor"]}
        )
        assert [entry["id"] for entry in second["entries"]] == source_ids[1:]
        assert second["next_cursor"] is None

        sections = await server.dispatch(
            "memory", {"action": "recall", "view": "catalogue", "source_ids": source_ids[:1]}
        )
        assert sections["entries"][0]["heading"] == "# First"
        next_section = await server.dispatch(
            "memory",
            {
                "action": "recall",
                "view": "catalogue",
                "source_ids": source_ids[:1],
                "cursor": sections["next_cursor"],
            },
        )
        assert next_section["entries"][0]["heading"] == "# Second"

        restored, offset = "", 0
        for _ in range(30):
            page = await server.dispatch(
                "memory", {"action": "recall", "source_ids": source_ids[:1], "offset": offset}
            )
            assert len(json.dumps(page, ensure_ascii=False, separators=(",", ":")).encode()) <= 1024
            restored += page["evidence"][0]["text"]
            if page["next_offset"] is None:
                break
            assert page["next_offset"] > offset
            offset = page["next_offset"]
        else:
            pytest.fail("Evidence paging did not terminate")
        assert restored == text
        assert (await server.dispatch("memory", {"action": "recall"}))["evidence"]
        with pytest.raises(GearFifthError, match="UTF-8"):
            await server.dispatch(
                "memory", {"action": "recall", "source_ids": source_ids[:1], "offset": 9}
            )
        agent.policy.set_denied_tools({"session_memory"})
        with pytest.raises(GearFifthError) as denied:
            await server.dispatch("memory", {"action": "recall", "view": "catalogue"})
        assert denied.value.code == "policy_denied"
        assert server.runtime.provider.requests() == []
    finally:
        await server.close()


@pytest.mark.parametrize(
    "params",
    [
        {"view": "other"},
        {"view": []},
        {"source_ids": "u1"},
        {"source_ids": []},
        {"source_ids": ["bad"]},
        {"source_ids": [True]},
        {"offset": -1},
        {"offset": True},
        {"offset": 1},
        {"cursor": "1:0"},
        {"view": "catalogue", "offset": 1},
        {"view": "catalogue", "cursor": 0},
        {"view": "catalogue", "cursor": "00:0"},
        {"view": "catalogue", "cursor": "999:0"},
        {"query": None},
        {"query": "é" * 2049},
        {"unrecognized": True},
    ],
)
async def test_protocol_memory_recall_validates_params_without_model_calls(setup, params):
    _, workspace, config = setup
    config["automatic_memory"] = {"enabled": True}
    server, _ = make_server(setup, [])
    await server.dispatch("open", {"workspace": str(workspace)})
    try:
        with pytest.raises(GearFifthError) as invalid:
            await server.dispatch("memory", {"action": "recall", **params})
        assert invalid.value.code == "invalid_arguments"
        assert server.runtime.provider.requests() == []
    finally:
        await server.close()


async def test_history_bounds_exclude_config_and_approval_records(setup):
    home, workspace, config = setup
    runtime = await open_runtime(config, workspace, home=home, factories=factories([]))
    runtime.session.events.extend(
        [
            {"seq": 900, "kind": {"type": "approval_requested", "request": {"secret": "hidden"}}},
            *[
                {"seq": number + 901, "kind": {"type": "user_message", "text": "λ" * 20_000}}
                for number in range(150)
            ],
        ]
    )
    history = visible_history(runtime, 100, 32_768)
    assert history["total_visible"] == 150 and history["truncated"]
    assert len(json.dumps(history, ensure_ascii=False).encode()) <= 32_768
    assert "secret" not in json.dumps(history)
    await runtime.close()


async def test_worker_control_and_composer_syntax_share_runtime_delivery(setup):
    from test_core import answer
    from test_team_mailbox import pause_first
    from test_teams import tasks, workers

    home, workspace, config = setup
    config["teams"] = {"enabled": True}
    runtime = await open_runtime(
        config, workspace, home=home, factories=factories([]), approver=lambda _: True
    )
    server = JsonServer(lambda _: asyncio.sleep(0))
    server.runtime, server.opened = runtime, True
    (child,) = workers(runtime.agent, [answer(), answer()])
    entered, release = pause_first(child)
    task = asyncio.create_task(runtime.agent.run_team(tasks("a")))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        server.operation = task
        for params in (
            {"text": "spoof", "worker": "worker0", "by": "someone"},
            {"text": "bad", "worker": []},
        ):
            with pytest.raises(GearFifthError):
                await server.dispatch("steer", params)
        for params in (
            {"text": "/to worker0 First update"},
            {"text": "Second update", "worker": "worker0"},
        ):
            assert (await server.dispatch("steer", params))["subagents"] == ["worker0"]
        history = await server.dispatch("history", {})
        assert any(
            row["text"] == "[To subagents: worker0]\nFirst update" for row in history["items"]
        )
        inspected = await server.dispatch("inspect", {"view": "teams"})
        assert inspected["data"]["teams"][0]["messages"][0]["delivery"] == {"worker0": "queued"}
        release.set()
        assert (await asyncio.wait_for(task, 3))["state"] == "ready"
        assert "First update" in str(child.requests[-1]) and "Second update" in str(
            child.requests[-1]
        )
    finally:
        release.set()
        await asyncio.gather(task, return_exceptions=True)
        server.operation = None
        await server.close()


@pytest.mark.parametrize(
    "bad",
    [
        {"mode": "unknown"},
        {"approval": "unknown"},
        {"effort": "unlimited"},
        {"helpers": 1},
        {"trust_project": "true"},
        {"sandbox_network": "yes"},
        {"fork": True},
        {"after": 1},
        {"api_key_env": "secret value"},
        {"unknown": "bad"},
    ],
)
def test_open_validation_rejects_invalid_settings_without_mutation(setup, bad):
    home, workspace, _ = setup
    with pytest.raises((GearFifthError, ValueError)):
        resolve_open({"workspace": str(workspace), **bad}, home=home)
    assert not (home / ".gearfifth").exists()


class Writer(Capture):
    def write(self, data):
        self.packets.append(json.loads(data))
        self.changed.set()

    async def drain(self):
        pass


async def test_jsonl_transport_order_unique_ids_and_bounded_input(setup):
    home, _, _ = setup
    for raw in (
        b'{"id":true,"method":"status","params":{}}\n',
        b'{"id":1,"method":"status","params":{"bad":NaN}}\n',
        b"{}\n",
        b"x" * (MAX_REQUEST + 2) + b"\n",
    ):
        reader = asyncio.StreamReader(limit=MAX_REQUEST + 1)
        writer = Writer()
        reader.feed_data(raw)
        reader.feed_eof()
        await serve(reader, writer, home=home)
        assert len(writer.packets) == 1
        assert writer.packets[0]["id"] is None and "error" in writer.packets[0]
    reader, writer = asyncio.StreamReader(), Writer()
    reader.feed_data(b'{"id":1,"method":"status","params":{}}\n' * 2)
    reader.feed_eof()
    await serve(reader, writer, home=home)
    assert any(
        packet.get("id") is None and "already been used" in packet["error"]["message"]
        for packet in writer.packets
    )
    assert not (home / ".gearfifth").exists()


async def test_stdio_process_help_and_open_validation_are_hermetic(setup):
    home, workspace, _ = setup
    env = {**os.environ, "HOME": str(home)}
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "gearfifth.server",
        cwd=workspace,
        env=env,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    process.stdin.write(
        json.dumps(
            {"id": 1, "method": "open", "params": {"workspace": str(workspace), "mode": "invalid"}}
        ).encode()
        + b"\n"
    )
    await process.stdin.drain()
    response = json.loads(await asyncio.wait_for(process.stdout.readline(), 5))
    assert response["id"] == 1 and response["error"]["code"] == "invalid_arguments"
    process.stdin.write(b'{"id":2,"method":"close","params":{}}\n')
    await process.stdin.drain()
    response = json.loads(await asyncio.wait_for(process.stdout.readline(), 5))
    assert response == {"id": 2, "result": {"closed": True}}
    assert await asyncio.wait_for(process.wait(), 3) == 0
    assert await process.stderr.read() == b""
    assert not (home / ".gearfifth").exists()


async def test_local_commands_reuse_parser_and_bound_details_without_model_requests(setup):
    _, workspace, _ = setup
    server, _ = make_server(setup, [])
    await server.dispatch("open", {"workspace": str(workspace)})
    try:
        result = await server.dispatch("command", {"text": "/help"})
        assert result["continue"] and "/memory" in result["text"] and "/team" in result["text"]
        result = await server.dispatch("command", {"text": "/mode plan"})
        assert "plan mode" in result["text"] and server.runtime.agent.mode == "plan"
        result = await server.dispatch("command", {"text": "/status"})
        assert "plan mode" in result["text"] and "workspace" in result["text"]
        # A command that went says in one line where its job is now.
        result = await server.dispatch("command", {"text": "/rewind"})
        assert result["text"] == (
            "/rewind is now part of /undo: /undo list, then a number and 'conversation'.\n"
        )
        event = server.runtime.session.append(
            {
                "type": "helper_tool_finished",
                "parent_call_id": "helper",
                "call": {"id": "read", "name": "read", "arguments": {"path": "fixture"}},
                "result": {"call_id": "read", "status": "success", "output": "λ" * 200_000},
            }
        )
        result = await server.dispatch("command", {"text": "/details"})
        assert result["text"] == "No task yet.\n"  # what the last task did: none ran
        result = await server.dispatch("command", {"text": f"/details before {event['seq'] + 1}"})
        assert "subagent helper" in result["text"] and not result["truncated"]
        result = await server.dispatch("command", {"text": f"/details {event['seq']}"})
        assert "Next page:" in result["text"] and len(result["text"].encode()) <= 256 * 1024
        result = await server.dispatch("command", {"text": "/quit"})
        assert not result["continue"]
        assert server.runtime.provider.requests() == []
        with pytest.raises(GearFifthError):
            await server.dispatch("command", {"text": "/help\n/mode build"})
    finally:
        await server.close()


async def test_command_output_shows_text_like_the_approval_question_unchanged(setup):
    # The clients ask their questions in their own dialogs, so command output never
    # shows one, and a file line that reads like the question is shown as written.
    _, workspace, _ = setup
    server, _ = make_server(setup, [])
    await server.dispatch("open", {"workspace": str(workspace)})
    try:
        line = 'prompt = "Allow? [y/N]"  allow?' + chr(0xA0) + "[y yes / n no]"
        event = server.runtime.session.append(
            {
                "type": "helper_tool_finished",
                "parent_call_id": "helper",
                "call": {"id": "read", "name": "read", "arguments": {"path": "fixture"}},
                "result": {"call_id": "read", "status": "success", "output": line},
            }
        )
        result = await server.dispatch("command", {"text": f"/details {event['seq']}"})
        assert line in result["text"] and "\\[" not in result["text"]
    finally:
        await server.close()


async def test_clients_switch_ask_auto_and_sandbox_with_commands_and_status_shows_it(setup):
    from test_core_approval import isolation_problem

    _, workspace, _ = setup
    server, _ = make_server(setup, [])
    await server.dispatch("open", {"workspace": str(workspace)})
    try:
        reason = await isolation_problem(workspace)
        result = await server.dispatch("command", {"text": "/auto"})
        status = await server.dispatch("status", {})
        assert result["text"].startswith("Auto: runs on this computer without asking")
        assert status["approval"] == "auto" and status["enforcement"] == {"kind": "host"}
        result = await server.dispatch("command", {"text": "/sandbox"})
        status = await server.dispatch("status", {})
        if reason is None:
            assert result["text"].startswith("Sandbox: runs without asking inside the folder's")
            assert status["approval"] == "auto" and status["enforcement"]["kind"] == "os"
            assert status["enforcement"]["network"] is True
        else:
            assert result["text"].startswith("Sandbox is not available: ")
        result = await server.dispatch("command", {"text": "/ask"})
        assert result["text"].startswith("Ask: asks before every change or command.")
        status = await server.dispatch("status", {})
        assert status["approval"] == "remember" and status["enforcement"] == {"kind": "host"}
        assert server.runtime.provider.requests() == []
    finally:
        await server.close()


async def test_local_command_new_cancel_event_remains_connected_to_cancel_request(setup):
    _, workspace, _ = setup
    server, _ = make_server(setup, [])
    await server.dispatch("open", {"workspace": str(workspace)})
    started = asyncio.Event()
    received = []

    async def compact(*, cancel, focus):
        received.append((cancel, focus))
        started.set()
        await cancel.wait()
        raise GearFifthError("cancelled", "Compaction cancelled")

    server.runtime.agent.compact = compact
    pending = asyncio.create_task(server.dispatch("command", {"text": "/compact keep API changes"}))
    await asyncio.wait_for(started.wait(), 1)
    assert (await server.dispatch("cancel", {}))["cancelled"]
    result = await asyncio.wait_for(pending, 1)
    assert received[0][0].is_set() and received[0][1] == "keep API changes"
    assert "Compaction cancelled" in result["text"]
    assert not server.runtime.provider.requests()
    await server.close()


async def test_resolve_resume_and_fork_retain_saved_workspace_and_policy(setup):
    home, workspace, config = setup
    (home / ".gearfifth").mkdir()
    (home / ".gearfifth/config.toml").write_text(
        'provider="openai-compatible"\nmodel="offline"\nendpoint="http://127.0.0.1:9191/v1"\napproval="always"\nmode="plan"\n'
    )
    request = resolve_open({"workspace": str(workspace)}, home=home)
    model = request["config"]["model"]

    def provider(*_, **__):
        result = ScriptedProvider([text_reply("done")])
        result.info = lambda: model.copy()
        return result

    injected = RuntimeFactories(provider=provider)
    original = await open_runtime(**request, factories=injected)
    await original.send("Remember this session")
    identifier = original.session.id
    await original.close()
    parent_path = home / ".gearfifth/sessions" / f"{identifier}.jsonl"
    saved = parent_path.read_bytes()
    other = home / "other"
    other.mkdir()
    for do_fork in (False, True):
        request = resolve_open(
            {"workspace": str(other), "session_id": identifier, "fork": do_fork, "mode": "build"},
            home=home,
        )
        assert request["workspace"] == workspace
        assert request["config"]["approval"] == "always"
        runtime = await open_runtime(**request, factories=injected)
        assert runtime.agent.mode == "build"
        assert runtime.workspace == workspace
        await runtime.close()
    assert parent_path.read_bytes().startswith(saved)
    assert len(list(parent_path.parent.glob("*.jsonl"))) == 2
    before = parent_path.read_bytes()
    with pytest.raises(GearFifthError, match="ask less"):
        resolve_open(
            {
                "workspace": str(other),
                "session_id": identifier,
                "approval": "remember",
                "fork": True,
            },
            home=home,
        )
    assert parent_path.read_bytes() == before


async def test_resume_will_not_forward_credentials_to_different_saved_host(setup):
    home, workspace, config = setup
    config["model"] = {
        "provider": "anthropic",
        "model": "fixture",
        "endpoint": "https://saved.example/v1",
    }
    provider = ScriptedProvider([text_reply("saved")])
    provider.info = lambda: config["model"].copy()
    runtime = await open_runtime(
        config,
        workspace,
        home=home,
        factories=RuntimeFactories(provider=lambda *_args, **_kwargs: provider),
    )
    await runtime.send("Remember")
    identifier = runtime.session.id
    await runtime.close()
    (home / ".gearfifth/config.toml").write_text(
        'provider="anthropic"\nmodel="fixture"\nendpoint="https://configured.example/v1"\napi_key_env="PRIVATE_PROVIDER_KEY"\n'
    )
    with pytest.raises(GearFifthError, match="differ from your configuration"):
        resolve_open({"workspace": str(workspace), "session_id": identifier}, home=home)
    resolved = resolve_open(
        {"workspace": str(workspace), "session_id": identifier, "api_key_env": "SAVED_HOST_KEY"},
        home=home,
    )
    assert resolved["config"]["api_key_env"] == "SAVED_HOST_KEY"


async def test_real_stdio_task_streams_events_and_native_fixture_usage(setup):
    home, workspace, _ = setup
    requests = []

    async def model(reader, writer):
        header = await reader.readuntil(b"\r\n\r\n")
        headers = dict(line.split(b":", 1) for line in header.split(b"\r\n")[1:] if b":" in line)
        size = int(
            next(value for key, value in headers.items() if key.lower() == b"content-length")
        )
        requests.append(json.loads(await reader.readexactly(size)))
        body = (
            "data: "
            + json.dumps(
                {
                    "choices": [
                        {"delta": {"content": "Offline stdio answer"}, "finish_reason": "stop"}
                    ],
                    "usage": {"prompt_tokens": 17, "completion_tokens": 4},
                }
            )
            + "\n\ndata: [DONE]\n\n"
        ).encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: "
            + str(len(body)).encode()
            + b"\r\nConnection: close\r\n\r\n"
            + body
        )
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    listener = await asyncio.start_server(model, "127.0.0.1", 0)
    endpoint = f"http://127.0.0.1:{listener.sockets[0].getsockname()[1]}/v1"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "gearfifth.server",
        cwd=workspace,
        env={**os.environ, "HOME": str(home)},
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    notifications = []

    async def request(identifier, method, params):
        process.stdin.write(
            json.dumps({"id": identifier, "method": method, "params": params}).encode() + b"\n"
        )
        await process.stdin.drain()
        async with asyncio.timeout(5):
            while True:
                raw = await process.stdout.readline()
                assert raw, await process.stderr.read()
                packet = json.loads(raw)
                if packet.get("id") == identifier:
                    assert "error" not in packet, packet
                    return packet["result"]
                notifications.append(packet)

    try:
        opened = await request(
            1,
            "open",
            {
                "workspace": str(workspace),
                "provider": "openai-compatible",
                "model": "offline-fixture",
                "endpoint": endpoint,
                "mode": "plan",
            },
        )
        assert opened["mode"] == "plan"
        assert opened["model"] == {"provider": "openai-compatible", "model": "offline-fixture"}
        report = await request(2, "send", {"text": "Answer briefly"})
        assert report["stop"] == "completed" and report["final_text"] == "Offline stdio answer"
        assert report["usage"]["input_tokens"] == 17 and report["usage"]["output_tokens"] == 4
        assert report["usage"]["coverage"] == {"attempts": 1, "incomplete_attempts": 0}
        assert any(
            packet.get("event", {}).get("type") == "assistant_delta" for packet in notifications
        )
        assert any(
            packet.get("event", {}).get("kind", {}).get("type") == "assistant_message"
            for packet in notifications
        )
        history = await request(3, "history", {})
        assert [item["role"] for item in history["items"]] == ["user", "assistant"]
        help_result = await request(4, "command", {"text": "/help"})
        assert "/mode" in help_result["text"] and len(requests) == 1
        assert (await request(5, "close", {}))["closed"]
        assert await asyncio.wait_for(process.wait(), 3) == 0
        assert await process.stderr.read() == b""
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
        listener.close()
        await listener.wait_closed()


async def test_eof_refuses_pending_approval_and_releases_session_lock(setup):
    home, workspace, config = setup
    reader, writer = asyncio.StreamReader(), Writer()

    async def factory(**kwargs):
        return await open_runtime(
            **kwargs,
            factories=factories(
                [
                    tool_reply("write1", "write", {"path": "new.txt", "content": "no"}),
                    text_reply("stopped"),
                ]
            ),
        )

    def resolver(_params, *, home):
        return {"config": config, "workspace": workspace, "home": home}

    serving = asyncio.create_task(
        serve(reader, writer, home=home, factory=factory, resolver=resolver)
    )
    reader.feed_data(b'{"id":1,"method":"open","params":{}}\n')
    opened = await writer.until(lambda packet: packet.get("id") == 1)
    identifier = opened["result"]["session_id"]
    reader.feed_data(b'{"id":2,"method":"send","params":{"text":"Save"}}\n')
    await writer.until(lambda packet: "approval" in packet)
    reader.feed_eof()
    await asyncio.wait_for(serving, 3)
    assert not (workspace / "new.txt").exists()
    resumed = await open_runtime(
        config,
        workspace,
        home=home,
        session_id=identifier,
        action="resume",
        factories=factories([]),
    )
    await resumed.close()


async def test_oversized_reply_has_explicit_error_and_connection_can_close(setup, monkeypatch):
    from gearfifth import server as server_module

    home, _, _ = setup
    monkeypatch.setattr(server_module, "MAX_RESPONSE", 1024)
    reader, writer = asyncio.StreamReader(), Writer()
    closed = []

    class OversizedRuntime:
        def status(self):
            return {"large": "x" * 2048}

        async def close(self):
            closed.append(True)

    async def factory(**kwargs):
        return OversizedRuntime()

    serving = asyncio.create_task(
        serve(reader, writer, home=home, factory=factory, resolver=lambda params, **kwargs: {})
    )
    reader.feed_data(b'{"id":1,"method":"open","params":{}}\n')
    response = await writer.until(lambda packet: packet.get("id") == 1)
    assert response["error"]["code"] == "output_limit"
    assert response["error"]["side_effect"] == "possible"
    reader.feed_data(b'{"id":2,"method":"close","params":{}}\n')
    await asyncio.wait_for(serving, 3)
    assert closed == [True]
    assert any(
        packet.get("id") == 2 and packet.get("result", {}).get("closed")
        for packet in writer.packets
    )


async def test_model_numbers_from_a_listing_work_in_the_next_server_command(tmp_path):
    """Clients send each line as its own command; /model NUMBER uses the last listing."""
    from loopback_models import ModelServer, reply

    from gearfifth.config import load_config

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()

    class Named(ScriptedProvider):
        def __init__(self, config):
            super().__init__([text_reply("Done")])
            self.selection = dict(config["model"])

        def info(self):
            return {key: self.selection.get(key, "") for key in ("provider", "model", "endpoint")}

    listing = {("GET", "/v1/models"): reply(200, {"data": [{"id": "alpha"}, {"id": "beta"}]})}
    async with ModelServer(listing) as models:
        (home / ".gearfifth/config.toml").write_text(
            f'model = "local/alpha"\n[providers.local]\nendpoint = "{models.url}/v1"\n'
        )
        config = load_config(workspace, home=home)

        async def factory(**request):
            return await open_runtime(
                request["config"],
                request["workspace"],
                home=home,
                factories=RuntimeFactories(provider=lambda settings, **_: Named(settings)),
            )

        async def emit(_packet):
            pass

        server = JsonServer(
            emit,
            home=home,
            factory=factory,
            resolver=lambda *_a, **_k: {"config": config, "workspace": workspace},
        )
        await server.dispatch("open", {})
        try:
            listed = await server.dispatch("command", {"text": "/model"})
            assert "  2. local/beta" in listed["text"]
            picked = await server.dispatch("command", {"text": "/model 2"})
            assert picked["text"].startswith("Switched to local/beta.")
            assert server.runtime.config["model"]["model"] == "beta"
        finally:
            await server.close()


async def test_a_client_that_opens_a_session_on_auto_is_told_before_the_first_task(tmp_path):
    """Desktop, VS Code and ACP show the open reply's warnings and notices: on Auto the
    warnings carry its line, in Sandbox mode the notices carry the Sandbox line."""
    from test_core_approval import isolation_problem

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    reason = await isolation_problem(workspace)
    if reason is not None:
        pytest.skip(f"OS command isolation is unavailable here: {reason}")
    (home / ".gearfifth/config.toml").write_text(
        'provider="openai-compatible"\nmodel="fixture"\nendpoint="http://127.0.0.1:9/v1"\n'
    )

    def server(replies, sent):
        provider = ScriptedProvider(replies)

        async def factory(**request):
            return await open_runtime(
                **request, factories=RuntimeFactories(provider=lambda *_a, **_k: provider)
            )

        async def emit(packet):
            sent.append(packet)

        return JsonServer(emit, home=home, factory=factory)

    first = server([], [])
    opened = await first.dispatch("open", {"workspace": str(workspace), "mode": "build"})
    assert opened["approval"] == "remember" and opened["warnings"] == []
    switched = await first.dispatch("command", {"text": "/auto"})
    line = switched["text"].strip()
    assert line.startswith("Auto: runs on this computer without asking")
    await first.close()
    sent = []
    again = server(
        [tool_reply("c1", "shell", {"command": "touch made.txt"}), text_reply("ok")], sent
    )
    try:
        status = await again.dispatch(
            "open", {"workspace": str(workspace), "session_id": opened["session_id"]}
        )
        assert status["approval"] == "auto" and status["warnings"] == [line]
        # The line is said once, at open; later status replies keep the field only.
        assert (await again.dispatch("status", {}))["warnings"] == []
    finally:
        await again.close()
    # A new session opened in Sandbox mode says its line among the notices, once.
    fresh = server([], [])
    try:
        status = await fresh.dispatch(
            "open",
            {"workspace": str(workspace), "sandbox": "workspace", "sandbox_network": True},
        )
        assert status["enforcement"]["kind"] == "os" and status["enforcement"]["network"]
        assert status["warnings"] == []
        assert status["notices"] == [
            "Sandbox has the network on; --sandbox-network is no longer needed.",
            approval_line({**status, "previous": status}),
        ]
        assert status["notices"][1].startswith("Sandbox: runs without asking inside the ")
        assert (await fresh.dispatch("status", {}))["notices"] == []
    finally:
        await fresh.close()


# Where no sandbox starts, as on a Linux without bubblewrap 0.12.0 or newer.
NO_SANDBOX = "no sandbox starts on this computer"
STAYS_ON_ASK = (
    f"Sandbox is not available: {NO_SANDBOX}. This session continues on Ask, "
    "with commands on this machine (no sandbox)."
)


def without_os_isolation(monkeypatch):
    """Make this computer one where Sandbox mode cannot be reached: no OS isolation starts."""
    from gearfifth.execution import Executor

    start = Executor.__init__

    def refuse(self, workspace, enforcement=None):
        if (enforcement or {}).get("kind") == "os":
            raise GearFifthError("isolation_unavailable", NO_SANDBOX)
        start(self, workspace, enforcement)

    monkeypatch.setattr(Executor, "__init__", refuse)


def was_in_the_sandbox(runtime):
    """Record in the session's journal a switch into the sandbox, made where it started:
    Auto inside the OS sandbox, as Gear Fifth 0.3.0 saved it, which is Sandbox mode."""
    from gearfifth.execution import sandbox_isolation

    host = {"kind": "host"}
    runtime.session.append(
        {
            "type": "policy_changed",
            "revision": 1,
            "by": "user",
            "summary": "Switched to Auto",
            "approval": "auto",
            "enforcement": sandbox_isolation(host),
            "previous": {"approval": "remember", "enforcement": host},
        }
    )


async def test_a_client_that_opens_a_session_where_the_sandbox_is_unavailable_is_told_why(
    tmp_path, monkeypatch
):
    """Where no sandbox starts, /sandbox, the open reply of a session that was in the
    sandbox and an open in Sandbox mode each say why; such a session stays on Ask on this
    machine, as it says. Auto needs no sandbox there."""
    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        'provider="openai-compatible"\nmodel="fixture"\nendpoint="http://127.0.0.1:9/v1"\n'
    )
    without_os_isolation(monkeypatch)

    def server():
        provider = ScriptedProvider([])

        async def factory(**request):
            return await open_runtime(
                **request, factories=RuntimeFactories(provider=lambda *_a, **_k: provider)
            )

        async def emit(packet):
            pass

        return JsonServer(emit, home=home, factory=factory)

    first = server()
    try:
        opened = await first.dispatch("open", {"workspace": str(workspace), "mode": "build"})
        assert opened["approval"] == "remember" and opened["warnings"] == []
        switched = await first.dispatch("command", {"text": "/sandbox"})
        assert switched["text"] == f"Sandbox is not available: {NO_SANDBOX}. Still on Ask.\n"
        assert (await first.dispatch("status", {}))["approval"] == "remember"
        switched = await first.dispatch("command", {"text": "/auto"})
        assert switched["text"].startswith("Auto: runs on this computer without asking")
        await first.dispatch("command", {"text": "/ask"})
        was_in_the_sandbox(first.runtime)
    finally:
        await first.close()
    again = server()
    try:
        status = await again.dispatch(
            "open", {"workspace": str(workspace), "session_id": opened["session_id"]}
        )
        assert status["approval"] == "remember" and status["enforcement"] == {"kind": "host"}
        assert status["warnings"] == [STAYS_ON_ASK]
    finally:
        await again.close()
    # A new session asked to open in Sandbox mode is not opened without the sandbox.
    fresh = server()
    try:
        with pytest.raises(GearFifthError) as refused:
            await fresh.dispatch("open", {"workspace": str(workspace), "sandbox": "workspace"})
        assert (refused.value.code, refused.value.message) == ("isolation_unavailable", NO_SANDBOX)
    finally:
        await fresh.close()


@pytest.mark.parametrize("where", ["open", "mode", "resume"])
async def test_a_protocol_request_for_ask_mode_selects_plan_and_says_so_once(tmp_path, where):
    """Ask mode, of 0.3.0, is part of Plan: open, mode and a saved Ask session give Plan."""
    from gearfifth.modes import ASK_IN_PLAN

    home, workspace = tmp_path / "home", tmp_path / "workspace"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        'provider="openai-compatible"\nmodel="fixture"\nendpoint="http://127.0.0.1:9/v1"\n'
    )

    async def factory(**request):
        return await open_runtime(
            **request, factories=RuntimeFactories(provider=lambda *_a, **_k: ScriptedProvider([]))
        )

    async def emit(packet):
        pass

    server = JsonServer(emit, home=home, factory=factory)
    settings = {"workspace": str(workspace), **({"mode": "ask"} if where == "open" else {})}
    if where == "resume":
        opened = await server.dispatch("open", settings)
        await server.close()
        log = home / ".gearfifth/sessions" / f"{opened['session_id']}.jsonl"
        lines = log.read_text().splitlines()
        first = json.loads(lines[0])
        first["kind"]["mode"] = "ask"
        log.write_text("\n".join([json.dumps(first), *lines[1:]]) + "\n")
        settings["session_id"] = opened["session_id"]
        server = JsonServer(emit, home=home, factory=factory)
    try:
        status = await server.dispatch("open", settings)
        if where == "mode":
            assert status["mode"] == "build" and ASK_IN_PLAN not in status["notices"]
            status = await server.dispatch("mode", {"mode": "ask"})
        assert status["mode"] == "plan" and server.runtime.agent.mode == "plan"
        assert status["notices"].count(ASK_IN_PLAN) == 1, status["notices"]
        assert ASK_IN_PLAN not in status["warnings"]
        # Said once: a later reply does not carry it again.
        later = await server.dispatch("status", {})
        assert later["mode"] == "plan" and ASK_IN_PLAN not in later["notices"]
    finally:
        await server.close()


def resuming_server(setup, replies=()):
    home, workspace, config = setup
    capture = Capture()

    async def factory(**kwargs):
        return await open_runtime(**kwargs, factories=factories(list(replies)))

    def resolver(params, *, home):
        return {
            "config": config,
            "workspace": workspace,
            "home": home,
            **(
                {"session_id": params["session_id"], "action": "resume"}
                if "session_id" in params
                else {}
            ),
        }

    return JsonServer(capture.emit, home=home, factory=factory, resolver=resolver), capture


async def interrupted_session(setup) -> str:
    """A session whose last command started and never finished, as after a crash."""
    _, workspace, _ = setup
    server, _ = resuming_server(setup)
    opened = await server.dispatch("open", {"workspace": str(workspace)})
    server.runtime.session.append(
        {
            "type": "tool_started",
            "call_id": "call-sleep",
            "tool": "shell",
            "fingerprint": "f",
            "effects": ["execute"],
            "summary": "Run: sleep 5; echo hi > out.txt",
        }
    )
    await server.close()
    return opened["session_id"]


async def test_an_unknown_outcome_stays_listed_until_a_client_reports_it_shown(setup):
    _, workspace, _ = setup
    identifier = await interrupted_session(setup)
    listed = []
    for _ in range(2):  # resumed, but no client showed it: listed again
        server, _ = resuming_server(setup)
        status = await server.dispatch(
            "open", {"workspace": str(workspace), "session_id": identifier}
        )
        listed.append([action["call_id"] for action in status["uncertain"]])
        await server.close()
    assert listed == [["call-sleep"], ["call-sleep"]]
    server, capture = resuming_server(setup)
    await server.dispatch("open", {"workspace": str(workspace), "session_id": identifier})
    reported = await server.dispatch("acknowledge", {"uncertain": ["call-sleep", "unknown-id"]})
    assert reported == {"acknowledged": ["call-sleep"], "uncertain": []}
    assert (await server.dispatch("status", {}))["uncertain"] == []
    assert any(
        (packet.get("event", {}).get("kind") or {}).get("type") == "action_outcome_unknown"
        for packet in capture.packets
    )
    with pytest.raises(GearFifthError):
        await server.dispatch("acknowledge", {"uncertain": "call-sleep"})
    await server.close()
    server, _ = resuming_server(setup)
    status = await server.dispatch("open", {"workspace": str(workspace), "session_id": identifier})
    assert status["uncertain"] == []
    await server.close()


async def test_approval_packets_carry_the_terminal_exact_action_text(setup):
    _, workspace, _ = setup
    content = "echo safe\rrm -rf ~/work \x1b[2K‮exe.txt"
    server, capture = make_server(
        setup,
        [tool_reply("w1", "write", {"path": "run.sh", "content": content}), text_reply("no")],
    )
    await server.dispatch("open", {"workspace": str(workspace)})
    pending = asyncio.create_task(server.dispatch("send", {"text": "Write"}))
    approval = (await capture.until(lambda packet: "approval" in packet))["approval"]
    display = approval["display"]
    assert "+echo safe\\x0drm -rf ~/work \\x1b[2K\\u{202e}exe.txt" in display["summary"]
    assert not any(char in display["summary"] for char in ("\r", "\x1b", "‮"))
    assert display["notice"] == "Control characters are shown as escapes in this exact action."
    await server.dispatch("cancel", {})
    await pending
    await server.close()


async def test_every_question_is_closed_on_the_stream_when_it_stops_being_open(setup):
    _, workspace, _ = setup
    server, capture = make_server(
        setup,
        [
            tool_reply("w1", "write", {"path": "a.txt", "content": "a"}),
            tool_reply("w2", "write", {"path": "b.txt", "content": "b"}),
            text_reply("done"),
        ],
    )
    await server.dispatch("open", {"workspace": str(workspace)})
    pending = asyncio.create_task(server.dispatch("send", {"text": "Write two"}))
    first = (await capture.until(lambda packet: "approval" in packet))["approval"]
    await server.dispatch(
        "approve", {"request_id": first["request_id"], "response": {"decision": "approve"}}
    )

    def closed(identifier):
        return lambda packet: (
            packet.get("event")
            == {
                "type": "approval_closed",
                "request_id": identifier,
            }
        )

    await capture.until(closed(first["request_id"]))
    second = (
        await capture.until(
            lambda packet: (
                "approval" in packet and packet["approval"]["request_id"] != first["request_id"]
            )
        )
    )["approval"]
    await server.dispatch("cancel", {})  # withdrawn by Stop, never answered
    await capture.until(closed(second["request_id"]))
    await pending
    await server.close()


async def test_a_team_workers_question_is_closed_on_the_parent_stream(tmp_path):
    from test_core import setup as core_setup
    from test_teams import edits, tasks, workers

    agent, _, session, workspace, _ = core_setup(tmp_path, [], teams={"enabled": True})
    (workspace / "a.py").write_text("a = 1\n")
    workers(agent, edits("a.py", "1", "2"))
    packets = []

    answers = []

    async def emit(packet):
        packets.append(packet)
        if "approval" in packet:
            identifier = packet["approval"]["request_id"]
            answer = {
                "request_id": identifier,
                "response": {"decision": "approve", "scope": "once"},
            }
            answers.append(asyncio.create_task(server.dispatch("approve", answer)))

    server = JsonServer(emit)
    agent.event_sink = server._event
    agent.approver = server._approval
    async with asyncio.timeout(10):
        result = await agent.run_team(tasks("a.py"))
    await asyncio.gather(*answers)
    assert result["state"] == "ready", result
    asked = [
        packet["approval"]["request_id"]
        for packet in packets
        if "approval" in packet and packet["approval"]["reason"].startswith("Team subagent")
    ]
    closed = [
        packet["event"]["request_id"]
        for packet in packets
        if (packet.get("event") or {}).get("type") == "approval_closed"
    ]
    assert asked and set(asked) <= set(closed)
    agent.close()
    session.close()


async def test_a_refused_answer_says_the_question_is_still_open_and_deny_needs_no_scope(setup):
    _, workspace, _ = setup
    home, _, config = setup
    config["approval"] = "always"  # offers only "once"
    server, capture = make_server(
        setup,
        [tool_reply("w1", "write", {"path": "new.txt", "content": "x"}), text_reply("ok")],
    )
    await server.dispatch("open", {"workspace": str(workspace)})
    pending = asyncio.create_task(server.dispatch("send", {"text": "Write"}))
    approval = (await capture.until(lambda packet: "approval" in packet))["approval"]
    assert approval["scopes"] == ["once"]
    identifier = approval["request_id"]
    for response in (
        {"decision": "reject"},
        {"decision": "approve", "scope": "session"},
        {"decision": ["approve"]},
        {"decision": "deny", "scope": "forever"},
        {"verdict": "approve"},
    ):
        with pytest.raises(GearFifthError) as refused:
            await server.dispatch("approve", {"request_id": identifier, "response": response})
        record = refused.value.to_dict()
        assert record["question_open"] is True and record["request_id"] == identifier
        assert "still open" in record["message"]
        assert identifier in server.approvals  # still open, and the client was told
    # A refusal that names a scope refuses this question only.
    accepted = await server.dispatch(
        "approve", {"request_id": identifier, "response": {"decision": "deny", "scope": "session"}}
    )
    assert accepted == {"accepted": True}
    report = await pending
    assert not (workspace / "new.txt").exists()
    assert any("declined" in line for line in report["unresolved"])
    with pytest.raises(GearFifthError) as late:
        await server.dispatch(
            "approve", {"request_id": identifier, "response": {"decision": "deny"}}
        )
    assert late.value.code == "approval_rejected" and "question_open" not in late.value.to_dict()
    await server.close()


async def test_approval_display_holds_the_terminal_overview_lines(setup):
    import io

    from gearfifth.presentation import Presenter

    _, workspace, _ = setup
    (workspace / "sub").mkdir()
    server, capture = make_server(
        setup,
        [tool_reply("s1", "shell", {"command": "echo `id`", "cwd": "sub"}), text_reply("no")],
    )
    await server.dispatch("open", {"workspace": str(workspace)})
    pending = asyncio.create_task(server.dispatch("send", {"text": "Run"}))
    approval = (await capture.until(lambda packet: "approval" in packet))["approval"]
    display = approval["display"]
    assert display["overview"] == ["Tool: shell · Effects: execute", "Directory: sub"]
    out = io.StringIO()
    presenter = Presenter(output=out)
    presenter.workspace = workspace
    presenter.approval(approval, interactive=False)
    shown = [line for line in out.getvalue().split("\n") if line and "allow?" not in line]
    assert shown == [*display["overview"], display["summary"]]
    await server.dispatch("cancel", {})
    await pending
    await server.close()


def test_approval_display_names_the_yes_of_the_question_in_the_terminal_s_words():
    """The VS Code panel and ACP editors label their yes as the terminal's box does."""
    from gearfifth.server import approval_display

    edit = {"call": {"name": "edit"}, "targets": [{"path": "a.txt", "access": "write"}]}
    shell = {"call": {"name": "shell"}}
    assert approval_display({"action": edit})["yes"] == "Yes"
    assert approval_display({"action": edit, "confirm": True})["yes"] == "Yes, change it"
    assert approval_display({"action": shell, "confirm": True})["yes"] == "Yes, run it"


async def test_resume_notices_are_the_terminal_lines(setup):
    from gearfifth.presentation import sanitize

    _, workspace, _ = setup
    server, _ = resuming_server(setup)
    opened = await server.dispatch("open", {"workspace": str(workspace)})
    server.runtime.session.append(
        {
            "type": "tool_started",
            "call_id": "call-red",
            "tool": "shell",
            "fingerprint": "f",
            "effects": ["execute"],
            "summary": "Run: printf '\x1b[31mred\rback'",
        }
    )
    await server.close()
    server, _ = resuming_server(setup)
    status = await server.dispatch(
        "open", {"workspace": str(workspace), "session_id": opened["session_id"]}
    )
    # cli.py prints output.warning(f"Action outcome unknown; not run again: {summary}"),
    # which Presenter.write passes through sanitize().
    assert status["resume_notices"] == [
        {
            "text": sanitize(
                "Action outcome unknown; not run again: Run: printf '\x1b[31mred\rback'"
            ),
            "call_id": "call-red",
        }
    ]
    await server.close()


@pytest.mark.parametrize("command", ["/memory set 1 Mine", "/memory forget 1"])
async def test_client_memory_commands_never_replace_a_newer_correction_unseen(setup, command):
    """V7-1: desktop and VS Code send /memory through `command`; one store per session."""
    from gearfifth.memory import MemoryStore

    home, workspace, _ = setup
    server, _ = make_server(setup, [])
    await server.dispatch("open", {"workspace": str(workspace)})
    other = MemoryStore(home, workspace)  # another session in the same folder
    try:
        await server.dispatch("command", {"text": "/memory add Freeze starts Monday."})
        await server.dispatch("command", {"text": "/memory show 1"})
        other.replace(1, 1, "Freeze moved to Wednesday.")
        result = await server.dispatch("command", {"text": command})
        assert "changed since it was last shown here" in result["text"]
        assert 'It now reads: "Freeze moved to Wednesday."' in result["text"]
        assert other.get(1)["text"] == "Freeze moved to Wednesday."
        # The structured memory action refuses a stale revision as well.
        with pytest.raises(GearFifthError):
            await server.dispatch("memory", {"action": "set", "id": 1, "revision": 1, "text": "x"})
    finally:
        await server.close()


async def test_a_session_does_not_open_with_a_denied_name_that_no_tool_has(setup):
    """V7-4 through the runtime every frontend opens."""
    home, workspace, config = setup
    config = {**config, "denied_tools": ["mcp__github__delete_repository"]}
    with pytest.raises(GearFifthError, match="is not a tool of this session"):
        await open_runtime(config=config, workspace=workspace, home=home, factories=factories([]))
    assert not list((home / ".gearfifth/sessions").glob("*.jsonl"))


async def test_history_marks_where_a_task_stopped_before_it_finished(setup):
    home, workspace, _ = setup
    replies = [text_reply("First answer"), text_reply("The report so fa")]
    server, _ = resuming_server(setup, replies)
    opened = await server.dispatch("open", {"workspace": str(workspace)})
    await server.dispatch("send", {"text": "First task"})
    await server.dispatch("send", {"text": "Write the report"})
    await server.close()
    # Gear Fifth stopped during the second task (its window closed, its process
    # ended): the log has the cut-off answer but not the task's end.
    path = home / ".gearfifth/sessions" / f"{opened['session_id']}.jsonl"
    lines = path.read_bytes().splitlines(True)
    assert json.loads(lines[-1])["kind"]["type"] == "turn_ended"
    path.write_bytes(b"".join(lines[:-1]))
    for _ in range(2):  # recorded by the first start, still shown by the next
        server, _ = resuming_server(setup)
        await server.dispatch(
            "open", {"workspace": str(workspace), "session_id": opened["session_id"]}
        )
        history = await server.dispatch("history", {})
        assert [(row["role"], row["text"], row.get("stopped")) for row in history["items"]] == [
            ("user", "First task", None),
            ("assistant", "First answer", None),
            ("user", "Write the report", None),
            ("assistant", "The report so fa", "Stopped before the task finished"),
        ]
        await server.close()
    # A task stopped by the person, or by closing the app's window, ended as cancelled.
    server, _ = resuming_server(setup)
    await server.dispatch("open", {"workspace": str(workspace), "session_id": opened["session_id"]})
    server.runtime.session.append({"type": "user_message", "text": "Stop at once"})
    server.runtime.session.append({"type": "turn_ended", "stop": "cancelled"})
    rows = (await server.dispatch("history", {}))["items"]
    assert (rows[-1]["text"], rows[-1]["stopped"]) == (
        "Stop at once",
        "Stopped before the task finished",
    )
    await server.close()


async def test_what_the_project_gives_is_a_notice_in_the_open_reply(setup):
    _, workspace, _ = setup
    (workspace / "AGENTS.md").write_text("Use tabs.\n")
    server, _ = make_server(setup, [])
    status = await server.dispatch("open", {"workspace": str(workspace)})
    line = (
        "From this project: AGENTS.md, text for the model that grants no permission "
        "(/status lists skills)"
    )
    assert status["notices"] == [line]
    assert line not in status["warnings"]
    await server.close()
