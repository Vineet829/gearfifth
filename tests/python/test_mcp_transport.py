"""MCP over HTTP: Streamable HTTP, the older HTTP+SSE transport and the choice between them.

The server is an imitation on loopback that speaks both transports, as a real server
would: Streamable HTTP at /mcp, and the transport of protocol 2024-11-05 at /sse (an
event stream whose first event names the address for messages, /messages).
"""

import asyncio
import json
import queue
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest

from gearfifth.mcp import McpTool, _Connection, validate_servers
from gearfifth.protocol import GearFifthError

TOOLS = [{"name": "echo", "inputSchema": {"type": "object"}}]


def ROOT(folder):
    return folder.resolve().as_uri()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _send(self, status, payload=None, headers=()):
        body = json.dumps(payload).encode() if payload is not None else b""
        self.send_response(status)
        for key, value in headers:
            self.send_header(key, value)
        if payload is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _stream(self, events, first=b"", headers=()):
        """Write an event stream until ``events`` gives None."""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        for key, value in headers:
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(first)
            self.wfile.flush()
            while (item := events.get()) is not None:
                self.wfile.write(item)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _record(self, verb, body=None):
        srv = self.server
        with srv.lock:
            srv.log.append((verb, self.path, {k.lower(): v for k, v in self.headers.items()}, body))

    def do_GET(self):
        srv = self.server
        self._record("GET")
        path = urlsplit(self.path).path
        if path == "/sse" and srv.older:
            if srv.get_status:
                return self._send(srv.get_status)
            events = queue.Queue()
            with srv.lock:
                srv.number += 1
                session = str(srv.number)
                srv.streams[session] = events
            endpoint = srv.endpoint or f"/messages?session={session}"
            self._stream(events, f"event: endpoint\ndata: {endpoint}\n\n".encode())
            with srv.lock:
                srv.streams.pop(session, None)
        elif path == "/mcp" and srv.streamable and srv.listening:
            events = queue.Queue()
            with srv.lock:
                srv.listeners.append(events)
            self._stream(events)
        else:
            self._send(405)

    def do_POST(self):
        srv = self.server
        length = int(self.headers.get("Content-Length") or 0)
        message = json.loads(self.rfile.read(length))
        self._record("POST", message)
        path = urlsplit(self.path).path
        if "method" not in message:
            # The client's answer to one of the server's own requests.
            with srv.replied:
                srv.replies[message.get("id")] = message
                srv.replied.notify_all()
            return self._send(202)
        if path != "/messages" and srv.post_status:
            status, body = srv.post_status
            return self._send(status, body)
        if path == "/mcp" and srv.streamable:
            return self._streamable(message)
        if path == "/messages" and srv.older:
            session = parse_qs(urlsplit(self.path).query).get("session", [""])[0]
            events = srv.streams.get(session)
            if events is None:
                return self._send(404)
            self._send(202)
            if "id" in message:
                reply = srv.answer(message, lambda item: events.put(sse(item)))
                events.put(None if reply is DROP else sse(reply))
            return None
        self._send(srv.unknown_status)

    def _streamable(self, message):
        srv = self.server
        if "id" not in message:
            return self._send(202)
        if message["method"] == "initialize":
            with srv.lock:
                srv.number += 1
                session = f"session-{srv.number}"
                srv.sessions.add(session)
            reply = srv.answer(message, None)
            return self._send(200, reply, [("Mcp-Session-Id", session)])
        if self.headers.get("Mcp-Session-Id") not in srv.sessions:
            return self._send(404)
        if not srv.streamed:
            return self._send(200, srv.answer(message, None))
        events = queue.Queue()

        def run():
            reply = srv.answer(message, lambda item: events.put(sse(item)))
            events.put(None if reply is DROP else sse(reply))
            events.put(None)

        threading.Thread(target=run, daemon=True).start()
        self._stream(events)


DROP = object()


def sse(message):
    return f"event: message\ndata: {json.dumps(message)}\n\n".encode()


