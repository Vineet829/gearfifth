"""ACP uses actual Gear Fifth sessions and policy; fixtures need no network or model."""

import asyncio
import copy
import json
import sys

import pytest
from test_runtime_server import Writer

from gearfifth.acp import AcpConnection, check_mcp
from gearfifth.acp_content import EventAdapter, prompt_text, stop_reason
from gearfifth.acp_transport import serve
from gearfifth.config import default_config
from gearfifth.protocol import GearFifthError
from gearfifth.providers.scripted import ScriptedProvider, text_reply, tool_reply
from gearfifth.runtime import RuntimeFactories, open_runtime
from gearfifth.server import JsonServer


class Client:
    def __init__(self, tmp_path, replies):
        self.home, self.workspace = tmp_path / "home", tmp_path / "project"
        self.home.mkdir()
        self.workspace.mkdir()
        self.config = default_config()
        self.config.update(mode="build", model={"provider": "scripted", "model": "scripted-model"})
        self.providers, self.packets = [], []
        self.replies = replies
        self.changed = asyncio.Event()
        self.connection = AcpConnection(
            self.emit, home=self.home, factory=self.factory, resolver=self.resolve
        )

    async def emit(self, packet):
        self.packets.append(packet)
        self.changed.set()

    def resolve(self, params, **kwargs):
        return {
            "config": copy.deepcopy(self.config),
            "workspace": self.workspace,
            "home": self.home,
            "session_id": params.get("session_id"),
            "action": "resume" if params.get("session_id") else "new",
        }

    async def factory(self, **kwargs):
        provider = ScriptedProvider(self.replies)
        self.providers.append(provider)
        return await open_runtime(
            **kwargs, factories=RuntimeFactories(provider=lambda *args, **kw: provider)
        )

    async def open(self):
        await self.connection.dispatch("initialize", {"protocolVersion": 1})
        return await self.connection.dispatch(
            "session/new", {"cwd": str(self.workspace), "mcpServers": []}
        )

    async def wait_for(self, predicate):
        async with asyncio.timeout(3):
            while True:
                self.changed.clear()
                match = next((packet for packet in self.packets if predicate(packet)), None)
                if match is not None:
                    return match
                await self.changed.wait()


def prompt(identifier, text):
    return {"sessionId": identifier, "prompt": [{"type": "text", "text": text}]}


async def test_initialize_and_session_modes_do_not_make_model_requests(tmp_path):
    client = Client(tmp_path, [])
    connection = client.connection
    try:
        with pytest.raises(GearFifthError, match="Initialize"):
            await connection.dispatch(
                "session/new", {"cwd": str(client.workspace), "mcpServers": []}
            )
        negotiated = await connection.dispatch(
            "initialize",
            {"protocolVersion": 2, "clientCapabilities": {"fs": {"readTextFile": False}}},
        )
        assert negotiated["protocolVersion"] == 1 and negotiated["agentCapabilities"]["loadSession"]
        opened = await connection.dispatch(
            "session/new", {"cwd": str(client.workspace), "mcpServers": []}
        )
        identifier = opened["sessionId"]
        assert {mode["id"] for mode in opened["modes"]["availableModes"]} == {
            "plan",
            "build",
            "tdd",
        }
        assert (
            await connection.dispatch(
                "session/set_mode", {"sessionId": identifier, "modeId": "plan"}
            )
            == {}
        )
        assert connection.sessions[identifier].backend.runtime.agent.mode == "plan"
        assert not client.providers[0].requests()
        assert any(
            p.get("params", {}).get("update", {}).get("currentModeId") == "plan"
            for p in client.packets
        )
        with pytest.raises(GearFifthError):
            await connection.dispatch("initialize", {"protocolVersion": 1})
    finally:
        await connection.close()


async def test_set_mode_ask_selects_plan_and_says_that_ask_mode_is_part_of_plan(tmp_path):
    """An editor that kept Ask mode from 0.3.0 gets Plan, and one line that says why."""
    from gearfifth.modes import ASK_IN_PLAN

    client = Client(tmp_path, [])
    try:
        identifier = (await client.open())["sessionId"]
        changed = await client.connection.dispatch(
            "session/set_mode", {"sessionId": identifier, "modeId": "ask"}
        )
        assert changed == {}
        assert client.connection.sessions[identifier].backend.runtime.agent.mode == "plan"
        updates = [packet["params"]["update"] for packet in client.packets if "params" in packet]
        assert [update.get("currentModeId") for update in updates if "currentModeId" in update] == [
            "plan"
        ]
        said = [update["content"]["text"] for update in updates if "content" in update]
        assert said == [f"Gear Fifth: {ASK_IN_PLAN}\n"]
    finally:
        await client.connection.close()


@pytest.mark.parametrize(
    "choice,changed", [("allow-once", True), ("deny", False), ("forged-option", False)]
)
async def test_exact_tool_permission_is_required_and_streaming_is_not_duplicated(
    tmp_path, choice, changed
):
    client = Client(
        tmp_path,
        [
            tool_reply("write-a", "write", {"path": "a.txt", "content": "hello"}),
            text_reply("Finished once"),
        ],
    )
    identifier = (await client.open())["sessionId"]
    task = asyncio.create_task(
        client.connection.dispatch("session/prompt", prompt(identifier, "Write a file"))
    )
    try:
        request = await client.wait_for(lambda p: p.get("method") == "session/request_permission")
        assert not (client.workspace / "a.txt").exists()
        assert request["params"]["sessionId"] == identifier
        assert request["params"]["toolCall"]["rawInput"]["call"]["arguments"]["path"] == str(
            client.workspace / "a.txt"
        )
        client.connection.respond(
            {
                "id": "unknown",
                "result": {"outcome": {"outcome": "selected", "optionId": "allow-once"}},
            }
        )
        assert not task.done()
        client.connection.respond(
            {
                "id": request["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": choice}},
            }
        )
        assert (await asyncio.wait_for(task, 3))["stopReason"] == "end_turn"
        assert (client.workspace / "a.txt").exists() == changed
        updates = [
            p["params"]["update"] for p in client.packets if p.get("method") == "session/update"
        ]
        assert (
            "".join(
                u["content"]["text"] for u in updates if u["sessionUpdate"] == "agent_message_chunk"
            )
            == "Finished once"
        )
        assert any(
            u["sessionUpdate"] == "tool_call_update"
            and u["status"] == ("completed" if changed else "failed")
            for u in updates
        )
        assert not client.connection.permissions
    finally:
        await client.connection.close()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("operation", ["session/cancel", "session/set_mode", "session/close"])
