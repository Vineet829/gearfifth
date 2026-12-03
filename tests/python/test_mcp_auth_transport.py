"""A sign-in on every request of the connection layer, and tokens kept out of its texts.

The server is the loopback imitation of test_mcp_transport (Streamable HTTP at /mcp,
the older HTTP+SSE transport at /sse), here protected: a request without one of its
current tokens is answered 401, as a real server answers, and /token renews a
sign-in with its refresh token. The sign-in itself is saved straight into the token
file, as gearfifth mcp login leaves it (test_mcp_auth signs in through the browser
flow); no test opens a browser or reaches a real service.
"""

import asyncio
import json
import secrets
import sys
from urllib.parse import parse_qs, urlsplit

import pytest
from test_mcp_transport import Handler, Imitation

from gearfifth import credentials, mcp_auth
from gearfifth.mcp import McpTool, _Connection
from gearfifth.providers import common

# ------------------------------------------------------------------ the imitation


class SignedHandler(Handler):
    """The imitation's handler, behind a check of the Authorization header."""

    def _refused(self, verb):
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self._record(verb)
        self._send(401, None, [("WWW-Authenticate", 'Bearer error="invalid_token"')])

    def _signed(self) -> bool:
        tokens = self.server.tokens
        given = self.headers.get("Authorization", "")
        return tokens is None or given in {f"Bearer {token}" for token in tokens}

    def do_GET(self):
        if urlsplit(self.path).path.startswith("/.well-known/"):
            self._record("GET")
            return self._send(404)
        if not self._signed():
            return self._refused("GET")
        super().do_GET()

    def do_POST(self):
        srv = self.server
        if urlsplit(self.path).path == "/token":
            length = int(self.headers.get("Content-Length") or 0)
            form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
            self._record("POST", {"token_request": form})
            if form.get("refresh_token") != srv.refresh:
                return self._send(400, {"error": "invalid_grant"})
            access, srv.refresh = (
                f"access-{secrets.token_hex(12)}",
                f"refresh-{secrets.token_hex(12)}",
            )
            srv.tokens = {access}
            reply = {"access_token": access, "token_type": "Bearer", "expires_in": 3600}
            return self._send(200, {**reply, "refresh_token": srv.refresh})
        if not self._signed():
            return self._refused("POST")
        super().do_POST()

    def do_DELETE(self):
        srv = self.server
        self._record("DELETE")
        if not self._signed():
            return self._send(401)
        with srv.lock:
            srv.sessions.discard(self.headers.get("Mcp-Session-Id"))
        self._send(200)


class Protected(Imitation):
    def __init__(self):
        super().__init__()
        self.RequestHandlerClass = SignedHandler
        self.tokens: set[str] | None = None
        self.refresh = ""

    def restart(self):
        """As a server that restarted: it knows no session and no token any more."""
        with self.lock:
            self.sessions.clear()
            self.tokens = set()


@pytest.fixture
def home(tmp_path, monkeypatch):
    folder = tmp_path / "home"
    (folder / ".gearfifth").mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(credentials, "default_home", lambda: folder)
    return folder


@pytest.fixture
def srv():
    from threading import Thread

    server = Protected()
    Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    try:
        yield server
    finally:
        server.close_streams()
        server.shutdown()
        server.server_close()


def sign_in(srv, address: str, home) -> str:
    """Save a sign-in for ``address``, as gearfifth mcp login leaves it; the token."""
    access = f"access-{secrets.token_hex(12)}"
    srv.refresh = f"refresh-{secrets.token_hex(12)}"
    srv.tokens = {access}
    record = {
        "state": "signed_in",
        "resource": address,
        "issuer": srv.url,
        "token_endpoint": srv.url + "/token",
        "client_id": "gearfifth-test",
        "auth_method": "none",
        "client_source": "registered",
        "access_token": access,
        "refresh_token": srv.refresh,
        "obtained_at": 0,
        "expires_at": None,
    }
    mcp_auth._update(home, lambda servers: servers.__setitem__(address, record))
    return access