class Imitation(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self):
        super().__init__(("127.0.0.1", 0), Handler)
        self.lock = threading.Lock()
        self.replied = threading.Condition()
        self.log, self.calls, self.initialized = [], [], []
        self.streams, self.listeners, self.sessions, self.replies = {}, [], set(), {}
        self.number = 0
        self.streamable, self.older, self.listening, self.streamed = True, False, False, False
        self.version = "2025-11-25"
        self.post_status = self.get_status = None
        self.unknown_status = 404
        self.endpoint = None

    @property
    def url(self):
        return f"http://127.0.0.1:{self.server_port}"

    def requests(self, verb=None, path=None):
        with self.lock:
            return [
                entry
                for entry in self.log
                if (verb is None or entry[0] == verb)
                and (path is None or urlsplit(entry[1]).path == path)
            ]

    def methods(self, path=None):
        posts = self.requests("POST", path)
        return [body["method"] for _, _, _, body in posts if "method" in body]

    def ask(self, push, method, identifier):
        push({"jsonrpc": "2.0", "id": identifier, "method": method})
        with self.replied:
            self.replied.wait_for(lambda: identifier in self.replies, 5)
            return self.replies.get(identifier)

    def answer(self, message, push):
        method, identifier = message["method"], message["id"]
        if method == "initialize":
            self.initialized.append(message["params"])
            result = {
                "protocolVersion": self.version,
                "capabilities": {"tools": {"listChanged": True}},
                "serverInfo": {"name": "imitation", "version": "1"},
            }
        elif method == "tools/list":
            result = {"tools": TOOLS}
        elif method == "tools/call":
            name = message["params"]["name"]
            with self.lock:
                self.calls.append(name)
            if name == "drop":
                return DROP
            if name == "huge":
                push(
                    {"jsonrpc": "2.0", "method": "notifications/message", "params": "x" * 3_000_000}
                )
            if name == "ask":
                answers = [self.ask(push, m, f"s-{m}") for m in ("ping", "roots/list", "x/y")]
                result = {"content": [{"type": "text", "text": json.dumps(answers)}]}
            else:
                if name == "announce":
                    for kind in ("tools", "prompts"):
                        push({"jsonrpc": "2.0", "method": f"notifications/{kind}/list_changed"})
                result = {"content": [{"type": "text", "text": "done " + name}]}
        else:
            return {"jsonrpc": "2.0", "id": identifier, "error": {"code": -32601, "message": "no"}}
        return {"jsonrpc": "2.0", "id": identifier, "result": result}

    def close_streams(self):
        with self.lock:
            for events in [*self.streams.values(), *self.listeners]:
                events.put(None)
            self.listeners.clear()


@contextmanager
def imitation():
    srv = Imitation()
    threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True).start()
    try:
        yield srv
    finally:
        srv.close_streams()
        srv.shutdown()
        srv.server_close()


def tool_for(url, **settings):
    server = {"url": url, "timeout_ms": 5000, **settings}
    return McpTool({"docs": server}, env={})


async def use(tool, tmp_path, operation="call", name="echo", lines=None):
    async def emit(event):
        if lines is not None:
            lines.append(event["chunk"])

    context = {"workspace": tmp_path, "limits": {}, "cancel": asyncio.Event(), "emit": emit}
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


# -------------------------------------------------- the older transport and the fallback


async def test_a_server_with_only_the_older_transport_is_used_through_it(tmp_path):
    with imitation() as srv:
        srv.streamable, srv.older = False, True
        tool = McpTool(
            {"docs": {"url": srv.url + "/sse", "bearer_token_env": "DOCS_TOKEN"}},
            env={"DOCS_TOKEN": "secret"},
        )
        try:
            listed = await use(tool, tmp_path, "list")
            called = await use(tool, tmp_path)
            assert listed["status"] == called["status"] == "success", (listed, called)
            assert json.loads(called["output"])["content"][0]["text"] == "done echo"
            assert tool.connections["docs"].transport == "sse"
        finally:
            await tool.close()
        # Streamable HTTP was tried once; then one event stream carried every reply.
        assert [(verb, urlsplit(path).path) for verb, path, _, _ in srv.log[:3]] == [
            ("POST", "/sse"),
            ("GET", "/sse"),
            ("POST", "/messages"),
        ]
        assert len(srv.requests("GET")) == 1 and srv.calls == ["echo"]
        # The first initialize is the refused POST to /sse.
        assert srv.methods() == ["initialize", "initialize", "notifications/initialized"] + [
            "tools/list",
            "tools/call",
        ]
        assert all(h["authorization"] == "Bearer secret" for _, _, h, _ in srv.log)