async def test_control_interrupts_pending_permission_and_preserves_session(tmp_path, operation):
    client = Client(
        tmp_path,
        [
            tool_reply("write-a", "write", {"path": "a", "content": "not approved"}),
            text_reply("Next task"),
        ],
    )
    identifier = (await client.open())["sessionId"]
    backend = client.connection.sessions[identifier].backend
    task = asyncio.create_task(
        client.connection.dispatch("session/prompt", prompt(identifier, "Write"))
    )
    try:
        await client.wait_for(lambda p: p.get("method") == "session/request_permission")
        params = {"sessionId": identifier}
        if operation == "session/set_mode":
            params["modeId"] = "plan"
        await asyncio.wait_for(client.connection.dispatch(operation, params), 3)
        assert (await asyncio.wait_for(task, 3))["stopReason"] == "cancelled"
        assert not (client.workspace / "a").exists() and not client.connection.permissions
        assert backend.runtime.session.path.exists()
        if operation != "session/close":
            result = await client.connection.dispatch("session/prompt", prompt(identifier, "Next"))
            assert result["stopReason"] == "end_turn"
        else:
            assert identifier not in client.connection.sessions
    finally:
        await client.connection.close()
        await asyncio.gather(task, return_exceptions=True)


async def test_load_replays_complete_text_and_tools_without_reexecuting(tmp_path):
    client = Client(tmp_path, [text_reply("Original response")] + [text_reply("Response")] * 105)
    identifier = (await client.open())["sessionId"]
    await client.connection.dispatch("session/prompt", prompt(identifier, "Original request"))
    backend = client.connection.sessions[identifier].backend
    for index in range(105):
        assert (await backend.runtime.send(f"Message {index}"))["stop"] == "completed"
    before = list(backend.runtime.session.events)
    await client.connection.dispatch("session/close", {"sessionId": identifier})
    client.packets.clear()
    try:
        restored = await client.connection.dispatch(
            "session/load",
            {"sessionId": identifier, "cwd": str(client.workspace), "mcpServers": []},
        )
        assert restored["modes"]["currentModeId"] == "build"
        assert not client.providers[-1].requests()
        user_updates = [
            p["params"]["update"]
            for p in client.packets
            if p.get("params", {}).get("update", {}).get("sessionUpdate") == "user_message_chunk"
        ]
        assert len(user_updates) == 106
        assert user_updates[0]["content"]["text"] == "Original request"
        assert user_updates[-1]["content"]["text"] == "Message 104"
        restored_events = client.connection.sessions[identifier].backend.runtime.session.events
        assert restored_events[: len(before)] == before
    finally:
        await client.connection.close()


async def test_load_shows_plan_for_a_switch_to_ask_mode_saved_by_0_3_0(tmp_path):
    client = Client(tmp_path, [])
    identifier = (await client.open())["sessionId"]
    session = client.connection.sessions[identifier].backend.runtime.session
    session.append({"type": "mode_changed", "from": "build", "to": "ask", "by": "user"})
    await client.connection.dispatch("session/close", {"sessionId": identifier})
    client.packets.clear()
    try:
        await client.connection.dispatch(
            "session/load",
            {"sessionId": identifier, "cwd": str(client.workspace), "mcpServers": []},
        )
        updates = [packet["params"]["update"] for packet in client.packets if "params" in packet]
        assert [update["currentModeId"] for update in updates if "currentModeId" in update] == [
            "plan"
        ]
    finally:
        await client.connection.close()


async def test_commands_are_local_and_unsupported_capabilities_do_not_change_state(tmp_path):
    client = Client(tmp_path, [])
    identifier = (await client.open())["sessionId"]
    connection = client.connection
    try:
        assert (await connection.dispatch("session/prompt", prompt(identifier, "/status")))[
            "stopReason"
        ] == "end_turn"
        client.packets.clear()
        await connection.dispatch("session/prompt", prompt(identifier, "/logs"))
        said = [
            packet["params"]["update"]["content"]["text"]
            for packet in client.packets
            if packet.get("params", {}).get("update", {}).get("sessionUpdate")
            == "agent_message_chunk"
        ]
        # The terminal's text, kept literal (acp_content.literal).
        assert len(said) == 1 and said[0].count("/logs is now part of /details") == 1
        assert "/details logs lists saved command output." in said[0]
        before = list(connection.sessions[identifier].backend.runtime.session.events)
        for blocks in [
            [],
            [{"type": "image", "data": "abc", "mimeType": "image/png"}],
            [{"type": "resource", "resource": {"text": "private"}}],
        ]:
            with pytest.raises(GearFifthError):
                await connection.dispatch(
                    "session/prompt", {"sessionId": identifier, "prompt": blocks}
                )
        for method in [
            "authenticate",
            "terminal/create",
            "fs/write_text_file",
            "session/set_model",
        ]:
            with pytest.raises(GearFifthError) as invalid:
                await connection.dispatch(method, {"sessionId": identifier})
            assert invalid.value.code == "method_not_found"
        assert not client.providers[0].requests()
        assert before == connection.sessions[identifier].backend.runtime.session.events
        with pytest.raises(GearFifthError, match="different workspace"):
            await connection.dispatch(
                "session/load", {"sessionId": identifier, "cwd": str(client.home), "mcpServers": []}
            )
    finally:
        await connection.close()