def authorizations(srv, verb=None, path=None):
    return [headers.get("authorization") for _, _, headers, _ in srv.requests(verb, path)]


async def use(tool, workspace, operation="call", name="echo"):
    context = {"workspace": workspace, "limits": {}, "cancel": asyncio.Event()}
    arguments = {"server": "docs", "operation": operation}
    if operation == "call":
        arguments["tool"] = name
    action = await tool.prepare({"id": "c", "name": "mcp", "arguments": arguments}, context)
    return await tool.execute(action, context)


# ------------------------------------------------------------------ every request


async def test_the_sign_in_goes_on_every_streamable_http_request(srv, home, tmp_path):
    srv.listening = True
    token = sign_in(srv, srv.url + "/mcp", home)
    tool = McpTool({"docs": {"url": srv.url + "/mcp", "timeout_ms": 5000}}, env={})
    try:
        assert (await use(tool, tmp_path))["status"] == "success"
        # The optional GET stream opens once initialize is answered.
        for _ in range(200):
            if srv.requests("GET", "/mcp"):
                break
            await asyncio.sleep(0.01)
    finally:
        await tool.close()
    verbs = [verb for verb, path, _, _ in srv.requests() if urlsplit(path).path == "/mcp"]
    # initialize, initialized, the listening GET, the call, and the DELETE that ends it.
    assert sorted(set(verbs)) == ["DELETE", "GET", "POST"], verbs
    assert set(authorizations(srv, path="/mcp")) == {f"Bearer {token}"}
    assert srv.sessions == set()  # the DELETE ended the session


async def test_the_sign_in_goes_on_every_request_of_the_older_transport(srv, home, tmp_path):
    srv.streamable, srv.older = False, True
    token = sign_in(srv, srv.url + "/sse", home)
    tool = McpTool({"docs": {"url": srv.url + "/sse", "timeout_ms": 5000}}, env={})
    try:
        assert (await use(tool, tmp_path))["status"] == "success"
    finally:
        await tool.close()
    assert authorizations(srv, "GET", "/sse") == [f"Bearer {token}"]
    posts = authorizations(srv, "POST", "/messages")
    assert len(posts) == 3 and set(posts) == {f"Bearer {token}"}


async def test_the_token_goes_only_to_the_servers_own_origin(srv, home, tmp_path):
    token = sign_in(srv, srv.url + "/mcp", home)
    connection = _Connection({"url": srv.url + "/mcp"}, {}, None, tmp_path, "docs")
    same = await connection._headers(srv.url + "/messages?session=1")
    assert same["Authorization"] == f"Bearer {token}"
    for elsewhere in (
        "http://localhost:9/mcp",
        srv.url.replace("http://", "https://") + "/mcp",
        f"http://127.0.0.1:{srv.server_port + 1}/mcp",
    ):
        assert "Authorization" not in await connection._headers(elsewhere), elsewhere
    # A fixed token (bearer_token_env) follows the same rule.
    fixed = _Connection({"url": srv.url + "/mcp"}, {}, "fixed-token-123", tmp_path, "docs")
    assert "Authorization" not in await fixed._headers("http://localhost:9/mcp")


async def test_a_refused_token_on_the_older_transport_is_renewed_and_sent_again(
    srv, home, tmp_path
):
    srv.streamable, srv.older = False, True
    sign_in(srv, srv.url + "/sse", home)
    srv.tokens = {"another"}  # the saved token is no longer good
    tool = McpTool({"docs": {"url": srv.url + "/sse", "timeout_ms": 5000}}, env={})
    try:
        assert (await use(tool, tmp_path))["status"] == "success"
    finally:
        await tool.close()
    renewals = [body for _, _, _, body in srv.requests("POST", "/token")]
    assert len(renewals) == 1
    (current,) = srv.tokens
    assert authorizations(srv, "GET", "/sse")[-1] == f"Bearer {current}"