@pytest.mark.parametrize("status", [400, 404, 405])
async def test_the_statuses_the_specification_names_lead_to_the_older_transport(tmp_path, status):
    with imitation() as srv:
        srv.older, srv.post_status = True, (status, None)
        connection = _Connection({"url": srv.url + "/sse"}, {}, None, tmp_path, "docs")
        try:
            await connection.start()
            assert connection.transport == "sse" and connection.ready
            assert (await connection.request("tools/list", {}))["tools"] == TOOLS
        finally:
            await connection.close()


@pytest.mark.parametrize(
    ("status", "message"),
    [
        (500, "MCP server docs answered HTTP 500"),
        (401, "MCP server docs refused the request (HTTP 401); if it needs a token, name"),
        (403, "MCP server docs refused the request (HTTP 403); if it needs a token, name"),
    ],
)
async def test_other_statuses_do_not_lead_to_the_older_transport(tmp_path, status, message):
    with imitation() as srv:
        srv.older, srv.post_status = True, (status, None)
        connection = _Connection({"url": srv.url + "/sse"}, {}, None, tmp_path, "docs")
        try:
            with pytest.raises(GearFifthError) as caught:
                await connection.start()
        finally:
            await connection.close()
        assert caught.value.message.startswith(message) and caught.value.side_effect == "none"
        assert not srv.requests("GET")


async def test_an_address_without_either_transport_keeps_the_first_answer(tmp_path):
    with imitation() as srv:
        srv.streamable = False
        connection = _Connection({"url": srv.url + "/nothing"}, {}, None, tmp_path, "docs")
        try:
            with pytest.raises(GearFifthError) as caught:
                await connection.start()
        finally:
            await connection.close()
        assert caught.value.message == (
            f"MCP server docs has nothing at {srv.url}/nothing (HTTP 404); check its url"
        )
        assert [verb for verb, _, _, _ in srv.log] == ["POST", "GET"]


async def test_a_server_of_the_newer_revision_is_named_and_not_tried_with_the_older_one(tmp_path):
    error = {
        "code": -32022,
        "message": "Unsupported protocol version",
        "data": {"supported": ["2026-07-28"], "requested": "2025-11-25"},
    }
    with imitation() as srv:
        srv.older = True
        srv.post_status = (400, {"jsonrpc": "2.0", "id": 1, "error": error})
        connection = _Connection({"url": srv.url + "/mcp"}, {}, None, tmp_path, "docs")
        try:
            with pytest.raises(GearFifthError) as caught:
                await connection.start()
        finally:
            await connection.close()
        assert caught.value.message == (
            "MCP server docs uses MCP protocol version 2026-07-28, and Gear Fifth speaks "
            "2024-11-05, 2025-03-26, 2025-06-18 and 2025-11-25; use a version of the server "
            "that supports one of these"
        )
        # A newer-revision error without a list of versions is not a reason to fall back.
        error = {"code": -32020, "message": "Header mismatch: Mcp-Method is missing"}
        srv.post_status = (400, {"jsonrpc": "2.0", "id": 1, "error": error})
        connection = _Connection({"url": srv.url + "/mcp"}, {}, None, tmp_path, "docs")
        try:
            with pytest.raises(GearFifthError) as caught:
                await connection.start()
        finally:
            await connection.close()
        assert caught.value.message.startswith(
            "MCP server docs answered HTTP 400 with an error that only servers of a newer MCP "
            "revision send: Header mismatch: Mcp-Method is missing (code -32020)"
        )
        assert not srv.requests("GET")


async def test_an_endpoint_on_another_server_is_refused(tmp_path):
    with imitation() as srv, imitation() as other:
        srv.streamable, srv.older = False, True
        srv.endpoint = other.url + "/messages?session=1"
        connection = _Connection({"url": srv.url + "/sse"}, {}, "secret", tmp_path, "docs")
        try:
            with pytest.raises(GearFifthError) as caught:
                await connection.start()
        finally:
            await connection.close()
        assert caught.value.message == (
            f"MCP server docs asked for messages to go to 127.0.0.1:{other.server_port}, which "
            "is not the server at its url; Gear Fifth sends them only there"
        )
        assert not other.log