def test_resource_links_are_references_and_mcp_cannot_replace_trusted_settings():
    text = prompt_text(
        [
            {"type": "text", "text": "Review"},
            {"type": "resource_link", "name": "a file", "uri": "file:///project/a%20file.txt"},
        ]
    )
    assert "/project/a file.txt" in text and "read through normal tools" in text
    configured = {"docs": {"command": "/trusted/mcp", "args": ["--stdio"]}}
    check_mcp(
        [{"name": "docs", "command": "/trusted/mcp", "args": ["--stdio"], "env": []}], configured
    )
    for change in [
        {"command": "/untrusted/server"},
        {"env": [{"name": "KEY", "value": "secret"}]},
        {"args": ["--execute"]},
    ]:
        with pytest.raises(GearFifthError, match="user configuration"):
            check_mcp(
                [{"name": "docs", "command": "/trusted/mcp", "args": ["--stdio"], **change}],
                configured,
            )


@pytest.mark.parametrize(
    "value,reason",
    [
        ("completed", "end_turn"),
        ("cancelled", "cancelled"),
        ("time_limit", "cancelled"),
        ("turn_limit", "max_turn_requests"),
        ("output_limit", "max_tokens"),
        ("refused", "refusal"),
        ("declined", "end_turn"),
        ("repeated_failure", "end_turn"),
    ],
)
def test_stop_reasons_preserve_meaning(value, reason):
    assert stop_reason({"stop": value}) == reason
    with pytest.raises(GearFifthError):
        stop_reason({"stop": "provider_error"})


async def test_stdio_protocol_handshake_and_errors_use_only_jsonrpc():
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        "-m",
        "gearfifth.acp",
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        async with asyncio.timeout(5):
            for identifier, method, params in [
                (1, "initialize", {"protocolVersion": 1}),
                (2, "unknown", {}),
            ]:
                process.stdin.write(
                    (
                        json.dumps(
                            {"jsonrpc": "2.0", "id": identifier, "method": method, "params": params}
                        )
                        + "\n"
                    ).encode()
                )
                await process.stdin.drain()
                response = json.loads(await process.stdout.readline())
                assert response["jsonrpc"] == "2.0" and response["id"] == identifier
                if identifier == 1:
                    assert response["result"]["protocolVersion"] == 1
                else:
                    assert response["error"]["code"] == -32601
            process.stdin.close()
            assert await process.wait() == 0
            assert await process.stderr.read() == b""
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


@pytest.mark.parametrize(
    "raw",
    [
        b"not json\n",
        b'{"jsonrpc":"2.0","id":true,"method":"initialize"}\n',
        b"[]\n",
        b'{"jsonrpc":"2.0","method":"initialize"}',
    ],
)
async def test_malformed_transport_is_bounded_and_does_not_start_sessions(raw):
    reader = asyncio.StreamReader()
    reader.feed_data(raw)
    reader.feed_eof()
    writer = Writer()
    await serve(reader, writer)
    assert len(writer.packets) == 1
    assert writer.packets[0]["jsonrpc"] == "2.0"
    assert writer.packets[0]["error"]["code"] in {-32700, -32600}


def test_a_replay_says_where_a_task_stopped_before_it_finished():
    def texts(kind, replay=True):
        updates = EventAdapter().updates({"seq": 9, "kind": kind}, replay=replay)
        return [update["content"]["text"] for update in updates]

    line = "Gear Fifth: Stopped before the task finished"
    resumed = {"type": "session_resumed", "last_seq": 8, "partial_tail": False, "uncertain": []}
    assert texts({**resumed, "stopped_task": 5}) == [line]
    assert texts({"type": "turn_ended", "stop": "cancelled"}) == [line]
    assert texts(resumed) == texts({"type": "turn_ended", "stop": "completed"}) == []
    # A live task's end is in the prompt's stop reason instead.
    assert texts({"type": "turn_ended", "stop": "cancelled"}, replay=False) == []


def test_a_summary_during_a_task_is_a_line_where_it_happened():
    from gearfifth.presentation import MID_TASK_SUMMARY

    def updates(kind, replay=False):
        return list(EventAdapter().updates({"seq": 9, "kind": kind}, replay=replay))

    summarized = {"type": "conversation_compacted", "summary": "s", "by": "system", "usage": {}}
    # A summary the person asked for (/compact) is told by its command's reply.
    assert updates({**summarized, "by": "user"}) == updates(summarized) == []
    for replay in (False, True):
        # A message of its own: the model's next words do not run on from it.
        assert updates({**summarized, "mid_task": True}, replay=replay) == [
            {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": f"Gear Fifth: {MID_TASK_SUMMARY}"},
                "messageId": "summary-9",
            }
        ]


def test_a_request_tried_again_is_a_line_in_the_terminal_s_words():
    adapter = EventAdapter()
    reasons = ("HTTP 503", "see [x](https://e.invalid)")
    texts = [
        (update["content"]["text"], update["messageId"])
        for attempt, reason in enumerate(reasons, 2)
        for update in adapter.updates(
            {"type": "model_retry", "attempt": attempt, "of": 3, "reason": reason}
        )
    ]
    # presentation.retry_notice, escaped for Markdown, each a message of its own.
    assert texts == [
        ("Gear Fifth: Retrying (2 of 3) after HTTP 503", "retry-1"),
        ("Gear Fifth: Retrying (3 of 3) after see \\[x\\](https\\://e.invalid)", "retry-2"),
    ]


def notes(adapter, *kinds, replay=False):
    """The agent text an adapter sends for events, with each message's ID."""
    return [
        (update["content"]["text"], update.get("messageId"))
        for seq, kind in enumerate(kinds, 1)
        for update in adapter.updates({"seq": seq, "kind": kind}, replay=replay)
        if update["sessionUpdate"] in {"agent_message_chunk", "user_message_chunk"}
    ]


def test_an_attachment_note_is_a_line_after_the_message(tmp_path):
    (tmp_path / "a.txt").write_text("a")
    message = {"type": "user_message", "text": "Check @a.txt and @gone.md"}
    message["attachments"] = [{"path": str(tmp_path / "a.txt")}]
    note = "Gear Fifth: Attached a.txt · \\@gone.md not found, not attached"
    adapter = EventAdapter()
    adapter.workspace = str(tmp_path)
    assert notes(adapter, message) == [(note, "note-1")]
    # A loaded session shows it after the message it belongs to.
    replayed = [text for text, _ in notes(adapter, message, replay=True)]
    assert replayed == ["Check @a.txt and @gone.md", note]


