"""MCP must keep approval-bound actions, credentials and remote replies scoped."""

import asyncio
import copy
import json
import sys

import httpx
import pytest

import gearfifth.execution as execution
from gearfifth.mcp import McpTool, ServerReplied, _Connection, validate_servers
from gearfifth.protocol import GearFifthError


@pytest.mark.parametrize(
    "config",
    [
        {"url": "http://example.com/mcp"},
        {"url": "https://example.com/mcp?token=secret"},
        {"url": "https://user:secret@example.com/mcp"},
        {"url": "https://example.com/mcp", "env": ["API_KEY"]},
        {"command": "/bin/cat", "bearer_token_env": "API_KEY"},
        {"command": "/bin/cat", "url": "https://example.com/mcp"},
    ],
)
def test_invalid_transport_declarations(config):
    with pytest.raises(GearFifthError):
        validate_servers({"docs": config})


async def test_prepare_is_lazy_and_changed_action_never_starts_process(tmp_path):
    marker = tmp_path / "started"
    tool = McpTool(
        {"docs": {"command": sys.executable, "args": ["-c", f"open({str(marker)!r}, 'w').close()"]}}
    )
    context = {"workspace": tmp_path, "limits": {}, "cancel": asyncio.Event()}
    action = await tool.prepare(
        {"id": "c1", "name": "mcp", "arguments": {"server": "docs", "operation": "list"}}, context
    )
    assert not marker.exists()
    action["call"]["arguments"]["operation"] = "call"
    action["call"]["arguments"]["tool"] = "launch"
    result = await tool.execute(action, context)
    assert result["status"] == "failed"
    assert not marker.exists()


async def test_stdio_executes_once_with_only_explicit_environment(tmp_path):
    script = tmp_path / "server.py"
    script.write_text("""import json, os, sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request: continue
    if request["method"] == "initialize":
        result = {"protocolVersion":"2025-11-25"}
    elif request["method"] == "tools/call":
        with open("count", "a") as log: log.write("once\\n")
        result = {"content":[{"type":"text","text":json.dumps({"allowed":os.getenv("ALLOW"),"hidden":os.getenv("SECRET")})}]}
    else: result = {"tools":[]}
    print(json.dumps({"jsonrpc":"2.0","id":request["id"],"result":result}), flush=True)
""")
    tool = McpTool(
        {"docs": {"command": sys.executable, "args": [str(script)], "env": ["ALLOW"]}},
        env={"ALLOW": "selected", "SECRET": "private"},
    )
    context = {"workspace": tmp_path, "limits": {}, "cancel": asyncio.Event()}
    action = await tool.prepare(
        {
            "id": "c1",
            "name": "mcp",
            "arguments": {"server": "docs", "operation": "call", "tool": "echo"},
        },
        context,
    )
    try:
        result = await tool.execute(action, context)
        assert result["status"] == "success"
        packet = json.loads(json.loads(result["output"])["content"][0]["text"])
        assert packet == {"allowed": "selected", "hidden": None}
        assert (tmp_path / "count").read_text() == "once\n"
        assert "selected" not in json.dumps(action)
    finally:
        await tool.close()


async def test_initialize_reports_the_installed_gearfifth_version(tmp_path, monkeypatch):
    monkeypatch.setattr("gearfifth.mcp.__version__", "9.8.7")
    script = tmp_path / "server.py"
    script.write_text("""import json, sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request: continue
    if request["method"] == "initialize":
        with open("client.json", "w") as out: json.dump(request["params"]["clientInfo"], out)
    print(json.dumps({"jsonrpc":"2.0","id":request["id"],"result":{"protocolVersion":"2025-11-25"}}), flush=True)
""")
    connection = _Connection({"command": sys.executable, "args": [str(script)]}, {}, None, tmp_path)
    try:
        await connection.start()
    finally:
        await connection.close()
    client = json.loads((tmp_path / "client.json").read_text())
    assert client == {"name": "gearfifth", "version": "9.8.7"}


