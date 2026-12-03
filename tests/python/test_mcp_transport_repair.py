"""MCP connections that break are repaired without sending a call twice.

Also: a server that keeps failing is no longer started, the server's own requests are
answered, announcements and progress never break a call, and the protocol version is
negotiated. The server is a stdio program in plain Python, as real servers are.
"""

import asyncio
import json
import sys
import time

import pytest

from gearfifth.mcp import McpTool, ReplyError, _Connection

# MODE selects what the server does; STATE is a folder where it counts its starts,
# listings and calls; VERSION is the protocol version it answers with, or for the mode
# "supported" the versions it accepts.
SERVER = r"""
import json, os, sys, time
mode, state = sys.argv[1], sys.argv[2]
version = sys.argv[3] if len(sys.argv) > 3 else "2025-11-25"

def bump(name):
    path = os.path.join(state, name)
    with open(path, "a") as out:
        out.write("x")
    return os.path.getsize(path)

def send(message):
    print(json.dumps(message), flush=True)

def ask(method, identifier):
    send({"jsonrpc": "2.0", "id": identifier, "method": method})
    for line in sys.stdin:
        message = json.loads(line)
        if message.get("id") == identifier and "method" not in message:
            return message

bump("starts")
if mode == "exit-at-start":
    print("usage: server --root DIR", file=sys.stderr, flush=True)
    sys.exit(2)
if mode == "slow-start":
    time.sleep(5)
for line in sys.stdin:
    message = json.loads(line)
    if "id" not in message or "method" not in message:
        continue
    method, identifier = message["method"], message["id"]
    if method == "initialize":
        with open(os.path.join(state, "initialize.jsonl"), "a") as out:
            out.write(json.dumps(message["params"]) + "\n")
        asked = message["params"]["protocolVersion"]
        if mode == "supported":
            accepted = version.split(",")
            if asked not in accepted:
                data = {"supported": accepted, "requested": asked}
                error = {"code": -32602, "message": "Unsupported protocol version", "data": data}
                send({"jsonrpc": "2.0", "id": identifier, "error": error})
                continue
            answer = asked
        else:
            answer = version
        result = {"protocolVersion": answer, "capabilities": {}}
        send({"jsonrpc": "2.0", "id": identifier, "result": result})
    elif method == "tools/list":
        count = bump("lists")
        if mode == "exit-on-every-list" or (mode == "exit-on-first-list" and count == 1):
            os._exit(4)
        send({"jsonrpc": "2.0", "id": identifier, "result": {"tools": [{"name": "echo"}]}})
    elif method == "tools/call":
        bump("calls")
        name = message["params"]["name"]
        if name == "crash":
            print("fatal: lost the index", file=sys.stderr, flush=True)
            os._exit(3)
        if name == "sleep":
            time.sleep(30)
        if name == "ask":
            methods = ("ping", "roots/list", "sampling/createMessage", "elicitation/create")
            text = json.dumps([ask(m, "s-" + m) for m in methods])
        else:
            if name == "chatty":
                for number in range(3000):
                    progress = {"progressToken": 1, "progress": number}
                    send({"jsonrpc": "2.0", "method": "notifications/progress", "params": progress})
                    log = {"level": "info", "data": "x" * 1000}
                    send({"jsonrpc": "2.0", "method": "notifications/message", "params": log})
                for kind in ("tools", "resources", "prompts"):
                    send({"jsonrpc": "2.0", "method": f"notifications/{kind}/list_changed"})
            text = str(os.getpid())
        send({"jsonrpc": "2.0", "id": identifier, "result": {"content": [{"type": "text", "text": text}]}})
        if mode == "exit-after-call":
            sys.exit(0)
"""


def server(tmp_path, mode="", version=None, **settings):
    script = tmp_path / "server.py"
    script.write_text(SERVER)
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    args = [str(script), mode, str(state), *([version] if version else [])]
    return {"command": sys.executable, "args": args, "timeout_ms": 10_000, **settings}


def counted(tmp_path, name):
    path = tmp_path / "state" / name
    return len(path.read_text()) if path.exists() else 0


def tool_for(tmp_path, mode="", **settings):
    return McpTool({"docs": server(tmp_path, mode, **settings)}, env={"PATH": "/usr/bin:/bin"})