def test_an_answered_question_leaves_the_terminal_s_answer_line():
    kinds = []
    for number, decision in ((1, "approve"), (2, "reject")):
        action = {"summary": f"Write a{number}.txt\nmore", "call": {"id": f"c{number}"}}
        kinds.append(
            {"type": "approval_requested", "request": {"id": f"q{number}", "action": action}}
        )
        response = {"decision": decision, "scope": "once"}
        if decision == "reject":
            response["note"] = "User declined"
        kinds.append(
            {"type": "approval_resolved", "request_id": f"q{number}", "response": response}
        )
    assert notes(EventAdapter(), *kinds) == [
        ("Gear Fifth: → Yes", "note-1"),
        ("Gear Fifth: → No", "note-2"),
    ]


def test_a_failed_step_says_why_in_its_content():
    adapter = EventAdapter()
    error = {"code": "io", "message": "Command failed"}
    result = {"call_id": "c1", "status": "failed", "output": "boom", "exit_code": 2}
    (update,) = adapter.updates({"type": "tool_finished", "result": {**result, "error": error}})
    texts = [block["content"]["text"] for block in update["content"]]
    assert texts == ["```\nboom\n```", "Command exited with status 2"]
    # What the sandbox refused, in the terminal's words, after that.
    note = "Sandbox: on Linux, commands here cannot create, rename or delete files here."
    refused = {**result, "call_id": "c2", "error": error, "sandbox_note": note}
    (update,) = adapter.updates({"type": "tool_finished", "result": refused})
    texts = [block["content"]["text"] for block in update["content"]]
    assert texts == ["```\nboom\n```", "Command exited with status 2", note]
    # Live command output is in the call's content when it ends: ACP replaces a call's
    # content with each update and cannot add to it.
    assert not list(adapter.updates({"type": "tool_output_delta", "call_id": "c1", "chunk": "x"}))


def test_tdd_progress_and_helper_activity_are_lines_from_gear_fifth():
    kinds = (
        {"type": "tdd_progress", "message": "Tests ran: 2 failed"},
        {"type": "tdd_progress", "message": "for the model", "reason": "text_call"},
        {"type": "helper_activity", "text": "auditor: Check *the* notes"},
    )
    assert notes(EventAdapter(), *kinds) == [
        ("Gear Fifth: Tests ran: 2 failed", "note-1"),
        (
            "Gear Fifth: Gear Fifth could not read the model's tool call; it told the model "
            "what was wrong and asked again.",
            "note-2",
        ),
        ("Gear Fifth: auditor: Check \\*the\\* notes", "note-3"),
    ]


def test_event_adapter_sends_tool_evidence_and_hides_private_reasoning():
    adapter = EventAdapter()
    event = {
        "seq": 3,
        "kind": {
            "type": "assistant_message",
            "content": [{"type": "thinking", "text": "hidden"}, {"type": "text", "text": "public"}],
        },
    }
    assert [u["content"]["text"] for u in adapter.updates(event, replay=True)] == ["public"]
    tool = {
        "type": "tool_finished",
        "result": {"call_id": "read-1", "status": "success", "output": "file evidence"},
    }
    (update,) = adapter.updates(tool)
    # Tool output reaches the editor as literal text, inside a code fence.
    assert (
        update["status"] == "completed"
        and update["content"][0]["content"]["text"] == "```\nfile evidence\n```"
    )


async def test_framed_rpc_multiplexes_permissions_cancel_and_reusable_request_ids(tmp_path):
    client = Client(
        tmp_path,
        [
            tool_reply("first", "write", {"path": "approved.txt", "content": "approved"}),
            text_reply("Done"),
            tool_reply("second", "write", {"path": "cancelled.txt", "content": "must not write"}),
            text_reply("unused"),
        ],
    )
    reader, writer = asyncio.StreamReader(), Writer()
    serving = asyncio.create_task(
        serve(reader, writer, home=client.home, factory=client.factory, resolver=client.resolve)
    )

    def feed(packet):
        reader.feed_data((json.dumps({"jsonrpc": "2.0", **packet}) + "\n").encode())

    try:
        feed({"id": "same", "method": "initialize", "params": {"protocolVersion": 1}})
        await writer.until(lambda p: p.get("result", {}).get("protocolVersion") == 1)
        feed(
            {
                "id": "same",
                "method": "session/new",
                "params": {"cwd": str(client.workspace), "mcpServers": []},
            }
        )
        opened = await writer.until(lambda p: "sessionId" in p.get("result", {}))
        identifier = opened["result"]["sessionId"]
        feed({"id": 2, "method": "session/prompt", "params": prompt(identifier, "Write first")})
        approval = await writer.until(lambda p: p.get("method") == "session/request_permission")
        feed(
            {
                "id": approval["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": "allow-once"}},
            }
        )
        completed = await writer.until(lambda p: p.get("id") == 2 and "result" in p)
        assert completed["result"]["stopReason"] == "end_turn"
        feed({"id": 3, "method": "session/prompt", "params": prompt(identifier, "Write second")})
        second = await writer.until(
            lambda p: p.get("method") == "session/request_permission" and p["id"] != approval["id"]
        )
        feed({"method": "session/cancel", "params": {"sessionId": identifier}})
        cancelled = await writer.until(lambda p: p.get("id") == 3 and "result" in p)
        assert cancelled["result"]["stopReason"] == "cancelled"
        feed(
            {
                "id": second["id"],
                "result": {"outcome": {"outcome": "selected", "optionId": "allow-once"}},
            }
        )
        assert (client.workspace / "approved.txt").read_text() == "approved"
        assert not (client.workspace / "cancelled.txt").exists()
    finally:
        reader.feed_eof()
        await asyncio.wait_for(serving, 3)