@pytest.mark.parametrize("inside", [False, True])
async def test_stdio_servers_do_not_get_gear_fifths_own_environment(tmp_path, monkeypatch, inside):
    """MCP servers follow the PATH rule of commands (execution.without_own_environment)."""
    script = tmp_path / "server.py"
    script.write_text("""import json, os, sys
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request: continue
    with open("server.json", "w") as out:
        json.dump({"copy": sys.argv[1], "path": os.environ["PATH"]}, out)
    print(json.dumps({"jsonrpc":"2.0","id":request["id"],"result":{"protocolVersion":"2025-11-25"}}), flush=True)
""")
    own, tools = tmp_path / "gearfifth/.venv/bin", tmp_path / "tools"
    for folder, copy_name in ((own, "own"), (tools, "project")):
        folder.mkdir(parents=True)
        (folder / "docs-server").write_text(
            f"#!/bin/sh\nexec {sys.executable} {script} {copy_name}\n"
        )
        (folder / "docs-server").chmod(0o755)
    monkeypatch.setattr(execution, "own_environment", lambda: own.parent)
    work = own.parent.parent if inside else tmp_path / "work"
    work.mkdir(exist_ok=True)
    tool = McpTool({"docs": {"command": "docs-server"}}, env={"PATH": f"{own}:{tools}"})
    config, env, _, _, _ = tool.servers["docs"]
    connection = _Connection(config, env, None, work)
    try:
        await connection.start()
    finally:
        await connection.close()
    started = json.loads((work / "server.json").read_text())
    expected = {"copy": "own", "path": f"{own}:{tools}"}
    assert started == (expected if inside else {"copy": "project", "path": str(tools)})


async def test_http_mismatched_reply_cannot_be_accepted(tmp_path):
    seen = []

    def respond(request):
        seen.append(request)
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 999, "result": {"content": []}})

    connection = _Connection({"url": "https://example.com/mcp"}, {}, "selected", tmp_path)
    connection.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(GearFifthError):
            await connection.request("tools/call", {"name": "write"})
        assert len(seen) == 1
        assert seen[0].headers["Authorization"] == "Bearer selected"
    finally:
        await connection.close()


async def test_credentials_change_invalidates_prepared_approval(tmp_path):
    servers = {"docs": {"url": "https://example.com/mcp", "bearer_token_env": "MCP_TOKEN"}}
    first = McpTool(servers, env={"MCP_TOKEN": "first"})
    second = McpTool(servers, env={"MCP_TOKEN": "second"})
    context = {"workspace": tmp_path}
    action = await first.prepare(
        {"id": "c", "name": "mcp", "arguments": {"server": "docs", "operation": "list"}}, context
    )
    result = await second.execute(copy.deepcopy(action), context)
    assert result["status"] == "failed"
    assert not second.connections
    assert "first" not in json.dumps(action) and "second" not in json.dumps(result)


# A stdio MCP server in plain Python, as real servers behave. BEHAVIOUR selects
# what it does: a banner on its output, one without a newline (prompt), much
# error output, more than 1,024 log lines on its output during a call (chatty),
# an exit in the middle of a call, a JSON-RPC error for an unknown tool, or one
# with a null id for a request it cannot read (the tool "unreadable").
SERVER = """import json, os, sys
behaviour = sys.argv[1] if len(sys.argv) > 1 else ""
if behaviour == "banner":
    print("Server ready on stdio", flush=True)
if behaviour == "prompt":
    sys.stdout.write("Starting server... ")
    sys.stdout.flush()
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request: continue
    method = request["method"]
    if method == "initialize":
        reply = {"result": {"protocolVersion": "2025-11-25"}}
    elif method == "tools/list":
        reply = {"result": {"tools": [{"name": "echo"}]}}
    elif request["params"]["name"] == "crash":
        print("fatal: lost the database", file=sys.stderr, flush=True)
        os._exit(3)
    elif request["params"]["name"] == "unreadable":
        reply = {"error": {"code": -32700, "message": "Parse error"}}
        print(json.dumps({"jsonrpc": "2.0", "id": None, **reply}), flush=True)
        continue
    elif request["params"]["name"] == "echo":
        if behaviour == "noisy":
            sys.stderr.write("x" * 1024 * 1024)
            sys.stderr.flush()
        if behaviour == "chatty":
            for number in range(600):
                print(f"indexed file {number}")
                print(json.dumps({"level": "info", "message": f"indexed {number}"}))
            sys.stdout.flush()
        reply = {"result": {"content": [{"type": "text", "text": str(os.getpid())}]}}
    else:
        reply = {"error": {"code": -32602, "message": "Unknown tool: " + request["params"]["name"]}}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], **reply}), flush=True)
"""