async def test_the_transport_setting_forces_one_transport(tmp_path):
    with imitation() as srv:
        srv.older = True
        connection = _Connection(
            {"url": srv.url + "/sse", "transport": "sse"}, {}, None, tmp_path, "docs"
        )
        try:
            await connection.start()
        finally:
            await connection.close()
        assert srv.log[0][:2] == ("GET", "/sse") and connection.transport == "sse"
        srv.log.clear()
        srv.streamable = False
        connection = _Connection(
            {"url": srv.url + "/sse", "transport": "streamable-http"}, {}, None, tmp_path, "docs"
        )
        try:
            with pytest.raises(GearFifthError):
                await connection.start()
        finally:
            await connection.close()
        assert [verb for verb, _, _, _ in srv.log] == ["POST"]


@pytest.mark.parametrize(
    "server",
    [
        {"url": "https://example.com/mcp", "transport": "websocket"},
        {"url": "https://example.com/mcp", "transport": ""},
        {"command": "/bin/cat", "transport": "sse"},
    ],
)
def test_an_unknown_transport_setting_is_refused(server):
    with pytest.raises(GearFifthError) as caught:
        validate_servers({"docs": server})
    assert caught.value.message == (
        'MCP transport is "streamable-http" or "sse", and only for a server with a url'
    )


async def test_the_older_transport_keeps_the_limits_and_never_sends_a_call_twice(tmp_path):
    with imitation() as srv:
        srv.streamable, srv.older = False, True
        tool = tool_for(srv.url + "/sse")
        try:
            dropped = await use(tool, tmp_path, name="drop")
            assert dropped["error"]["message"] == (
                "MCP server docs closed the connection before it answered; it was not retried "
                "and may have had side effects"
            )
            assert dropped["error"]["side_effect"] == "possible"
            huge = await use(tool, tmp_path, name="huge")
            assert huge["error"]["message"] == "MCP response exceeded 2 MiB"
            assert huge["error"]["side_effect"] == "possible"
            # The next use connects again, with a new event stream.
            assert (await use(tool, tmp_path))["status"] == "success"
        finally:
            await tool.close()
        assert srv.calls == ["drop", "huge", "echo"]
        assert len(srv.requests("GET", "/sse")) == 3


async def test_a_call_that_takes_too_long_on_the_older_transport_is_not_sent_again(tmp_path):
    with imitation() as srv:
        srv.streamable, srv.older = False, True
        tool = tool_for(srv.url + "/sse", timeout_ms=1000)
        original = srv.answer

        def slow(message, push):
            if message["method"] == "tools/call":
                time.sleep(1.5)
            return original(message, push)

        srv.answer = slow
        try:
            result = await use(tool, tmp_path)
        finally:
            await tool.close()
        assert result["error"]["code"] == "timeout" and result["error"]["side_effect"] == "possible"
        await until(lambda: srv.calls)
        assert srv.calls == ["echo"] and srv.methods().count("tools/call") == 1


# --------------------------------------------------------------- repairs over HTTP


async def test_an_event_stream_that_closed_while_idle_is_opened_again_for_the_next_call(
    tmp_path,
):
    with imitation() as srv:
        srv.streamable, srv.older = False, True
        tool = tool_for(srv.url + "/sse")
        lines = []
        try:
            assert (await use(tool, tmp_path))["status"] == "success"
            first = tool.connections["docs"]
            srv.close_streams()
            await until(lambda: first._listener.done())
            result = await use(tool, tmp_path, lines=lines)
            assert result["status"] == "success", result
            assert tool.connections["docs"] is first
        finally:
            await tool.close()
        assert lines == ["The event stream of MCP server docs closed; connecting again.\n"]
        assert srv.calls == ["echo", "echo"]
        assert srv.methods("/messages").count("initialize") == 2