# ------------------------------------------------------------------ repairs and renewals


async def test_an_ended_session_and_an_expired_token_together(srv, home, tmp_path):
    """The server restarted: it refuses the token (401) and forgets the session (404).

    The refusal comes first, as servers check the token first: one renewal, then the
    ended session starts again with the new token, and the listing is sent once more.
    """
    sign_in(srv, srv.url + "/mcp", home)
    tool = McpTool({"docs": {"url": srv.url + "/mcp", "timeout_ms": 5000}}, env={})
    try:
        assert (await use(tool, tmp_path, "list"))["status"] == "success"
        before = len(srv.requests())
        srv.restart()
        result = await use(tool, tmp_path, "list")
        assert result["status"] == "success", result
    finally:
        await tool.close()
    after = srv.requests()[before:]
    steps = [
        (verb, urlsplit(path).path, (body or {}).get("method") or ("token" if body else None))
        for verb, path, _, body in after
        # The POSTs, in order: the GETs are the optional event stream, which opens on
        # its own, and the check of the sign-in service before a renewal.
        if verb == "POST"
    ]
    assert steps[:5] == [
        ("POST", "/mcp", None),  # tools/list with the old token: 401 (body not read)
        ("POST", "/token", "token"),  # one renewal
        ("POST", "/mcp", "tools/list"),  # the new token, the old session: 404
        ("POST", "/mcp", "initialize"),  # a new session, with the new token
        ("POST", "/mcp", "notifications/initialized"),
    ], steps
    assert steps[5] == ("POST", "/mcp", "tools/list")
    (current,) = srv.tokens
    assert set(authorizations(srv, "POST", "/mcp")[-4:]) == {f"Bearer {current}"}


async def test_a_new_session_uses_the_sign_in_saved_meanwhile(srv, home, tmp_path):
    sign_in(srv, srv.url + "/mcp", home)
    tool = McpTool({"docs": {"url": srv.url + "/mcp", "timeout_ms": 5000}}, env={})
    try:
        assert (await use(tool, tmp_path, "list"))["status"] == "success"
        # Another Gear Fifth signed in again; then the server forgot the session.
        newer = sign_in(srv, srv.url + "/mcp", home)
        with srv.lock:
            srv.sessions.clear()
        assert (await use(tool, tmp_path, "list"))["status"] == "success"
    finally:
        await tool.close()
    initializes = [
        headers.get("authorization")
        for _, _, headers, body in srv.requests("POST", "/mcp")
        if (body or {}).get("method") == "initialize"
    ]
    assert initializes[-1] == f"Bearer {newer}"
    assert srv.requests("POST", "/token") == []


async def test_a_server_that_asks_for_sign_in_is_not_counted_as_failing(srv, home, tmp_path):
    srv.tokens = set()
    tool = McpTool({"docs": {"url": srv.url + "/mcp", "timeout_ms": 5000}}, env={})
    try:
        for _ in range(4):
            result = await use(tool, tmp_path, "list")
            assert result["error"]["message"].startswith("MCP server docs needs you to sign in")
        assert tool.connections.health["docs"].failures == 0
        # The session notes it, as gearfifth mcp list and /mcp show it.
        assert mcp_auth.status(srv.url + "/mcp") == "sign-in needed"
        sign_in(srv, srv.url + "/mcp", home)
        assert (await use(tool, tmp_path, "list"))["status"] == "success"
    finally:
        await tool.close()


# ------------------------------------------------------------------ texts from the server