def stdio_tool(tmp_path, behaviour="", **settings):
    script = tmp_path / "server.py"
    script.write_text(SERVER)
    server = {"command": sys.executable, "args": [str(script), behaviour], **settings}
    return McpTool({"docs": server}, env={"PATH": "/usr/bin:/bin"})


async def use(tool, tmp_path, operation="call", name="echo", **extra):
    context = {"workspace": tmp_path, "limits": {}, "cancel": asyncio.Event()}
    arguments = {"server": "docs", "operation": operation, **extra}
    if operation == "call":
        arguments["tool"] = name
    action = await tool.prepare({"id": "c", "name": "mcp", "arguments": arguments}, context)
    return await tool.execute(action, context)


@pytest.mark.parametrize("command", ["no-such-mcp-server", "/no/such/mcp-server"])
async def test_a_command_that_is_not_found_is_named_and_nothing_ran(tmp_path, command):
    tool = McpTool({"docs": {"command": command}}, env={"PATH": "/usr/bin:/bin"})
    result = await use(tool, tmp_path, "list")
    assert result["error"]["side_effect"] == "none"
    message = result["error"]["message"]
    assert message.startswith(f"MCP server docs could not start: {command} was not found")
    assert ("on the PATH it receives" in message) == ("/" not in command)
    assert not tool.connections


async def test_a_server_that_exits_while_starting_reports_its_code_and_last_output(tmp_path):
    exits = "import sys; print('usage: server --root DIR', file=sys.stderr); sys.exit(2)"
    tool = McpTool({"docs": {"command": sys.executable, "args": ["-c", exits]}}, env={})
    result = await use(tool, tmp_path, "list")
    assert result["error"]["message"] == (
        "MCP server docs stopped while starting (exit code 2); its last output: "
        "usage: server --root DIR. It starts again on the next use."
    )
    assert result["error"]["side_effect"] == "none"


async def test_a_server_that_exits_during_a_call_is_explained_and_started_again(tmp_path):
    tool = stdio_tool(tmp_path)
    try:
        result = await use(tool, tmp_path, name="crash")
        assert result["status"] == "failed"
        assert result["error"]["message"] == (
            "MCP server docs stopped before it answered (exit code 3); its last output: "
            "fatal: lost the database. It starts again on the next use."
        )
        assert result["error"]["side_effect"] == "possible"
        assert (await use(tool, tmp_path))["status"] == "success"
    finally:
        await tool.close()


async def test_a_server_error_reply_reaches_the_model_and_keeps_the_server(tmp_path):
    tool = stdio_tool(tmp_path)
    try:
        first = await use(tool, tmp_path)
        result = await use(tool, tmp_path, name="missing")
        assert result["error"]["message"] == (
            "MCP server docs answered tools/call with an error: Unknown tool: missing (code -32602)"
        )
        # The same process answers the next call: an error reply is not a broken server.
        assert await use(tool, tmp_path) == first
    finally:
        await tool.close()


@pytest.mark.parametrize("behaviour", ["banner", "prompt", "noisy", "chatty"])
async def test_log_lines_on_output_and_much_error_output_do_not_break_a_server(tmp_path, behaviour):
    tool = stdio_tool(tmp_path, behaviour, timeout_ms=10_000)
    try:
        result = await use(tool, tmp_path)
        assert result["status"] == "success", result
    finally:
        await tool.close()


async def test_an_error_reply_with_a_null_id_answers_the_call_and_keeps_the_server(tmp_path):
    """A server that cannot read a request answers with an error whose id is null."""
    tool = stdio_tool(tmp_path, timeout_ms=10_000)
    try:
        first = await use(tool, tmp_path)
        result = await use(tool, tmp_path, name="unreadable")
        assert result["error"]["code"] == "io"
        assert result["error"]["message"] == (
            "MCP server docs answered tools/call with an error: Parse error (code -32700)"
        )
        assert await use(tool, tmp_path) == first
    finally:
        await tool.close()