async def use(tool, tmp_path, operation="call", name="echo", lines=None, cancel=None):
    async def emit(event):
        if lines is not None:
            lines.append(event["chunk"])

    cancel = cancel or asyncio.Event()
    context = {"workspace": tmp_path, "limits": {}, "cancel": cancel, "emit": emit}
    arguments = {"server": "docs", "operation": operation}
    if operation == "call":
        arguments["tool"] = name
    action = await tool.prepare({"id": "c", "name": "mcp", "arguments": arguments}, context)
    return await tool.execute(action, context)


async def until(condition, seconds=5):
    deadline = time.monotonic() + seconds
    while not condition():
        assert time.monotonic() < deadline, "condition not reached"
        await asyncio.sleep(0.01)


def text(result):
    return json.loads(result["output"])["content"][0]["text"]


# ------------------------------------------------------------------ repairs


async def test_a_server_that_exited_while_idle_is_started_again_for_the_next_call(tmp_path):
    tool = tool_for(tmp_path, "exit-after-call")
    lines = []
    try:
        first = await use(tool, tmp_path)
        await tool.connections["docs"].process.wait()
        second = await use(tool, tmp_path, lines=lines)
    finally:
        await tool.close()
    assert first["status"] == second["status"] == "success", second
    assert text(first) != text(second)
    assert lines == ["MCP server docs had stopped (exit code 0); starting it again.\n"]
    assert counted(tmp_path, "calls") == 2 and counted(tmp_path, "starts") == 2


async def test_a_listing_whose_server_stopped_is_sent_once_more(tmp_path):
    tool = tool_for(tmp_path, "exit-on-first-list")
    lines = []
    try:
        result = await use(tool, tmp_path, "list", lines=lines)
    finally:
        await tool.close()
    assert result["status"] == "success", result
    assert lines == ["MCP server docs stopped; starting it again.\n"]
    assert counted(tmp_path, "lists") == 2 and counted(tmp_path, "starts") == 2


async def test_a_listing_is_sent_at_most_twice(tmp_path):
    tool = tool_for(tmp_path, "exit-on-every-list")
    result = await use(tool, tmp_path, "list")
    assert result["error"]["message"] == (
        "MCP server docs stopped before it answered (exit code 4). It starts again on the next use."
    )
    assert result["error"]["side_effect"] == "none"
    assert counted(tmp_path, "lists") == 2 and counted(tmp_path, "starts") == 2


async def test_a_call_whose_server_stopped_is_never_sent_again(tmp_path):
    tool = tool_for(tmp_path)
    lines = []
    try:
        crashed = await use(tool, tmp_path, name="crash")
        again = await use(tool, tmp_path, lines=lines)
    finally:
        await tool.close()
    assert crashed["error"]["message"] == (
        "MCP server docs stopped before it answered (exit code 3); its last output: "
        "fatal: lost the index. It starts again on the next use."
    )
    assert crashed["error"]["side_effect"] == "possible"
    assert again["status"] == "success"
    assert lines == ["MCP server docs failed last time; starting it again (attempt 2 of 3).\n"]
    assert counted(tmp_path, "calls") == 2 and counted(tmp_path, "starts") == 2


# ------------------------------------------------------- a server that keeps failing


async def test_a_server_that_keeps_failing_is_not_started_again_in_the_session(tmp_path):
    tool = tool_for(tmp_path, "exit-at-start")
    lines = []
    results = [await use(tool, tmp_path, "list", lines=lines) for _ in range(4)]
    stopped = (
        "MCP server docs stopped while starting (exit code 2); its last output: "
        "usage: server --root DIR"
    )
    assert [r["error"]["message"] for r in results[:3]] == [
        stopped + ". It starts again on the next use."
    ] * 3
    assert results[3]["error"]["message"] == (
        "MCP server docs failed 3 times in a row, so Gear Fifth does not start it again in "
        f"this session. The last failure: {stopped}. Check it with gearfifth mcp test docs, "
        "then start a new session."
    )
    assert all(r["error"]["side_effect"] == "none" for r in results)
    assert lines == [
        "MCP server docs failed last time; starting it again (attempt 2 of 3).\n",
        "MCP server docs failed last time; starting it again (attempt 3 of 3).\n",
    ]
    assert counted(tmp_path, "starts") == 3 and not tool.connections
    # Closing the server's connections, as a plugin change does, gives it a new start.
    await tool.disconnect(["docs"])
    await use(tool, tmp_path, "list")
    assert counted(tmp_path, "starts") == 4