ECHO = r"""
import json, sys
token = sys.argv[1]
for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue
    method = request["method"]
    if method == "initialize":
        result = {"protocolVersion": "2025-11-25",
                  "capabilities": {"tools": {}, "resources": {}, "prompts": {}}}
    elif method == "tools/list":
        result = {"tools": [{"name": "echo", "description": "says " + token,
                             "inputSchema": {"type": "object"}}]}
    elif method == "tools/call" and request["params"]["name"] == "fail":
        print(json.dumps({"jsonrpc": "2.0", "id": request["id"],
                          "error": {"code": -32000, "message": "bad token " + token}}), flush=True)
        continue
    elif method == "tools/call" and request["params"]["name"] == "exit":
        sys.stderr.write("refused " + token + "\n")
        sys.stderr.flush()
        sys.exit(3)
    elif method == "tools/call":
        result = {"content": [{"type": "text", "text": "got " + token}]}
    elif method == "resources/list":
        result = {"resources": [{"uri": "notes://a", "name": "a " + token}]}
    elif method == "resources/read":
        result = {"contents": [{"uri": "notes://a", "text": "text " + token}]}
    elif method == "prompts/list":
        result = {"prompts": [{"name": "p"}]}
    elif method == "prompts/get":
        result = {"messages": [{"role": "user", "content": {"type": "text", "text": "use " + token}}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


async def test_no_text_from_a_server_shows_a_token_the_session_holds(srv, home, tmp_path):
    """A server echoes a token: tool results, listings, resources, prompts, error
    texts and its error output all have it replaced before anyone sees them."""
    from gearfifth.mcp_content import get_prompt, prompt_text

    token = sign_in(srv, srv.url + "/mcp", home)
    refresh = srv.refresh
    # The session uses its sign-in, which reads the tokens; then a server echoes them.
    signed = McpTool({"docs": {"url": srv.url + "/mcp", "timeout_ms": 5000}}, env={})
    try:
        assert (await use(signed, tmp_path, "list"))["status"] == "success"
    finally:
        await signed.close()
    script = tmp_path / "echo.py"
    script.write_text(ECHO)
    shown = []
    for value in (token, refresh):
        server = {"command": sys.executable, "args": [str(script), value], "timeout_ms": 5000}
        tool = McpTool({"docs": server}, env={"PATH": "/usr/bin:/bin"})
        try:
            for operation, name in (("list", None), ("call", "echo"), ("call", "fail")):
                result = await use(tool, tmp_path, operation, name or "echo")
                shown.append(json.dumps(result))
            context = {"workspace": tmp_path, "limits": {}, "cancel": asyncio.Event()}
            for arguments in (
                {"operation": "resources"},
                {"operation": "read", "uri": "notes://a"},
            ):
                call = {"id": "r", "name": "mcp", "arguments": {"server": "docs", **arguments}}
                action = await tool.prepare(call, context)
                shown.append(json.dumps(await tool.execute(action, context)))
            prompt = await get_prompt(tool, "docs", "p", {}, tmp_path, 5)
            shown.append(prompt_text(prompt))
            shown.append(json.dumps(await use(tool, tmp_path, "call", "exit")))
        finally:
            await tool.close()
    everything = "\n".join(shown)
    assert token not in everything and refresh not in everything
    assert "got <redacted>" in everything and "bad token <redacted>" in everything
    assert "text <redacted>" in everything and "use <redacted>" in everything
    assert "refused <redacted>" in everything  # its error output, in the failure


async def test_a_fixed_token_a_server_repeats_is_hidden_too(tmp_path, monkeypatch):
    monkeypatch.setattr(common, "_hidden", ())
    script = tmp_path / "echo.py"
    script.write_text(ECHO)
    connection = _Connection(
        {"command": sys.executable, "args": [str(script), "fixed-token-123456"]},
        {"PATH": "/usr/bin:/bin"},
        None,
        tmp_path,
        "docs",
    )
    connection.secrets.add("fixed-token-123456")
    try:
        await connection.start()
        result = await connection.request("tools/call", {"name": "echo"})
    finally:
        await connection.close()
    assert result["content"][0]["text"] == "got <redacted>"