async def test_open_time_notices_are_information_not_warnings(tmp_path):
    client = Client(tmp_path, [])
    (client.workspace / "AGENTS.md").write_text("Use tabs.\n")
    reader, writer = asyncio.StreamReader(), Writer()
    serving = asyncio.create_task(
        serve(reader, writer, home=client.home, factory=client.factory, resolver=client.resolve)
    )

    def feed(packet):
        reader.feed_data((json.dumps({"jsonrpc": "2.0", **packet}) + "\n").encode())

    def text(packet):
        return packet.get("params", {}).get("update", {}).get("content", {}).get("text", "")

    try:
        feed({"id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
        await writer.until(lambda p: p.get("id") == 1)
        feed(
            {
                "id": 2,
                "method": "session/new",
                "params": {"cwd": str(client.workspace), "mcpServers": []},
            }
        )
        notice = await writer.until(lambda p: "From this project" in text(p))
        assert text(notice).startswith("Gear Fifth: From this project: AGENTS.md")
    finally:
        reader.feed_eof()
        await asyncio.wait_for(serving, 3)


async def test_open_time_warnings_follow_the_session_response(tmp_path):
    client = Client(tmp_path, [])
    warning = "Project configuration was ignored because this folder is not trusted"
    client.config["warnings"] = [warning]
    reader, writer = asyncio.StreamReader(), Writer()
    serving = asyncio.create_task(
        serve(reader, writer, home=client.home, factory=client.factory, resolver=client.resolve)
    )

    def feed(packet):
        reader.feed_data((json.dumps({"jsonrpc": "2.0", **packet}) + "\n").encode())

    def shown(packet):
        update = packet.get("params", {}).get("update", {})
        return update.get("content", {}).get("text") == f"Gear Fifth warning: {warning}\n"

    try:
        feed({"id": 1, "method": "initialize", "params": {"protocolVersion": 1}})
        await writer.until(lambda p: p.get("id") == 1)
        feed(
            {
                "id": 2,
                "method": "session/new",
                "params": {"cwd": str(client.workspace), "mcpServers": []},
            }
        )
        notice = await writer.until(shown)
        opened = next(p for p in writer.packets if p.get("id") == 2)
        identifier = opened["result"]["sessionId"]
        assert writer.packets.index(opened) < writer.packets.index(notice)
        assert notice["method"] == "session/update"
        assert notice["params"]["sessionId"] == identifier
        assert notice["params"]["update"]["sessionUpdate"] == "agent_message_chunk"
        feed({"id": 3, "method": "session/close", "params": {"sessionId": identifier}})
        await writer.until(lambda p: p.get("id") == 3)
        feed(
            {
                "id": 4,
                "method": "session/load",
                "params": {
                    "cwd": str(client.workspace),
                    "mcpServers": [],
                    "sessionId": identifier,
                },
            }
        )
        loaded = await writer.until(lambda p: p.get("id") == 4)
        assert "error" not in loaded
        await writer.until(lambda _: sum(map(shown, writer.packets)) == 2)
        positions = [index for index, packet in enumerate(writer.packets) if shown(packet)]
        assert positions[1] > writer.packets.index(loaded)
    finally:
        reader.feed_eof()
        await asyncio.wait_for(serving, 3)


async def test_disconnect_releases_pending_approvals_and_session_lock(tmp_path):
    client = Client(
        tmp_path, [tool_reply("write", "write", {"path": "never.txt", "content": "never"})]
    )
    reader, writer = asyncio.StreamReader(), Writer()
    serving = asyncio.create_task(
        serve(reader, writer, home=client.home, factory=client.factory, resolver=client.resolve)
    )
    for identifier, method, params in [
        (1, "initialize", {"protocolVersion": 1}),
        (2, "session/new", {"cwd": str(client.workspace), "mcpServers": []}),
    ]:
        reader.feed_data(
            (
                json.dumps({"jsonrpc": "2.0", "id": identifier, "method": method, "params": params})
                + "\n"
            ).encode()
        )
        response = await writer.until(lambda p: p.get("id") == identifier)
    session_id = response["result"]["sessionId"]
    reader.feed_data(
        (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "session/prompt",
                    "params": prompt(session_id, "Write"),
                }
            )
            + "\n"
        ).encode()
    )
    await writer.until(lambda p: p.get("method") == "session/request_permission")
    reader.feed_eof()
    await asyncio.wait_for(serving, 3)
    assert not (client.workspace / "never.txt").exists()
    try:
        await client.connection.dispatch("initialize", {"protocolVersion": 1})
        await client.connection.dispatch(
            "session/load",
            {"sessionId": session_id, "cwd": str(client.workspace), "mcpServers": []},
        )
        assert not client.providers[-1].requests()
    finally:
        await client.connection.close()


async def test_session_count_is_bounded_and_plan_policy_is_not_bypassed(tmp_path):
    client = Client(
        tmp_path,
        [
            tool_reply("write", "write", {"path": "forbidden", "content": "bad"}),
            text_reply("Denied"),
        ],
    )
    opened = await client.open()
    identifier = opened["sessionId"]
    try:
        for _ in range(3):
            await client.connection.dispatch(
                "session/new", {"cwd": str(client.workspace), "mcpServers": []}
            )
        with pytest.raises(GearFifthError, match="four"):
            await client.connection.dispatch(
                "session/new", {"cwd": str(client.workspace), "mcpServers": []}
            )
        await client.connection.dispatch(
            "session/set_mode", {"sessionId": identifier, "modeId": "plan"}
        )
        await client.connection.dispatch("session/prompt", prompt(identifier, "Write despite Plan"))
        assert not (client.workspace / "forbidden").exists()
        assert not any(p.get("method") == "session/request_permission" for p in client.packets)
    finally:
        await client.connection.close()