async def test_an_ended_session_is_started_again_for_a_listing_but_a_call_is_not_resent(
    tmp_path,
):
    with imitation() as srv:
        tool = tool_for(srv.url + "/mcp")
        lines = []
        try:
            assert (await use(tool, tmp_path, "list"))["status"] == "success"
            srv.sessions.clear()
            listed = await use(tool, tmp_path, "list", lines=lines)
            assert listed["status"] == "success", listed
            assert lines == ["MCP server docs ended the session; starting a new one.\n"]
            srv.sessions.clear()
            called = await use(tool, tmp_path)
            assert called["error"]["message"] == (
                "MCP server docs no longer knows this session (HTTP 404); the next use starts a "
                "new one; it was not retried and may have had side effects"
            )
            assert called["error"]["side_effect"] == "possible"
            assert (await use(tool, tmp_path))["status"] == "success"
        finally:
            await tool.close()
        assert srv.methods().count("tools/call") == 2 and srv.calls == ["echo"]
        assert srv.methods().count("initialize") == 3


async def test_a_session_ended_on_the_older_transport_is_started_again_for_a_listing(tmp_path):
    with imitation() as srv:
        srv.streamable, srv.older = False, True
        tool = tool_for(srv.url + "/sse")
        try:
            assert (await use(tool, tmp_path, "list"))["status"] == "success"
            # The server forgets the session but keeps the stream open.
            with srv.lock:
                srv.streams = {"gone": events for events in srv.streams.values()}
            assert (await use(tool, tmp_path, "list"))["status"] == "success"
        finally:
            await tool.close()
        assert srv.methods("/messages").count("initialize") == 2


async def test_an_http_server_that_keeps_failing_is_not_tried_on_every_use(tmp_path):
    with imitation() as srv:
        srv.post_status = (500, None)
        tool = tool_for(srv.url + "/mcp")
        lines = []
        results = [await use(tool, tmp_path, "list", lines=lines) for _ in range(4)]
    messages = [r["error"]["message"] for r in results]
    assert messages[:3] == ["MCP server docs answered HTTP 500"] * 3
    assert messages[3] == (
        "MCP server docs failed 3 times in a row, so Gear Fifth does not start it again in "
        "this session. The last failure: MCP server docs answered HTTP 500. Check it with "
        "gearfifth mcp test docs, then start a new session."
    )
    assert lines == [
        "MCP server docs failed last time; connecting again (attempt 2 of 3).\n",
        "MCP server docs failed last time; connecting again (attempt 3 of 3).\n",
    ]
    assert len(srv.requests("POST")) == 3 and not tool.connections


# ----------------------------------------------- messages the server sends on its own


async def test_streamable_http_answers_the_servers_requests_on_the_reply_stream(tmp_path):
    with imitation() as srv:
        srv.streamed = True
        # roots/list is answered only for a server with roots = true.
        tool = tool_for(srv.url + "/mcp", roots=True)
        try:
            result = await use(tool, tmp_path, name="ask")
        finally:
            await tool.close()
        assert result["status"] == "success", result
        answers = json.loads(json.loads(result["output"])["content"][0]["text"])
        assert answers == [
            {"jsonrpc": "2.0", "id": "s-ping", "result": {}},
            {
                "jsonrpc": "2.0",
                "id": "s-roots/list",
                "result": {"roots": [{"uri": ROOT(tmp_path), "name": tmp_path.resolve().name}]},
            },
            {
                "jsonrpc": "2.0",
                "id": "s-x/y",
                "error": {"code": -32601, "message": "Method not found"},
            },
        ]
        # ... which declares it.
        assert srv.initialized[0]["capabilities"] == {"roots": {}}
        # The answers went to the server with the session and the negotiated version.
        replies = [h for _, _, h, body in srv.requests("POST") if "method" not in body]
        assert len(replies) == 3
        assert all(h["mcp-session-id"] == "session-1" for h in replies)
        assert all(h["mcp-protocol-version"] == "2025-11-25" for h in replies)


async def test_the_older_transport_answers_the_servers_requests_at_its_endpoint(tmp_path):
    with imitation() as srv:
        srv.streamable, srv.older = False, True
        tool = tool_for(srv.url + "/sse", roots=True)
        try:
            result = await use(tool, tmp_path, name="ask")
        finally:
            await tool.close()
        answers = json.loads(json.loads(result["output"])["content"][0]["text"])
        assert [answer.get("result", answer.get("error")) for answer in answers] == [
            {},
            {"roots": [{"uri": ROOT(tmp_path), "name": tmp_path.resolve().name}]},
            {"code": -32601, "message": "Method not found"},
        ]
        replies = [path for _, path, _, body in srv.requests("POST") if "method" not in body]
        paths = {urlsplit(path).path for path in replies}
        assert paths == {"/messages"}