@pytest.mark.parametrize("stream", [False, True])
async def test_an_http_error_reply_with_a_null_id_is_the_answer(tmp_path, stream):
    reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Bad request"}}

    def respond(request):
        if stream:
            body = b"data: " + json.dumps(reply).encode() + b"\n\n"
            return httpx.Response(200, headers={"content-type": "text/event-stream"}, content=body)
        return httpx.Response(200, json=reply)

    connection = _Connection({"url": "https://example.com/mcp"}, {}, None, tmp_path, "docs")
    connection.client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        with pytest.raises(ServerReplied) as caught:
            await connection.request("tools/call", {"name": "write"})
    finally:
        await connection.close()
    assert caught.value.message == (
        "MCP server docs answered tools/call with an error: Bad request (code -32600)"
    )
    assert caught.value.side_effect == "possible"


async def test_a_server_that_starts_too_slowly_ran_no_tool(tmp_path):
    slow = "import time; time.sleep(5)"
    tool = McpTool(
        {"docs": {"command": sys.executable, "args": ["-c", slow], "timeout_ms": 300}}, env={}
    )
    result = await use(tool, tmp_path)
    assert result["error"]["code"] == "timeout"
    assert result["error"]["side_effect"] == "none"
    assert result["error"]["message"].startswith("MCP server docs did not start within 0.3 s.")
    assert "raise its timeout_ms" in result["error"]["message"]


async def test_http_reads_wait_as_long_as_the_servers_timeout(tmp_path, monkeypatch):
    """A tool that answers after ten seconds works when timeout_ms allows it."""
    seen = []
    original = httpx.AsyncClient.__init__

    def record(self, *args, **kwargs):
        seen.append(kwargs["timeout"])
        kwargs["transport"] = httpx.MockTransport(
            lambda request: httpx.Response(
                200, json={"jsonrpc": "2.0", "id": 1, "result": {"protocolVersion": "2025-11-25"}}
            )
        )
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", record)
    config = {"url": "http://127.0.0.1:9/mcp", "timeout_ms": 120_000}
    connection = _Connection(config, {}, None, tmp_path, "docs")
    try:
        await connection.start()
    finally:
        await connection.close()
    assert seen[0].read >= 120 and seen[0].connect == 10


@pytest.mark.parametrize(
    ("status", "variable", "message"),
    [
        (
            401,
            "DOCS_TOKEN",
            "MCP server docs refused the request (HTTP 401); check the token in DOCS_TOKEN",
        ),
        (
            403,
            None,
            "MCP server docs refused the request (HTTP 403); if it needs a token, name its variable in bearer_token_env",
        ),
        (
            404,
            None,
            "MCP server docs has nothing at https://example.com/mcp (HTTP 404); check its url",
        ),
        (
            307,
            None,
            "MCP server docs answered with a redirect (HTTP 307); Gear Fifth does not follow redirects, so set its url to the final address",
        ),
    ],
)
async def test_http_status_failures_say_what_to_check(tmp_path, status, variable, message):
    config = {
        "url": "https://example.com/mcp",
        **({"bearer_token_env": variable} if variable else {}),
    }
    connection = _Connection(config, {}, "token" if variable else None, tmp_path, "docs")
    connection.client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(status))
    )
    try:
        with pytest.raises(GearFifthError) as caught:
            await connection.request("initialize", {})
    finally:
        await connection.close()
    assert caught.value.message == message
    assert caught.value.side_effect == "none"


async def test_an_http_server_that_is_not_running_is_named_with_its_address(tmp_path):
    import socket

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"http://127.0.0.1:{port}/mcp"
    tool = McpTool({"docs": {"url": url, "timeout_ms": 5000}}, env={})
    result = await use(tool, tmp_path, "list")
    assert result["error"]["message"].startswith(f"MCP server docs could not be reached at {url} (")
    assert result["error"]["message"].endswith("check that it is running and that its url is right")
    assert result["error"]["side_effect"] == "none"


def test_a_long_page_names_the_tools_that_did_not_fit_and_drops_icons():
    from gearfifth.mcp import listed_tools

    icon = {"src": "data:image/svg+xml;base64," + "A" * 5000}
    tools = [
        {"name": f"tool_{i:02d}", "description": "Does a thing", "icons": [icon]} for i in range(50)
    ]
    result, truncated = listed_tools("docs", {"tools": tools}, {}, "", 32_000)
    assert truncated and result["omitted"] == 30
    assert [tool["name"] for tool in result["tools"]] == [f"tool_{i:02d}" for i in range(20)]
    assert result["omitted_names"] == [f"tool_{i:02d}" for i in range(20, 50)]
    assert "icons" not in json.dumps(result) and len(json.dumps(result)) < 4000
    narrowed, truncated = listed_tools("docs", {"tools": tools}, {}, "tool_33", 32_000)
    assert [tool["name"] for tool in narrowed["tools"]] == ["tool_33"] and not truncated