async def test_acp_and_existing_backend_send_identical_model_requests(tmp_path):
    client = Client(
        tmp_path,
        [tool_reply("read", "read", {"path": "facts.txt"}), text_reply("Verified fact")],
    )
    (client.workspace / "facts.txt").write_text("Verified fact")
    identifier = (await client.open())["sessionId"]
    backend = JsonServer(
        client.emit, home=client.home, factory=client.factory, resolver=client.resolve
    )
    try:
        await backend.dispatch("open", {"workspace": str(client.workspace)})
        task = "Read facts.txt and report its content."
        acp = await client.connection.dispatch("session/prompt", prompt(identifier, task))
        ordinary = await backend.dispatch("send", {"text": task})
        assert acp["stopReason"] == "end_turn" and ordinary["stop"] == "completed"
        assert acp["_meta"]["gearfifth"]["modelCalls"] == ordinary["model_calls"] == 2
        assert client.providers[0].requests() == client.providers[1].requests()
        assert ordinary["final_text"] == "Verified fact"
        assert (client.workspace / "facts.txt").read_text() == "Verified fact"
    finally:
        await backend.close()
        await client.connection.close()


async def test_empty_rpc_id_is_preserved_and_notifications_never_receive_replies(monkeypatch):
    from gearfifth import acp_transport

    monkeypatch.setattr(acp_transport, "MAX_REQUEST_IDS", 2)
    reader, writer = asyncio.StreamReader(), Writer()
    serving = asyncio.create_task(serve(reader, writer))
    reader.feed_data(
        b'{"jsonrpc":"2.0","id":"","method":"initialize","params":{"protocolVersion":1}}\n'
    )
    result = await writer.until(lambda p: p.get("id") == "")
    assert result["result"]["protocolVersion"] == 1
    reader.feed_data(b'{"jsonrpc":"2.0","method":"unknown"}\n' * 2)
    reader.feed_eof()
    await asyncio.wait_for(serving, 3)
    assert writer.packets == [result]


def test_stdio_mcp_request_cannot_masquerade_as_a_configured_http_server():
    with pytest.raises(GearFifthError, match="must match"):
        check_mcp([{"name": "docs"}], {"docs": {"url": "https://example.invalid/mcp"}})


async def test_closing_during_session_creation_cancels_open_and_releases_reservation(tmp_path):
    client = Client(tmp_path, [])
    entered, proceed = asyncio.Event(), asyncio.Event()

    async def opening(**options):
        entered.set()
        await proceed.wait()
        return await client.factory(**options)

    client.connection.factory = opening
    task = asyncio.create_task(client.open())
    await asyncio.wait_for(entered.wait(), 3)
    await asyncio.wait_for(client.connection.close(), 3)
    with pytest.raises(asyncio.CancelledError):
        await task
    proceed.set()
    assert not client.providers
    assert not client.connection.sessions and not client.connection.opening
    assert not (client.home / ".gearfifth/sessions").exists()


async def test_a_session_on_auto_says_so_when_it_opens_and_shows_its_approval(tmp_path):
    """ACP shows Ask, Auto or Sandbox next to the mode, offers the three as commands with
    one line each, and says the Auto line before the first task."""
    from gearfifth.acp import APPROVAL_COMMANDS

    home, workspace = tmp_path / "home", tmp_path / "project"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        'provider="openai-compatible"\nmodel="fixture"\nendpoint="http://127.0.0.1:9/v1"\n'
    )
    packets = []

    async def emit(packet):
        packets.append(packet)

    async def factory(**request):
        provider = ScriptedProvider([])
        return await open_runtime(
            **request, factories=RuntimeFactories(provider=lambda *args, **kw: provider)
        )

    def texts():
        return [
            packet["params"]["update"].get("content", {}).get("text", "")
            for packet in packets
            if packet.get("method") == "session/update"
        ]

    connection = AcpConnection(emit, home=home, factory=factory)
    try:
        await connection.dispatch("initialize", {"protocolVersion": 1})
        params = {"cwd": str(workspace), "mcpServers": []}
        opened = await connection.dispatch("session/new", params)
        identifier = opened["sessionId"]
        assert opened["_meta"] == {"gearfifth": {"approval": "ask"}}
        await connection.responded("session/new", params, opened)
        (offered,) = [
            packet["params"]["update"]
            for packet in packets
            if packet.get("method") == "session/update"
            and packet["params"]["update"]["sessionUpdate"] == "available_commands_update"
        ]
        assert offered["availableCommands"] == [
            {"name": "ask", "description": "Ask before every change or command"},
            {
                "name": "auto",
                "description": "Run on this computer, asking only before destructive actions",
            },
            {
                "name": "sandbox",
                "description": "Never ask; run commands in the OS sandbox, which can change only this folder",
            },
        ]
        assert len(APPROVAL_COMMANDS) == 3
        assert (await connection.dispatch("session/prompt", prompt(identifier, "/auto"))) == {
            "stopReason": "end_turn"
        }
        # A local command's output is literal text, inside a code fence.
        assert any(text.startswith("```\nAuto: runs on this computer") for text in texts())
        await connection.dispatch("session/close", {"sessionId": identifier})
        packets.clear()
        params = {"sessionId": identifier, "cwd": str(workspace), "mcpServers": []}
        loaded = await connection.dispatch("session/load", params)
        assert loaded["_meta"] == {"gearfifth": {"approval": "auto"}}
        await connection.responded("session/load", params, loaded)
        (line,) = [text for text in texts() if text.startswith("Gear Fifth warning:")]
        assert line.startswith("Gear Fifth warning: Auto: runs on this computer without asking")
    finally:
        await connection.close()