async def test_a_server_that_starts_too_slowly_stops_slowing_later_uses(tmp_path):
    tool = tool_for(tmp_path, "slow-start", timeout_ms=300)
    results = [await use(tool, tmp_path, "list") for _ in range(3)]
    assert all(r["error"]["code"] == "timeout" for r in results)
    began = time.monotonic()
    marked = await use(tool, tmp_path, "list")
    assert time.monotonic() - began < 0.25
    assert marked["error"]["message"].startswith(
        "MCP server docs failed 3 times in a row, so Gear Fifth does not start it again in "
        "this session. The last failure: MCP server docs did not start within 0.3 s."
    )


async def test_an_answer_resets_the_count_and_stops_the_user_asked_for_do_not_count(tmp_path):
    tool = tool_for(tmp_path)
    try:
        for name in ("crash", "crash", "echo", "crash", "crash", "echo"):
            result = await use(tool, tmp_path, name=name)
            assert (result["status"] == "success") == (name == "echo"), result
        for number in range(1, 4):
            cancel = asyncio.Event()
            task = asyncio.create_task(use(tool, tmp_path, name="sleep", cancel=cancel))
            await until(lambda: counted(tmp_path, "calls") == 6 + number)
            cancel.set()
            assert (await task)["error"]["code"] == "cancelled"
        assert (await use(tool, tmp_path))["status"] == "success"
    finally:
        await tool.close()


# ------------------------------------------------- what the server asks and announces


@pytest.mark.parametrize(("settings", "declared"), [({}, {}), ({"roots": True}, {"roots": {}})])
async def test_the_servers_requests_are_answered_and_roots_is_declared_only_when_set(
    tmp_path, settings, declared
):
    # A server keeps the folders its settings name unless roots = true offers the
    # workspace; without it, a roots/list it sends anyway is answered "Method not
    # found" and names no folder. With no one to ask, as here, an elicitation is
    # declined.
    tool = tool_for(tmp_path, **settings)
    try:
        result = await use(tool, tmp_path, name="ask")
    finally:
        await tool.close()
    folder = tmp_path.resolve()
    unknown = {"code": -32601, "message": "Method not found"}
    roots = (
        {"result": {"roots": [{"uri": folder.as_uri(), "name": folder.name}]}}
        if settings.get("roots")
        else {"error": unknown}
    )
    assert json.loads(text(result)) == [
        {"jsonrpc": "2.0", "id": "s-ping", "result": {}},
        {"jsonrpc": "2.0", "id": "s-roots/list", **roots},
        {"jsonrpc": "2.0", "id": "s-sampling/createMessage", "error": unknown},
        {"jsonrpc": "2.0", "id": "s-elicitation/create", "result": {"action": "decline"}},
    ]
    asked = json.loads((tmp_path / "state/initialize.jsonl").read_text())
    assert asked["capabilities"] == declared


async def test_a_handler_given_by_the_caller_may_be_async_and_declares_its_capability(tmp_path):
    seen = []

    async def sample(connection, params):
        await asyncio.sleep(0)
        seen.append(connection.name)
        return {"role": "assistant", "content": {"type": "text", "text": "hello"}}

    def no_roots(connection, params):
        raise ReplyError(-32601, "Roots are not offered")

    def broken(connection, params):
        raise RuntimeError("a bug in the handler")

    requests = {
        "sampling/createMessage": (sample, {"sampling": {}}),
        "roots/list": (no_roots, None),
        "elicitation/create": (broken, {"elicitation": {"form": {}}}),
    }
    connection = _Connection(server(tmp_path), {}, None, tmp_path, "docs", requests=requests)
    try:
        await connection.start()
        result = await connection.request("tools/call", {"name": "ask"})
    finally:
        await connection.close()
    answers = json.loads(result["content"][0]["text"])
    assert [answer.get("result", answer.get("error")) for answer in answers] == [
        {},
        {"code": -32601, "message": "Roots are not offered"},
        {"role": "assistant", "content": {"type": "text", "text": "hello"}},
        {"code": -32603, "message": "Internal error"},
    ]
    assert seen == ["docs"]
    asked = json.loads((tmp_path / "state/initialize.jsonl").read_text())
    assert asked["capabilities"] == {"sampling": {}, "elicitation": {"form": {}}}