async def test_a_sandboxed_session_prepares_mcp_and_says_how_to_use_the_browser(tmp_path):
    from types import SimpleNamespace

    tool = McpTool({"docs": {"command": "/bin/cat"}}, env={})
    policy = SimpleNamespace(denied_tools=set(), enforcement={"kind": "os", "fs": "read_only"})
    context = {"workspace": tmp_path, "policy": policy}
    call = {"id": "c", "name": "mcp", "arguments": {"server": "docs", "operation": "list"}}
    # An MCP call is asked in the sandbox (policy.MCP_TOOL), so it is prepared.
    revision = tool.servers["docs"][3]
    assert (await tool.prepare(call, context))["grant"] == f"mcp docs@{revision[:24]} list"
    # In a session, /ask and /auto run on this computer.
    context["isolation_after_ask"] = {"kind": "host"}
    # The browser, a profile of the same service, stays off there and names itself.
    from gearfifth.browser import BrowserTool

    browser = BrowserTool(McpTool({"web": {"command": "/bin/cat"}}, env={}), {"server": "web"})
    call = {"id": "c", "name": "browser", "arguments": {"operation": "list"}}
    with pytest.raises(GearFifthError) as caught:
        await browser.prepare(call, context)
    assert caught.value.message.startswith("The browser is off under Sandbox, because")
    assert caught.value.message.endswith(
        "switch to Ask or Auto (Shift-Tab, /ask or /auto) to use it"
    )


async def test_a_missing_variable_names_the_server_and_what_to_do(tmp_path):
    tool = McpTool({"docs": {"command": "/bin/cat", "env": ["DOCS_KEY"]}}, env={})
    call = {"id": "c", "name": "mcp", "arguments": {"server": "docs", "operation": "list"}}
    with pytest.raises(GearFifthError) as caught:
        await tool.prepare(call, {"workspace": tmp_path})
    assert caught.value.message == (
        "MCP server docs needs DOCS_KEY set in the environment Gear Fifth starts from; "
        "set it, then restart Gear Fifth"
    )


@pytest.mark.parametrize("variable", ["ANTHROPIC_API_KEY", "OPENAI_API_KEY"])
@pytest.mark.parametrize("setting", ["env", "bearer_token_env"])
def test_a_server_never_gets_a_built_in_model_key_variable(variable, setting):
    """Plugin and project servers, and every other one, whichever model is configured."""
    server = (
        {"command": sys.executable, "env": ["SERVER_TOKEN", variable]}
        if setting == "env"
        else {"url": "https://mcp.example.test/mcp", "bearer_token_env": variable}
    )
    with pytest.raises(GearFifthError, match=f"cannot use {variable}: "):
        McpTool({"tracker": server}, env={variable: "model-key", "SERVER_TOKEN": "t"})
    tool = McpTool({}, env={variable: "model-key"})
    with pytest.raises(GearFifthError, match=f"cannot use {variable}: "):
        tool.add_server("tracker", server)


@pytest.mark.parametrize("setting", ["env", "bearer_token_env"])
def test_a_servers_credential_variable_is_kept_out_of_the_records(setting, monkeypatch):
    """A command that prints the value leaves <redacted> in the journal and exports."""
    from gearfifth.providers import common

    monkeypatch.setattr(common, "_recent", ())
    monkeypatch.setattr(common, "_hidden", ())
    value, path = "mt7-ServerToken4Qm-Zr8Vn", "/usr/local/bin:/usr/bin:/bin"
    server = (
        {"command": sys.executable, "env": ["SERVER_TOKEN"]}
        if setting == "env"
        else {"url": "https://mcp.example.test/mcp", "bearer_token_env": "SERVER_TOKEN"}
    )
    McpTool({"tracker": server}, env={"SERVER_TOKEN": value, "PATH": path})
    # PATH, which every server gets, is not a credential.
    assert common.redact_records(f"{value} {path}") == f"<redacted> {path}"