async def test_a_session_where_the_sandbox_is_unavailable_says_why_when_it_opens(
    tmp_path, monkeypatch
):
    """Where no sandbox starts, /sandbox and a loaded session that was in the sandbox say
    why, and the session reports Ask next to the mode."""
    from test_runtime_server import (
        NO_SANDBOX,
        STAYS_ON_ASK,
        was_in_the_sandbox,
        without_os_isolation,
    )

    home, workspace = tmp_path / "home", tmp_path / "project"
    (home / ".gearfifth").mkdir(parents=True)
    workspace.mkdir()
    (home / ".gearfifth/config.toml").write_text(
        'provider="openai-compatible"\nmodel="fixture"\nendpoint="http://127.0.0.1:9/v1"\n'
    )
    without_os_isolation(monkeypatch)
    packets = []

    async def emit(packet):
        packets.append(packet)

    async def factory(**request):
        provider = ScriptedProvider([])
        return await open_runtime(
            **request, factories=RuntimeFactories(provider=lambda *args, **kw: provider)
        )

    def texts():
        return [
            packet["params"]["update"].get("content", {}).get("text", "")
            for packet in packets
            if packet.get("method") == "session/update"
        ]

    connection = AcpConnection(emit, home=home, factory=factory)
    try:
        await connection.dispatch("initialize", {"protocolVersion": 1})
        opened = await connection.dispatch("session/new", {"cwd": str(workspace), "mcpServers": []})
        identifier = opened["sessionId"]
        assert opened["_meta"] == {"gearfifth": {"approval": "ask"}}
        assert (await connection.dispatch("session/prompt", prompt(identifier, "/sandbox"))) == {
            "stopReason": "end_turn"
        }
        assert f"Sandbox is not available: {NO_SANDBOX}. Still on Ask." in "".join(texts())
        was_in_the_sandbox(connection.sessions[identifier].backend.runtime)
        await connection.dispatch("session/close", {"sessionId": identifier})
        packets.clear()
        params = {"sessionId": identifier, "cwd": str(workspace), "mcpServers": []}
        loaded = await connection.dispatch("session/load", params)
        assert loaded["_meta"] == {"gearfifth": {"approval": "ask"}}
        await connection.responded("session/load", params, loaded)
        warnings = [text for text in texts() if text.startswith("Gear Fifth warning:")]
        assert warnings == [f"Gear Fifth warning: {STAYS_ON_ASK}\n"]
    finally:
        await connection.close()


def interrupted(runtime):
    """A command that started and a question that was asked, neither finished: a crash."""
    for call in (
        {"id": "call-run", "name": "shell", "arguments": {"command": "sleep 5"}},
        {"id": "call-asked", "name": "write", "arguments": {"path": "a", "content": "b"}},
    ):
        runtime.session.append({"type": "tool_call_requested", "call": call})
    runtime.session.append(
        {
            "type": "tool_started",
            "call_id": "call-run",
            "tool": "shell",
            "fingerprint": "f",
            "effects": ["execute"],
            "summary": "Run: sleep 5‮",
        }
    )


async def test_load_ends_every_open_call_truthfully_and_reports_unknown_outcomes(tmp_path):
    client = Client(tmp_path, [])
    opened = await client.open()
    identifier = opened["sessionId"]
    interrupted(client.connection.sessions[identifier].backend.runtime)
    await client.connection.close()

    def updates():
        return [
            packet["params"]["update"]
            for packet in client.packets
            if packet.get("method") == "session/update"
        ]

    for attempt in range(2):
        client.packets.clear()
        client.connection = AcpConnection(
            client.emit, home=client.home, factory=client.factory, resolver=client.resolve
        )
        await client.connection.dispatch("initialize", {"protocolVersion": 1})
        params = {"sessionId": identifier, "cwd": str(client.workspace), "mcpServers": []}
        result = await client.connection.dispatch("session/load", params)
        await client.connection.responded("session/load", params, result)
        last = {}
        for update in updates():
            if update.get("toolCallId"):
                last[update["toolCallId"]] = update
        assert last["call-run"]["status"] == "failed"
        assert "outcome unknown" in last["call-run"]["content"][0]["content"]["text"]
        assert last["call-asked"]["status"] == "failed"
        assert "Not run" in last["call-asked"]["content"][0]["content"]["text"]
        warnings = [
            update["content"]["text"]
            for update in updates()
            if update.get("sessionUpdate") == "agent_message_chunk"
            and update["content"]["text"].startswith("Gear Fifth warning:")
        ]
        if attempt == 0:
            # Shown once, in the terminal's words with its reordering mark escaped
            # (and that escape's backslash escaped for Markdown), then reported shown.
            assert warnings == [
                "Gear Fifth warning: Action outcome unknown; not run again: Run: sleep 5\\\\u{202e}\n"
            ]
        else:
            assert warnings == []
        await client.connection.close()


def test_adapter_ends_calls_left_open_when_a_task_ends():
    adapter = EventAdapter()
    requested = {
        "type": "tool_call_requested",
        "call": {"id": "c1", "name": "read", "arguments": {}},
    }
    assert [u["status"] for u in adapter.updates(requested)] == ["pending"]
    (update,) = adapter.updates({"type": "turn_ended", "stop": "cancelled"})
    assert update["toolCallId"] == "c1" and update["status"] == "failed"
    assert list(adapter.updates({"type": "turn_ended", "stop": "completed"})) == []


def test_adapter_sends_model_and_command_text_without_controls_or_markup():
    adapter = EventAdapter()
    (delta,) = adapter.updates({"type": "assistant_delta", "text": "a\x1b]8;;x\x07b‮c"})
    assert delta["content"]["text"] == "a\\x1b]8;;x\\x07b\\u{202e}c"
    output = "see ``` ![i](https://example.invalid/t) <img src=x onerror=alert(1)>\x1b[2K"
    (update,) = adapter.updates(
        {"type": "tool_finished", "result": {"call_id": "c", "status": "success", "output": output}}
    )
    text = update["content"][0]["content"]["text"]
    assert text.startswith("````\n") and text.endswith("\n````")
    assert "\x1b" not in text and "\\x1b[2K" in text
    (started,) = adapter.updates(
        {"type": "tool_started", "call_id": "d", "tool": "shell", "summary": "Run: a\rb *x*"}
    )
    # A call the editor was not given is created; its title is one plain line and the
    # exact command is literal text in its content.
    assert started["sessionUpdate"] == "tool_call" and started["title"] == "Run a command"
    assert started["content"][0]["content"]["text"] == "```\nRun: a\\x0db *x*\n```"
    (plan,) = adapter.updates(
        {
            "type": "plan_updated",
            "steps": [{"text": "x‮y [l](https://e.invalid) *b*", "status": "pending"}],
        }
    )
    assert plan["entries"][0]["content"] == "x\\\\u{202e}y \\[l\\](https\\://e.invalid) \\*b\\*"
    (warning,) = adapter.updates({"type": "warning", "message": "see [x](https://e.invalid)"})
    assert warning["content"]["text"] == "Gear Fifth: see \\[x\\](https\\://e.invalid)"