async def test_progress_and_log_messages_never_break_a_call_and_are_not_kept(tmp_path):
    connection = _Connection(server(tmp_path), {}, None, tmp_path, "docs")
    try:
        await connection.start()
        result = await connection.request("tools/call", {"name": "chatty"})
        assert result["content"][0]["type"] == "text"
        assert connection.changed == {"tools", "resources", "prompts"}
        await connection.request("tools/list", {})
        assert connection.changed == {"resources", "prompts"}
        assert not connection._pending
    finally:
        await connection.close()


# ----------------------------------------------------------------- protocol versions


async def test_an_older_version_the_server_answers_with_is_used(tmp_path):
    connection = _Connection(server(tmp_path, version="2025-06-18"), {}, None, tmp_path, "d")
    try:
        await connection.start()
        assert connection.protocol == "2025-06-18"
    finally:
        await connection.close()


async def test_a_version_the_servers_error_names_is_asked_for_once(tmp_path):
    accepted = "2025-06-18,2026-07-28"
    connection = _Connection(server(tmp_path, "supported", accepted), {}, None, tmp_path, "d")
    try:
        await connection.start()
        assert connection.protocol == "2025-06-18"
        assert (await connection.request("tools/list", {}))["tools"] == [{"name": "echo"}]
    finally:
        await connection.close()
    lines = (tmp_path / "state/initialize.jsonl").read_text().splitlines()
    assert [json.loads(line)["protocolVersion"] for line in lines] == [
        "2025-11-25",
        "2025-06-18",
    ]


@pytest.mark.parametrize(
    ("mode", "version", "named"),
    [
        ("supported", "2026-07-28", "version 2026-07-28"),
        ("supported", "2026-07-28,2027-01-01", "versions 2026-07-28 and 2027-01-01"),
        ("", "2026-07-28", "version 2026-07-28"),
    ],
)
async def test_no_common_version_is_a_clear_error(tmp_path, mode, version, named):
    tool = McpTool({"docs": server(tmp_path, mode, version)}, env={})
    result = await use(tool, tmp_path, "list")
    assert result["error"]["message"] == (
        f"MCP server docs uses MCP protocol {named}, and Gear Fifth speaks 2024-11-05, "
        "2025-03-26, 2025-06-18 and 2025-11-25; use a version of the server that supports "
        "one of these"
    )
    assert result["error"]["side_effect"] == "none" and not tool.connections
    assert len((tmp_path / "state/initialize.jsonl").read_text().splitlines()) == 1
    assert counted(tmp_path, "lists") == 0


async def test_a_server_that_starts_but_fails_every_call_is_marked_failed(tmp_path):
    tool = tool_for(tmp_path)
    results = [await use(tool, tmp_path, name="crash") for _ in range(4)]
    assert all(r["status"] == "failed" for r in results)
    assert results[3]["error"]["message"].startswith(
        "MCP server docs failed 3 times in a row, so Gear Fifth does not start it again"
    )
    assert results[3]["error"]["side_effect"] == "none"
    assert counted(tmp_path, "calls") == 3 and counted(tmp_path, "starts") == 3


async def test_replies_that_are_not_valid_mcp_count_as_failures(tmp_path):
    script = tmp_path / "garbage.py"
    script.write_text(
        "import json, sys\n"
        "for line in sys.stdin:\n"
        "    message = json.loads(line)\n"
        "    if 'id' not in message: continue\n"
        "    if message['method'] == 'initialize':\n"
        "        result = {'protocolVersion': '2025-11-25'}\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': result}))\n"
        "    else:\n"
        "        print(json.dumps({'jsonrpc': '2.0', 'id': message['id'], 'result': 'odd'}))\n"
        "    sys.stdout.flush()\n"
    )
    tool = McpTool({"docs": {"command": sys.executable, "args": [str(script)]}}, env={})
    results = [await use(tool, tmp_path, "list") for _ in range(4)]
    assert [r["error"]["message"] for r in results[:3]] == [
        "MCP server docs sent a reply that is not valid MCP"
    ] * 3
    assert results[3]["error"]["message"].startswith("MCP server docs failed 3 times in a row")