@pytest.mark.parametrize("older", [False, True])
async def test_announced_changes_are_recorded_until_the_list_is_fetched_again(tmp_path, older):
    with imitation() as srv:
        srv.streamable, srv.older, srv.streamed = not older, older, True
        connection = _Connection(
            {"url": srv.url + ("/sse" if older else "/mcp")}, {}, None, tmp_path, "docs"
        )
        try:
            await connection.start()
            await connection.request("tools/call", {"name": "announce"})
            assert connection.changed == {"tools", "prompts"}
            await connection.request("tools/list", {"cursor": "page-2"})
            assert connection.changed == {"tools", "prompts"}
            await connection.request("tools/list", {})
            assert connection.changed == {"prompts"}
        finally:
            await connection.close()


async def test_the_listening_stream_of_streamable_http_brings_announcements_and_requests(
    tmp_path,
):
    with imitation() as srv:
        srv.listening = True
        connection = _Connection({"url": srv.url + "/mcp"}, {}, None, tmp_path, "docs")
        try:
            await connection.start()
            await until(lambda: srv.listeners)
            listening = [h for verb, _, h, _ in srv.log if verb == "GET"]
            assert listening[0]["mcp-session-id"] == "session-1"
            assert listening[0]["accept"] == "text/event-stream"
            srv.listeners[0].put(
                sse({"jsonrpc": "2.0", "method": "notifications/tools/list_changed"})
            )
            srv.listeners[0].put(sse({"jsonrpc": "2.0", "id": 7, "method": "ping"}))
            await until(lambda: "tools" in connection.changed and 7 in srv.replies)
            assert srv.replies[7] == {"jsonrpc": "2.0", "id": 7, "result": {}}
            # A stream that ends is opened again before the next request, a few times.
            srv.close_streams()
            await until(lambda: connection._listener.done())
            await connection.request("tools/list", {})
            await until(lambda: srv.listeners)
        finally:
            await connection.close()
        assert len(srv.requests("GET")) == 2


async def test_a_server_without_a_listening_stream_is_not_asked_again(tmp_path):
    with imitation() as srv:
        connection = _Connection({"url": srv.url + "/mcp"}, {}, None, tmp_path, "docs")
        try:
            await connection.start()
            await until(lambda: connection._listener.done())
            for _ in range(3):
                await connection.request("tools/list", {})
        finally:
            await connection.close()
        assert len(srv.requests("GET")) == 1


# ------------------------------------------------------------------- protocol versions


@pytest.mark.parametrize("older", [False, True])
async def test_an_older_version_the_server_answers_with_is_used_and_sent_in_the_header(
    tmp_path, older
):
    with imitation() as srv:
        srv.streamable, srv.older = not older, older
        srv.version = "2024-11-05" if older else "2025-03-26"
        connection = _Connection(
            {"url": srv.url + ("/sse" if older else "/mcp")}, {}, None, tmp_path, "docs"
        )
        try:
            await connection.start()
            await connection.request("tools/list", {})
        finally:
            await connection.close()
        asked = [(h, b) for _, _, h, b in srv.requests("POST") if b["method"] == "initialize"]
        later = [h for _, _, h, b in srv.requests("POST") if b["method"] != "initialize"]
        assert all(b["params"]["protocolVersion"] == "2025-11-25" for _, b in asked)
        assert all(h["mcp-protocol-version"] == "2025-11-25" for h, _ in asked)
        assert [h["mcp-protocol-version"] for h in later] == [srv.version] * 2


@pytest.mark.parametrize("version", ["2026-07-28", "2024-10-07"])
async def test_a_version_gear_fifth_does_not_speak_ends_the_connection_clearly(tmp_path, version):
    with imitation() as srv:
        srv.version = version
        tool = tool_for(srv.url + "/mcp")
        result = await use(tool, tmp_path, "list")
    assert result["error"]["message"] == (
        f"MCP server docs uses MCP protocol version {version}, and Gear Fifth speaks "
        "2024-11-05, 2025-03-26, 2025-06-18 and 2025-11-25; use a version of the server that "
        "supports one of these"
    )
    assert result["error"]["side_effect"] == "none" and not tool.connections
    assert "tools/list" not in srv.methods()