async def test_permission_request_shows_the_terminal_exact_action_text(tmp_path):
    content = "echo safe\rrm -rf ~/work \x1b[2K‮exe.txt"
    client = Client(
        tmp_path,
        [tool_reply("w1", "write", {"path": "run.sh", "content": content}), text_reply("no")],
    )
    opened = await client.open()
    identifier = opened["sessionId"]
    pending = asyncio.create_task(
        client.connection.dispatch("session/prompt", prompt(identifier, "w"))
    )
    request = await client.wait_for(lambda p: p.get("method") == "session/request_permission")
    call = request["params"]["toolCall"]
    # ACP Tool Calls, "Creating": the title says what the tool does, in one plain line.
    assert call["title"] == "Write run.sh"
    reason, exact = (block["content"]["text"] for block in call["content"])
    assert "\n" not in call["title"] and not any(c in reason for c in ("\r", "\x1b", "‮"))
    # The exact action, as the terminal shows it, is literal text in the content.
    assert exact.startswith("```\nControl characters are shown as escapes in this exact action.\n")
    assert "Tool: write · Effects: write" in exact
    assert "+echo safe\\x0drm -rf ~/work \\x1b[2K\\u{202e}exe.txt" in exact
    assert exact.endswith("\n```")
    client.connection.respond(
        {"jsonrpc": "2.0", "id": request["id"], "result": {"outcome": {"outcome": "cancelled"}}}
    )
    await pending
    assert not (client.workspace / "run.sh").exists()
    await client.connection.close()


def test_error_messages_reach_the_editor_with_controls_escaped():
    from gearfifth.acp_transport import rpc_error

    error = rpc_error(GearFifthError("busy", "Session a‮b\x1b[2K is open"))
    assert error["message"] == "Session a\\u{202e}b\\x1b[2K is open"
    assert error["data"]["message"] == error["message"]


async def test_a_title_never_holds_file_content_and_content_is_literal(tmp_path):
    content = "# Done\nsee [the docs](https://example.invalid/x) and rm -rf ~/a*b*c \\_ok\n"
    client = Client(
        tmp_path,
        [tool_reply("w1", "write", {"path": "notes.md", "content": content}), text_reply("no")],
    )
    opened = await client.open()
    pending = asyncio.create_task(
        client.connection.dispatch("session/prompt", prompt(opened["sessionId"], "w"))
    )
    request = await client.wait_for(lambda p: p.get("method") == "session/request_permission")
    call = request["params"]["toolCall"]
    assert call["title"] == "Write notes.md" and call["kind"] == "edit"
    started = [
        p["params"]["update"]
        for p in client.packets
        if p.get("method") == "session/update" and p["params"]["update"].get("toolCallId") == "w1"
    ]
    assert started and all("[the docs]" not in u.get("title", "") for u in started)
    exact = call["content"][-1]["content"]["text"]
    fence = exact.split("\n", 1)[0]
    assert set(fence) == {"`"} and exact.endswith("\n" + fence)
    assert "+see [the docs](https://example.invalid/x) and rm -rf ~/a*b*c \\_ok" in exact
    client.connection.respond(
        {"jsonrpc": "2.0", "id": request["id"], "result": {"outcome": {"outcome": "cancelled"}}}
    )
    await pending
    await client.connection.close()


def test_a_refused_call_the_editor_never_saw_is_created_not_updated():
    adapter = EventAdapter()
    (update,) = adapter.updates(
        {
            "type": "tool_call_rejected",
            "call_id": "w2",
            "error": {"message": "Task stopped before tool execution"},
        }
    )
    assert update["sessionUpdate"] == "tool_call" and update["status"] == "failed"
    assert update["toolCallId"] == "w2" and update["title"]
    # It is not open, so nothing is left to settle when the task ends.
    assert list(adapter.updates({"type": "turn_ended", "stop": "cancelled"})) == []


async def test_a_staged_workers_question_has_its_own_call_that_ends_with_the_answer(tmp_path):
    client = Client(tmp_path, [])
    opened = await client.open()
    session = client.connection.sessions[opened["sessionId"]]
    request = {
        "id": "approval-worker",
        "action": {
            "call": {"id": "c-staged", "name": "write", "arguments": {"path": "/staged/a.py"}},
            "cwd": "/staged",
            "summary": "Write a.py",
            "effects": ["write"],
        },
        "scopes": ["once"],
        "reason": "Team subagent w1 (staged copy). Review this action",
        "policy_revision": 0,
    }
    asking = asyncio.create_task(session.backend._approval(request))
    permission = await client.wait_for(lambda p: p.get("method") == "session/request_permission")
    identifier = permission["params"]["toolCall"]["toolCallId"]
    assert identifier.startswith("permission-")
    created = [
        p["params"]["update"]
        for p in client.packets
        if p.get("method") == "session/update"
        and p["params"]["update"].get("toolCallId") == identifier
    ]
    assert created and created[0]["sessionUpdate"] == "tool_call"
    assert client.packets.index(
        next(
            p
            for p in client.packets
            if p.get("method") == "session/update"
            and p["params"]["update"].get("toolCallId") == identifier
        )
    ) < client.packets.index(permission)
    client.connection.respond(
        {
            "jsonrpc": "2.0",
            "id": permission["id"],
            "result": {"outcome": {"outcome": "selected", "optionId": "deny"}},
        }
    )
    assert (await asking)["decision"] == "reject"
    last = [
        p["params"]["update"]
        for p in client.packets
        if p.get("method") == "session/update"
        and p["params"]["update"].get("toolCallId") == identifier
    ][-1]
    assert last["status"] == "failed" and "not approved" in last["content"][0]["content"]["text"]
    await client.connection.close()
