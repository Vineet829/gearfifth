"""Signing in to MCP servers: discovery, registration, PKCE, tokens and refusals.

Every server here is an offline imitation. ``Imitation`` is an authorization
server and a protected MCP server in one, as strict as real ones: it checks the
PKCE verifier, the redirect address, the resource, the state's round trip, code
reuse, token expiry and refresh-token rotation, and records each request. It
listens on 127.0.0.1, or answers through httpx's MockTransport for addresses
that must look like HTTPS servers elsewhere. ``Browser`` stands in for the
user's browser: it follows the sign-in address to its redirect and opens that.
No test opens a real browser: ``webbrowser`` is replaced by a failure.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import secrets
import socket
import stat
import sys
import threading
import time
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

import httpx
import pytest

from gearfifth import credentials, mcp_auth
from gearfifth.mcp import McpTool, _Connection
from gearfifth.mcp_commands import main, offer_sign_in
from gearfifth.protocol import GearFifthError

# ------------------------------------------------------------------ the imitation


def s256(verifier: str) -> str:
    return (
        base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    )


class Service:
    """One authorization server: its issuer, its rules and what it issued."""

    RULES = {
        "metadata_at": "oauth",  # oauth, oidc (path inserted) or oidc_append
        "pkce": ["S256"],
        "registration": True,
        "auth_methods": None,
        "iss": "send",  # send, unadvertised, missing, wrong, none
        "lifetime": 3600,
        "refresh": True,
        "rotate": True,
        "reply_resource": None,
        "revocation": True,
        "metadata_issuer": None,
        "endpoints": {},
        "deny": False,
        "scopes_supported": None,
        "secret": False,
    }

    def __init__(self, issuer: str, **rules):
        self.issuer = issuer
        self.rules = {**self.RULES, **rules}
        self.clients: dict[str, dict] = {}
        self.codes: dict[str, dict] = {}
        self.access: dict[str, dict] = {}
        self.refresh: dict[str, dict] = {}
        self.issued: list[str] = []

    def endpoint(self, name: str) -> str:
        return self.rules["endpoints"].get(name, f"{self.issuer}/{name}")

    def metadata_address(self) -> str:
        parts = urlsplit(self.issuer)
        origin, path = f"{parts.scheme}://{parts.netloc}", parts.path.rstrip("/")
        return {
            "oauth": f"{origin}/.well-known/oauth-authorization-server{path}",
            "oidc": f"{origin}/.well-known/openid-configuration{path}",
            "oidc_append": f"{origin}{path}/.well-known/openid-configuration",
        }[self.rules["metadata_at"]]

    def metadata(self) -> dict:
        rules = self.rules
        value = {
            "issuer": rules["metadata_issuer"] or self.issuer,
            "authorization_endpoint": self.endpoint("authorize"),
            "token_endpoint": self.endpoint("token"),
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
        }
        if rules["pkce"] is not None:
            value["code_challenge_methods_supported"] = rules["pkce"]
        if rules["registration"]:
            value["registration_endpoint"] = self.endpoint("register")
        if rules["revocation"]:
            value["revocation_endpoint"] = self.endpoint("revoke")
        if rules["iss"] in ("send", "missing", "wrong"):
            value["authorization_response_iss_parameter_supported"] = True
        if rules["auth_methods"] is not None:
            value["token_endpoint_auth_methods_supported"] = rules["auth_methods"]
        if rules["scopes_supported"] is not None:
            value["scopes_supported"] = rules["scopes_supported"]
        return value

    def token(self, prefix: str) -> str:
        value = f"{prefix}-{secrets.token_hex(20)}"
        self.issued.append(value)
        return value


class Imitation:
    """A protected MCP server and its authorization servers, offline and strict."""

    def __init__(self, base: str, auth_base: str | None = None, **resource_rules):
        self.base = base
        self.mcp_url = f"{base}/mcp"
        self.resource = resource_rules.pop("resource", None) or self.mcp_url
        auth_base = auth_base or base
        issuer_path = resource_rules.pop("issuer_path", "")
        service_rules = resource_rules.pop("service", {})
        self.services = {"main": Service(auth_base + issuer_path, **service_rules)}
        self.rules = {
            # How the service takes the resource parameter (RFC 8707 2): "under" issues
            # tokens for its resource and any address under it, "exact" only for the
            # address its metadata names (anything else is invalid_target).
            "resource_match": resource_rules.pop("resource_match", "under"),
            "prm_at": "header",  # header, path, root or none
            "challenge_scope": "files:read",
            "scopes_supported": ["files:read"],
            "authorization_servers": None,
            "redirect": None,
            "insufficient_for": None,
            **resource_rules,
        }
        self.requests: list[dict] = []
        self.violations: list[str] = []
        self.lock = threading.Lock()

    @property
    def service(self) -> Service:
        return self.services["main"]

    def accepts(self, resource: str | None) -> bool:
        """Whether a token may be issued for ``resource`` (see the rule resource_match)."""
        if resource == self.resource:
            return True
        base = self.resource.rstrip("/")
        return (
            self.rules["resource_match"] == "under"
            and isinstance(resource, str)
            and resource.startswith(base + "/")
        )

    def add_service(self, name: str, issuer: str, **rules) -> Service:
        self.services[name] = Service(issuer, **rules)
        return self.services[name]

    # Every token any service issued, for the search of what a run produced.
    def secrets(self) -> list[str]:
        found = []
        for service in self.services.values():
            found += service.issued
            found += [c["secret"] for c in service.clients.values() if c.get("secret")]
        return found

    def seen(self, method: str | None = None, path: str | None = None) -> list[dict]:
        return [
            r
            for r in self.requests
            if (method is None or r["method"] == method)
            and (path is None or urlsplit(r["url"]).path == path)
        ]

    def resource_address(self) -> str | None:
        parts = urlsplit(self.mcp_url)
        origin = f"{parts.scheme}://{parts.netloc}"
        return {
            "header": f"{origin}/.well-known/oauth-protected-resource{parts.path}",
            "path": f"{origin}/.well-known/oauth-protected-resource{parts.path}",
            "root": f"{origin}/.well-known/oauth-protected-resource",
            "none": None,
        }[self.rules["prm_at"]]

    def violation(self, text: str, status: int = 400, error: str = "invalid_request"):
        self.violations.append(text)
        return status, {"Content-Type": "application/json"}, json.dumps({"error": error}).encode()

    # -- one request: (method, full URL, headers, body) -> (status, headers, body)

    def handle(self, method: str, url: str, headers: dict, body: bytes):
        headers = {k.lower(): v for k, v in headers.items()}
        with self.lock:
            self.requests.append({"method": method, "url": url, "headers": headers, "body": body})
            parts = urlsplit(url)
            address = f"{parts.scheme}://{parts.netloc}{parts.path}"
            query = {k: v for k, v in parse_qs(parts.query, keep_blank_values=True).items()}
            if address == self.mcp_url:
                return self.mcp(method, headers, body)
            if method == "GET" and address == self.resource_address():
                return self.json(200, self.resource_metadata())
            for service in self.services.values():
                if method == "GET" and address == service.metadata_address():
                    return self.json(200, service.metadata())
                if address == service.endpoint("register") and method == "POST":
                    return self.register(service, headers, body)
                if address == service.endpoint("authorize") and method == "GET":
                    return self.authorize(service, query)
                if address == service.endpoint("token") and method == "POST":
                    return self.token(service, headers, body)
                if address == service.endpoint("revoke") and method == "POST":
                    return self.revoke(service, headers, body)
            return 404, {"Content-Type": "text/plain"}, b"not found"

    def json(self, status: int, value, headers=None):
        return (
            status,
            {"Content-Type": "application/json", "Cache-Control": "no-store", **(headers or {})},
            json.dumps(value).encode(),
        )

    def resource_metadata(self) -> dict:
        servers = self.rules["authorization_servers"] or [self.service.issuer]
        value = {"resource": self.resource, "authorization_servers": servers}
        if self.rules["scopes_supported"] is not None:
            value["scopes_supported"] = self.rules["scopes_supported"]
        return value

    def challenge(self, error: str | None = None) -> str:
        parts = []
        if self.rules["prm_at"] == "header":
            parts.append(f'resource_metadata="{self.resource_address()}"')
        if self.rules["challenge_scope"]:
            parts.append(f'scope="{self.rules["challenge_scope"]}"')
        if error:
            parts.append(f'error="{error}"')
        return "Bearer " + (", ".join(parts) if parts else 'realm="mcp"')

    def valid_access(self, header: str | None) -> dict | None:
        if not header or not header.startswith("Bearer "):
            return None
        token = header[7:]
        for service in self.services.values():
            grant = service.access.get(token)
            if grant and not grant["revoked"] and grant["expires"] > time.time():
                if grant["resource"] != self.mcp_url and not (
                    grant["resource"] == self.resource and self.rules["resource_match"] == "exact"
                ):
                    self.violations.append("token for another resource sent")
                    return None
                return grant
        return None

    def mcp(self, method: str, headers: dict, body: bytes):
        if self.rules["redirect"]:
            return 307, {"Location": self.rules["redirect"]}, b""
        grant = self.valid_access(headers.get("authorization"))
        if grant is None:
            error = "invalid_token" if headers.get("authorization") else None
            return 401, {"WWW-Authenticate": self.challenge(error)}, b""
        if method != "POST":
            return 405, {}, b""
        message = json.loads(body)
        if "id" not in message:
            return 202, {}, b""
        name = message["method"]
        if name == "initialize":
            result = {
                "protocolVersion": "2025-11-25",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "imitation", "version": "1"},
            }
        elif name == "tools/list":
            result = {"tools": [{"name": "echo", "inputSchema": {"type": "object"}}]}
        elif name == "tools/call":
            if message["params"]["name"] == self.rules["insufficient_for"]:
                header = (
                    'Bearer error="insufficient_scope", scope="files:write", '
                    f'resource_metadata="{self.resource_address()}"'
                )
                return 403, {"WWW-Authenticate": header}, b""
            text = json.dumps(message["params"].get("arguments", {}))
            result = {"content": [{"type": "text", "text": text}], "isError": False}
        else:
            result = {}
        return self.json(200, {"jsonrpc": "2.0", "id": message["id"], "result": result})

    def register(self, service: Service, headers: dict, body: bytes):
        if not service.rules["registration"]:
            return self.violation("registration used where none is offered", 404)
        value = json.loads(body)
        uris = value.get("redirect_uris")
        if (
            headers.get("content-type") != "application/json"
            or not isinstance(uris, list)
            or len(uris) != 1
            or not uris[0].startswith(("http://127.0.0.1:", "http://[::1]:"))
            or not uris[0].endswith("/callback")
            or value.get("application_type") != "native"
            or "authorization_code" not in value.get("grant_types", [])
            or value.get("response_types") != ["code"]
        ):
            return self.violation(f"registration not as a native app: {value}")
        method = value.get("token_endpoint_auth_method")
        client_id = f"client-{secrets.token_hex(6)}"
        client = {
            "redirect_uris": uris,
            "method": method,
            "secret": None,
            "scope": value.get("scope"),
        }
        if method != "none" or service.rules["secret"]:
            client["secret"] = service.token("secret")
            client["method"] = method if method != "none" else "client_secret_post"
        service.clients[client_id] = client
        answer = {
            "client_id": client_id,
            "redirect_uris": uris,
            "token_endpoint_auth_method": client["method"],
        }
        if client["secret"]:
            answer["client_secret"] = client["secret"]
            answer["client_secret_expires_at"] = 0
        return self.json(201, answer)

    def known_client(self, service: Service, client_id: str) -> dict | None:
        client = service.clients.get(client_id)
        if client is None and client_id.startswith("preregistered-"):
            # A client the user registered by hand: any loopback port is allowed
            # for its redirect address (RFC 8252 7.3).
            client = service.clients[client_id] = {
                "redirect_uris": None,
                "method": "none",
                "secret": None,
            }
        return client

    def authorize(self, service: Service, query: dict):
        single = {k: v[0] for k, v in query.items()}
        if any(len(v) != 1 for v in query.values()):
            return self.violation("a parameter given twice")
        client = self.known_client(service, single.get("client_id", ""))
        redirect = single.get("redirect_uri", "")
        if client is None:
            return self.violation("unknown client")
        allowed = client["redirect_uris"]
        if allowed is not None and redirect not in allowed:
            return self.violation("redirect address not registered")
        if allowed is None and not (
            redirect.startswith("http://127.0.0.1:") and redirect.endswith("/callback")
        ):
            return self.violation("redirect address not a loopback one")
        if (
            single.get("response_type") != "code"
            or single.get("code_challenge_method") != "S256"
            or len(single.get("code_challenge", "")) != 43
            or len(single.get("state", "")) < 32
            or not isinstance(single.get("resource"), str)
        ):
            return self.violation(f"authorization request not as required: {single}")
        answer = {"state": single["state"]}
        rules = service.rules
        if rules["iss"] in ("send", "unadvertised"):
            answer["iss"] = service.issuer
        elif rules["iss"] == "wrong":
            answer["iss"] = "https://other.example.test"
        if not self.accepts(single["resource"]):
            # RFC 8707 2: an unacceptable resource is answered with invalid_target.
            answer["error"] = "invalid_target"
            return 302, {"Location": f"{redirect}?{urlencode(answer)}"}, b""
        if rules["deny"]:
            answer["error"] = "access_denied"
        else:
            code = service.token("code")
            service.codes[code] = {
                "client": single["client_id"],
                "challenge": single["code_challenge"],
                "redirect": redirect,
                "resource": single["resource"],
                "scope": single.get("scope"),
                "expires": time.time() + 60,
                "used": False,
            }
            answer["code"] = code
        return 302, {"Location": f"{redirect}?{urlencode(answer)}"}, b""

    def authenticate(self, service: Service, headers: dict, form: dict) -> str | None:
        """The client a token request authenticates as, or None."""
        header = headers.get("authorization", "")
        if header.startswith("Basic "):
            from urllib.parse import unquote_plus

            pair = base64.b64decode(header[6:]).decode()
            client_id, _, secret = pair.partition(":")
            client_id, secret = unquote_plus(client_id), unquote_plus(secret)
            client = service.clients.get(client_id)
            ok = client and client["method"] == "client_secret_basic" and client["secret"] == secret
            return client_id if ok else None
        client_id = form.get("client_id", "")
        client = self.known_client(service, client_id)
        if client is None:
            return None
        if client["method"] == "client_secret_post":
            return client_id if form.get("client_secret") == client["secret"] else None
        return client_id if client["method"] == "none" else None

    def token(self, service: Service, headers: dict, body: bytes):
        if headers.get("content-type") != "application/x-www-form-urlencoded":
            return self.violation("token request not form-encoded")
        query = parse_qs(body.decode(), keep_blank_values=True)
        if any(len(v) != 1 for v in query.values()):
            return self.violation("a token parameter given twice")
        form = {k: v[0] for k, v in query.items()}
        client_id = self.authenticate(service, headers, form)
        if client_id is None:
            return self.violation("client authentication failed", 401, "invalid_client")
        if not self.accepts(form.get("resource")):
            return self.violation("token request without this resource", 400, "invalid_target")
        if form.get("grant_type") == "authorization_code":
            grant = service.codes.get(form.get("code", ""))
            if grant is None or grant["client"] != client_id:
                return self.violation("unknown code", 400, "invalid_grant")
            if grant["used"]:
                return self.violation("a code used twice", 400, "invalid_grant")
            grant["used"] = True
            if grant["expires"] < time.time():
                return self.violation("an expired code", 400, "invalid_grant")
            if s256(form.get("code_verifier", "")) != grant["challenge"]:
                return self.violation("PKCE verifier does not match", 400, "invalid_grant")
            if "redirect_uri" in form and form["redirect_uri"] != grant["redirect"]:
                return self.violation("redirect address differs", 400, "invalid_grant")
            scope = grant["scope"]
        elif form.get("grant_type") == "refresh_token":
            grant = service.refresh.get(form.get("refresh_token", ""))
            if grant is None or grant["client"] != client_id or grant["revoked"]:
                return 400, {"Content-Type": "application/json"}, b'{"error": "invalid_grant"}'
            if grant["used"]:
                self.violations.append("a rotated refresh token used again")
                return 400, {"Content-Type": "application/json"}, b'{"error": "invalid_grant"}'
            if service.rules["rotate"]:
                grant["used"] = True
            scope = grant["scope"]
        else:
            return self.violation("unknown grant type", 400, "unsupported_grant_type")
        access = service.token("access")
        lifetime = service.rules["lifetime"]
        service.access[access] = {
            "resource": form["resource"],
            "expires": time.time() + lifetime,
            "client": client_id,
            "revoked": False,
            "scope": scope,
        }
        reply = {"access_token": access, "token_type": "Bearer", "expires_in": lifetime}
        if scope:
            reply["scope"] = scope
        if service.rules["refresh"] and (
            form["grant_type"] == "authorization_code" or service.rules["rotate"]
        ):
            refresh = service.token("refresh")
            service.refresh[refresh] = {
                "client": client_id,
                "scope": scope,
                "used": False,
                "revoked": False,
            }
            reply["refresh_token"] = refresh
        if service.rules["reply_resource"]:
            reply["resource"] = service.rules["reply_resource"]
        return self.json(200, reply)

    def revoke(self, service: Service, headers: dict, body: bytes):
        form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
        if self.authenticate(service, headers, form) is None:
            return self.violation("revocation without the client", 401, "invalid_client")
        token = form.get("token", "")
        for table in (service.access, service.refresh):
            if token in table:
                table[token]["revoked"] = True
        return 200, {}, b""

    # -- what the server does on its side

    def expire_access(self) -> None:
        for service in self.services.values():
            for grant in service.access.values():
                grant["revoked"] = True

    def expire_refresh(self) -> None:
        for service in self.services.values():
            for grant in service.refresh.values():
                grant["revoked"] = True


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def _answer(self):
        imitation = self.server.imitation
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        url = f"{imitation.base}{self.path}"
        status, headers, content = imitation.handle(self.command, url, dict(self.headers), body)
        self.send_response(status)
        for key, value in headers.items():
            self.send_header(key, value)
        self.send_header("Content-Length", str(len(content)))
        self.end_headers()
        self.wfile.write(content)

    do_GET = do_POST = do_DELETE = _answer


@contextmanager
def loopback(**rules):
    """An imitation on 127.0.0.1, its MCP server at /mcp and its authorization server at the root."""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    base = f"http://127.0.0.1:{server.server_port}"
    server.imitation = Imitation(base, **rules)
    thread = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
    thread.start()
    try:
        yield server.imitation
    finally:
        server.shutdown()
        server.server_close()


@contextmanager
def remote(monkeypatch, base="https://mcp.example.test", auth="https://auth.example.test", **rules):
    """An imitation at HTTPS addresses, answered through MockTransport; nothing leaves the process."""
    imitation = Imitation(base, auth, **rules)

    def respond(request: httpx.Request) -> httpx.Response:
        status, headers, body = imitation.handle(
            request.method, str(request.url), dict(request.headers), request.read()
        )
        return httpx.Response(status, headers=headers, content=body)

    original = httpx.AsyncClient.__init__

    def routed(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(respond)
        kwargs.pop("proxy", None)
        kwargs.pop("verify", None)
        original(self, *args, **kwargs)

    monkeypatch.setattr(httpx.AsyncClient, "__init__", routed)
    # The imitated names stand for public servers on the internet (mcp_auth._allowed).
    monkeypatch.setattr(mcp_auth, "_lookup", public_lookup)
    imitation.respond = respond
    yield imitation


async def public_lookup(host: str, port: int) -> list[str]:
    """What a name resolves to, for an imitation at addresses elsewhere: a literal
    address is itself, and any name a documentation address that counts as public."""
    import ipaddress

    try:
        return [str(ipaddress.ip_address(host))]
    except ValueError:
        return ["93.184.215.14"]


class Browser:
    """Stands in for the user's browser: opens the sign-in address, follows it to the
    redirect, and opens that address on the loopback listener, as a browser does.

    ``answer`` changes the address the browser is sent back to before it is opened.
    """

    def __init__(self, imitation: Imitation | None = None, answer=None, opens=True):
        self.imitation, self.answer, self.opens = imitation, answer, opens
        self.opened: list[str] = []
        self.pages: list[tuple[int, str]] = []
        self.locations: list[str] = []
        self.done = threading.Event()

    def __call__(self, url: str) -> bool:
        self.opened.append(url)
        if self.opens:
            threading.Thread(target=self.visit, args=(url,), daemon=True).start()
        return self.opens

    def sent_back(self, url: str) -> str:
        """Where the sign-in page sends the browser, as the authorization server answers."""
        if self.imitation is not None and hasattr(self.imitation, "respond"):
            response = self.imitation.respond(httpx.Request("GET", url))
        else:
            response = httpx.get(url, follow_redirects=False, trust_env=False)
        location = response.headers.get("location", "")
        self.locations.append(location)
        return location

    def visit(self, url: str) -> None:
        try:
            location = self.sent_back(url)
            for target in self.answer(location) if self.answer else [location]:
                page = httpx.get(target, follow_redirects=False, timeout=10, trust_env=False)
                self.pages.append((page.status_code, page.text))
        except httpx.HTTPError as error:
            self.pages.append((0, str(error)))
        finally:
            self.done.set()


# ------------------------------------------------------------------ fixtures


@pytest.fixture(autouse=True)
def no_real_browser(monkeypatch):
    import webbrowser

    def refuse(*_args, **_kwargs):
        raise AssertionError("a test tried to open the real browser")

    for name in ("open", "open_new", "open_new_tab"):
        monkeypatch.setattr(webbrowser, name, refuse)
    monkeypatch.setattr(mcp_auth, "open_browser", refuse)


@pytest.fixture
def home(tmp_path, monkeypatch):
    folder = tmp_path / "home"
    (folder / ".gearfifth").mkdir(parents=True, mode=0o700)
    monkeypatch.setattr(credentials, "default_home", lambda: folder)
    return folder


def configure(home: Path, imitation_or_url, **settings) -> dict:
    url = imitation_or_url if isinstance(imitation_or_url, str) else imitation_or_url.mcp_url
    lines = ["[mcp_servers.docs]", f'url = "{url}"']
    lines += [f"{key} = {json.dumps(value)}" for key, value in settings.items()]
    (home / ".gearfifth/config.toml").write_text("\n".join(lines) + "\n")
    return {"url": url, **settings}


def saved(home: Path) -> dict:
    path = home / ".gearfifth" / mcp_auth.FILE_NAME
    return json.loads(path.read_text())["servers"] if path.exists() else {}


def produced(root: Path, *texts: str) -> str:
    """Everything a run left: the texts and every file under ``root`` but the token file."""
    found = list(texts)
    for path in sorted(root.rglob("*")):
        if path.is_file() and path.name != mcp_auth.FILE_NAME:
            found.append(path.read_bytes().decode("utf-8", "replace"))
    return "\n".join(found)


def assert_kept_only_in_the_token_file(imitation: Imitation, root: Path, *texts: str) -> None:
    issued = imitation.secrets()
    assert issued, "the run issued no token"
    everything = produced(root, *texts)
    for value in issued:
        assert value not in everything, f"{value[:12]}... left the token file"


async def sign_in(home, server, browser, **options):
    lines: list[str] = []
    options.setdefault("seconds", 20)
    result = await mcp_auth.sign_in(
        "docs", server, say=lines.append, opener=browser, home=home, **options
    )
    return result, lines


async def call(server: dict, operation="list", tool=None, workspace=None):
    """One use of the server through the mcp tool, as a session makes it."""
    tool_object = McpTool({"docs": server}, env={})
    arguments = {"server": "docs", "operation": operation}
    if tool:
        arguments.update(tool=tool, arguments={"text": "hi"})
    context = {
        "workspace": workspace or Path.cwd(),
        "limits": {"tool_output_max_bytes": 32_000, "max_command_timeout_ms": 30_000},
    }
    call_ = {"id": "c1", "name": "mcp", "arguments": arguments}
    try:
        action = await tool_object.prepare(call_, context)
        return await tool_object.execute(action, context)
    finally:
        await tool_object.close()


# ------------------------------------------------------------------ the first sign-in


def test_a_first_sign_in_from_the_terminal_then_a_test_and_a_list(home, capsys, monkeypatch):
    with loopback() as imitation:
        configure(home, imitation)
        browser = Browser(imitation)
        monkeypatch.setattr(mcp_auth, "open_browser", browser)
        assert main(["login", "docs"], home=home) == 0
        out = capsys.readouterr()
        lines = out.out.splitlines()
        assert lines[0] == f"Signing in to docs ({imitation.mcp_url}) with {imitation.base}."
        assert lines[1] == "Your browser opens the sign-in page. If it does not, open this address:"
        assert lines[2] == "  " + browser.opened[0]
        assert lines[3] == "Waiting for the sign-in, up to 5 minutes (Ctrl-C stops)."
        assert (
            lines[-1]
            == "Signed in to docs. Sessions can use it now; gearfifth mcp logout docs signs out."
        )
        assert browser.done.wait(5) and browser.pages[0][0] == 200
        assert "Signed in to docs" in browser.pages[0][1]
        assert "return to the terminal" in browser.pages[0][1]
        assert imitation.violations == []
        # The order the specification gives: a request without a token, the
        # resource metadata the challenge names, the server metadata, registration,
        # the browser, the token request.
        steps = [(r["method"], urlsplit(r["url"]).path) for r in imitation.requests]
        assert steps == [
            ("POST", "/mcp"),
            ("GET", "/.well-known/oauth-protected-resource/mcp"),
            ("GET", "/.well-known/oauth-authorization-server"),
            ("POST", "/register"),
            ("GET", "/authorize"),
            ("POST", "/token"),
        ]
        assert "authorization" not in imitation.requests[0]["headers"]
        authorize = parse_qs(urlsplit(browser.opened[0]).query)
        assert authorize["scope"] == ["files:read"]
        assert authorize["resource"] == [imitation.mcp_url]
        assert authorize["code_challenge_method"] == ["S256"]
        redirect = authorize["redirect_uri"][0]
        assert redirect.startswith("http://127.0.0.1:") and redirect.endswith("/callback")

        record = saved(home)[imitation.mcp_url]
        assert record["state"] == "signed_in" and record["client_source"] == "registered"
        assert record["access_token"] in imitation.service.access
        assert record["refresh_token"] in imitation.service.refresh
        token_file = home / ".gearfifth" / mcp_auth.FILE_NAME
        assert stat.S_IMODE(token_file.stat().st_mode) == 0o600
        assert stat.S_IMODE(token_file.parent.stat().st_mode) == 0o700
        # The listener is closed: the redirect address answers no more.
        with pytest.raises(httpx.ConnectError):
            httpx.get(redirect, timeout=2, trust_env=False)

        assert main(["test", "docs"], home=home) == 0
        tested = capsys.readouterr().out
        assert "offers 1 tool:\n  echo\n" in tested
        assert "Signed in; gearfifth mcp logout docs signs out." in tested
        mcp_posts = imitation.seen("POST", "/mcp")[1:]
        assert mcp_posts and all(
            r["headers"]["authorization"] == "Bearer " + record["access_token"] for r in mcp_posts
        )
        assert main(["list"], home=home) == 0
        listed = capsys.readouterr().out
        assert "\n      signed in\n" in listed
        assert_kept_only_in_the_token_file(imitation, home.parent, out.out, out.err, tested, listed)


def test_a_server_that_needs_no_sign_in_is_left_as_it_is(home, capsys):
    with loopback() as imitation:
        imitation.rules["prm_at"] = "none"
        # This imitation lets anyone in.
        imitation.valid_access = lambda header: {"resource": imitation.resource}
        server = configure(home, imitation)
        assert asyncio.run(sign_in(home, server, Browser()))[0] is False
        assert saved(home) == {}


# ------------------------------------------------------------------ discovery


@pytest.mark.parametrize(
    ("prm_at", "issuer_path", "metadata_at", "expected"),
    [
        (
            "path",
            "",
            "oauth",
            [
                "/.well-known/oauth-protected-resource/mcp",
                "/.well-known/oauth-authorization-server",
            ],
        ),
        (
            "root",
            "",
            "oidc",
            [
                "/.well-known/oauth-protected-resource/mcp",
                "/.well-known/oauth-protected-resource",
                "/.well-known/oauth-authorization-server",
                "/.well-known/openid-configuration",
            ],
        ),
        (
            "header",
            "/tenant1",
            "oidc",
            [
                "/.well-known/oauth-protected-resource/mcp",
                "/.well-known/oauth-authorization-server/tenant1",
                "/.well-known/openid-configuration/tenant1",
            ],
        ),
        (
            "header",
            "/tenant1",
            "oidc_append",
            [
                "/.well-known/oauth-protected-resource/mcp",
                "/.well-known/oauth-authorization-server/tenant1",
                "/.well-known/openid-configuration/tenant1",
                "/tenant1/.well-known/openid-configuration",
            ],
        ),
    ],
)
def test_discovery_tries_the_addresses_in_the_order_of_the_specification(
    home, prm_at, issuer_path, metadata_at, expected
):
    with loopback(
        prm_at=prm_at, issuer_path=issuer_path, service={"metadata_at": metadata_at}
    ) as imitation:
        if prm_at == "root":
            imitation.resource = imitation.base  # a resource at the root covers /mcp
        server = configure(home, imitation)
        browser = Browser(imitation)
        assert asyncio.run(sign_in(home, server, browser))[0] is True
        got = [urlsplit(r["url"]).path for r in imitation.seen("GET") if "well-known" in r["url"]]
        assert got == expected
        assert imitation.violations == []
        assert saved(home)[imitation.mcp_url]["issuer"] == imitation.service.issuer


def test_a_server_that_asks_but_publishes_no_metadata_says_what_to_do(home):
    with loopback(prm_at="none") as imitation:
        server = configure(home, imitation)
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, Browser(imitation)))
        assert "asks for sign-in but does not say how" in caught.value.message
        assert "bearer_token_env" in caught.value.message


# ------------------------------------------------------------------ becoming a client


def test_a_client_id_in_the_settings_comes_before_registration(home):
    with loopback() as imitation:
        server = configure(home, imitation, oauth_client_id="preregistered-gear")
        browser = Browser(imitation)
        assert asyncio.run(sign_in(home, server, browser))[0] is True
        assert imitation.seen("POST", "/register") == []
        assert parse_qs(urlsplit(browser.opened[0]).query)["client_id"] == ["preregistered-gear"]
        record = saved(home)[imitation.mcp_url]
        assert (
            record["client_source"] == "configured" and record["client_id"] == "preregistered-gear"
        )
        assert imitation.violations == []


def test_without_registration_or_a_client_id_the_user_is_told_how_to_get_one(home):
    with loopback(service={"registration": False}) as imitation:
        server = configure(home, imitation)
        browser = Browser(imitation)
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, browser))
        message = caught.value.message
        assert "does not register apps by itself" in message
        assert 'oauth_client_id = "..." under [mcp_servers.docs]' in message
        assert "http://127.0.0.1/callback" in message and "gearfifth mcp login docs" in message
        assert browser.opened == [] and saved(home) == {}


def test_a_registered_confidential_client_authenticates_its_token_requests(home):
    rules = {"auth_methods": ["client_secret_basic"], "lifetime": 3600}
    with loopback(service=rules) as imitation:
        server = configure(home, imitation)
        assert asyncio.run(sign_in(home, server, Browser(imitation)))[0] is True
        record = saved(home)[imitation.mcp_url]
        assert record["auth_method"] == "client_secret_basic" and record["client_secret"]
        token = imitation.seen("POST", "/token")[0]
        assert token["headers"]["authorization"].startswith("Basic ")
        assert b"client_secret" not in token["body"]
        assert imitation.violations == []


def test_a_client_id_is_not_used_with_another_sign_in_service(home):
    with loopback() as imitation:
        server = configure(home, imitation, oauth_client_id="preregistered-gear")
        assert asyncio.run(sign_in(home, server, Browser(imitation)))[0] is True
        second = imitation.add_service("second", imitation.base + "/second")
        imitation.rules["authorization_servers"] = [second.issuer]
        browser = Browser(imitation)
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, browser))
        assert "for which its oauth_client_id was used" in caught.value.message
        assert browser.opened == []
        assert not [r for r in imitation.requests if "second" in r["url"]]


# ------------------------------------------------------------------ refusals


@pytest.mark.parametrize("methods", [None, ["plain"]])
def test_a_sign_in_service_without_pkce_s256_is_refused(home, methods):
    with loopback(service={"pkce": methods}) as imitation:
        server = configure(home, imitation)
        browser = Browser(imitation)
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, browser))
        assert "PKCE with S256" in caught.value.message
        assert browser.opened == [] and imitation.seen("GET", "/authorize") == []


def test_metadata_with_another_issuer_is_refused(home):
    with loopback(service={"metadata_issuer": "https://honest.example.test"}) as imitation:
        server = configure(home, imitation)
        browser = Browser(imitation)
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, browser))
        assert "names the issuer https://honest.example.test" in caught.value.message
        assert browser.opened == [] and saved(home) == {}


@pytest.mark.parametrize(
    ("iss", "said"),
    [
        ("wrong", "came from https://other.example.test"),
        ("missing", "does not name the sign-in service, which said it would"),
    ],
)
def test_an_answer_from_another_issuer_is_refused_before_the_code_is_sent(home, iss, said):
    with loopback(service={"iss": iss, "deny": False}) as imitation:
        server = configure(home, imitation)
        browser = Browser(imitation)
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, browser))
        assert said in caught.value.message
        assert imitation.seen("POST", "/token") == [] and saved(home) == {}
        assert browser.done.wait(5) and "Sign-in did not finish" in browser.pages[0][1]


def test_an_iss_the_server_did_not_announce_is_still_compared(home):
    with loopback(service={"iss": "unadvertised"}) as imitation:
        server = configure(home, imitation)
        assert asyncio.run(sign_in(home, server, Browser(imitation)))[0] is True


def test_an_error_with_a_wrong_iss_is_not_shown(home):
    with loopback(service={"iss": "wrong", "deny": True}) as imitation:
        server = configure(home, imitation)
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, Browser(imitation)))
        assert "access_denied" not in caught.value.message
        assert "came from https://other.example.test" in caught.value.message


def test_a_denied_sign_in_says_what_the_service_said(home):
    with loopback(service={"deny": True}) as imitation:
        server = configure(home, imitation)
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, Browser(imitation)))
        assert caught.value.message == "The sign-in service did not sign you in: access_denied"


def test_a_token_reply_for_another_resource_is_refused(home):
    with loopback(service={"reply_resource": "https://other.example.test/mcp"}) as imitation:
        server = configure(home, imitation)
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, Browser(imitation)))
        assert "issued a token for https://other.example.test/mcp" in caught.value.message
        assert saved(home) == {}


def test_metadata_for_another_resource_is_refused(home):
    with loopback(resource="https://other.example.test/mcp") as imitation:
        server = configure(home, imitation)
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, Browser(imitation)))
        assert "is for https://other.example.test/mcp, not for" in caught.value.message


def test_a_wrong_state_is_refused_and_the_right_answer_still_counts(home):
    def answers(location):
        wrong = location.replace("state=", "state=X")
        return [wrong, location]

    with loopback() as imitation:
        server = configure(home, imitation)
        browser = Browser(imitation, answer=answers)
        result, lines = asyncio.run(sign_in(home, server, browser))
        assert result is True
        assert "Ignored an answer that does not belong to this sign-in." in lines
        # The stand-in browser reads the last page in its own thread: wait for it, as
        # the other tests do, before reading what it got.
        assert browser.done.wait(5)
        assert browser.pages[0][0] == 400 and "Not this sign-in" in browser.pages[0][1]
        assert browser.pages[1][0] == 200
        assert len(imitation.seen("POST", "/token")) == 1
        assert imitation.violations == []


def test_only_a_wrong_state_ends_at_the_time_limit_with_nothing_saved(home):
    with loopback() as imitation:
        server = configure(home, imitation)
        browser = Browser(
            imitation, answer=lambda location: [location.replace("state=", "state=X")]
        )
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, browser, seconds=1))
        assert caught.value.code == "timeout"
        assert caught.value.message == (
            "The sign-in to docs did not finish within 1 second; nothing was saved. "
            "To try again: gearfifth mcp login docs"
        )
        assert imitation.seen("POST", "/token") == [] and saved(home) == {}


async def test_the_listener_takes_one_answer_at_its_own_path_and_host():
    ignored = []
    listener = mcp_auth._Listener("docs", lambda: ignored.append(1))
    await listener.open()
    listener.state = "the-state-of-this-sign-in-0123456789abcdef"
    assert listener.redirect_uri.startswith("http://127.0.0.1:")
    port = int(listener.authority.rsplit(":", 1)[1])
    async with httpx.AsyncClient(trust_env=False) as client:
        base = f"http://{listener.authority}"
        other = await client.get(f"{base}/favicon.ico")
        assert other.status_code == 404
        moved = await client.get(
            f"{base}/callback?state={listener.state}&code=c", headers={"Host": "other.test"}
        )
        assert moved.status_code == 400 and not listener.answer.done()
        posted = await client.post(f"{base}/callback?state={listener.state}&code=c")
        assert posted.status_code == 400 and not listener.answer.done()
        twice = await client.get(f"{base}/callback?state={listener.state}&state=x&code=c")
        assert twice.status_code == 400 and ignored == [1]
        wrong = await client.get(f"{base}/callback?state=another&code=c")
        assert wrong.status_code == 400 and ignored == [1, 1]
        empty = await client.get(f"{base}/callback?state=&code=c")
        assert empty.status_code == 400 and ignored == [1, 1, 1]
        assert not listener.answer.done()
        first = asyncio.ensure_future(client.get(f"{base}/callback?state={listener.state}&code=c"))
        answer = await asyncio.wait_for(asyncio.shield(listener.answer), 5)
        assert answer.params == {"state": listener.state, "code": "c"}
        again = await client.get(f"{base}/callback?state={listener.state}&code=d")
        assert again.status_code == 409 and "Already answered" in again.text
        await listener.finish(answer, True)
        page = await first
        assert page.status_code == 200 and "Signed in to docs" in page.text
        assert page.headers["cache-control"] == "no-store"
    await listener.close()
    with socket.socket() as probe:
        assert probe.connect_ex(("127.0.0.1", port)) != 0


@pytest.mark.parametrize(
    ("change", "said"),
    [
        (
            {"token": "http://auth.example.test/token"},
            "its token_endpoint (http://auth.example.test/token) is not an HTTPS address",
        ),
        (
            {"authorize": "http://auth.example.test/authorize"},
            "its authorization_endpoint (http://auth.example.test/authorize) is not an HTTPS address",
        ),
        (
            {"authorize": "javascript:alert(1)//x"},
            "its authorization_endpoint (javascript:alert(1)//x) holds",
        ),
        (
            {"authorize": "file:///etc/passwd"},
            "its authorization_endpoint (file:///etc/passwd) holds",
        ),
        (
            {"token": "https://127.0.0.1/token"},
            "is on this computer, which only a server on this computer may name",
        ),
        ({"register": "http://auth.example.test/register"}, "its registration_endpoint"),
    ],
)
def test_addresses_that_are_not_https_are_refused_for_a_remote_server(
    home, monkeypatch, change, said
):
    with remote(monkeypatch, service={"endpoints": change}) as imitation:
        server = configure(home, imitation)
        browser = Browser(imitation)
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, browser))
        assert said in caught.value.message
        assert browser.opened == [] and saved(home) == {}
        assert imitation.seen("POST", "/token") == []


def test_a_remote_server_signs_in_at_https_addresses(home, monkeypatch):
    with remote(monkeypatch) as imitation:
        server = configure(home, imitation)
        browser = Browser(imitation)
        assert asyncio.run(sign_in(home, server, browser))[0] is True
        assert browser.done.wait(5) and browser.pages[0][0] == 200
        assert imitation.violations == []
        result = asyncio.run(call(server))
        assert result["status"] == "success", result
        sent = imitation.seen("POST", "/mcp")[-1]["headers"]["authorization"]
        assert sent == "Bearer " + saved(home)[imitation.mcp_url]["access_token"]


def test_a_remote_issuer_over_plain_http_is_refused(home, monkeypatch):
    with remote(monkeypatch, auth="http://auth.example.test") as imitation:
        server = configure(home, imitation)
        with pytest.raises(GearFifthError) as caught:
            asyncio.run(sign_in(home, server, Browser(imitation)))
        assert "the sign-in service's identifier (http://auth.example.test) is not an HTTPS" in (
            caught.value.message
        )


# ------------------------------------------------------------------ using and renewing tokens


def signed_in(home, imitation, **settings) -> dict:
    server = configure(home, imitation, **settings)
    assert asyncio.run(sign_in(home, server, Browser(imitation)))[0] is True
    return server


def test_a_token_close_to_its_expiry_is_renewed_first_and_its_refresh_token_rotates(
    home, monkeypatch
):
    with loopback() as imitation:
        server = signed_in(home, imitation)
        before = saved(home)[imitation.mcp_url]
        later = time.time() + 3600
        monkeypatch.setattr(mcp_auth, "_now", lambda: later)
        result = asyncio.run(call(server))
        assert result["status"] == "success", result
        after = saved(home)[imitation.mcp_url]
        assert after["access_token"] != before["access_token"]
        assert after["refresh_token"] != before["refresh_token"]
        assert imitation.service.refresh[before["refresh_token"]]["used"]
        refreshes = [r for r in imitation.seen("POST", "/token") if b"refresh_token" in r["body"]]
        assert len(refreshes) == 1
        form = parse_qs(refreshes[0]["body"].decode())
        assert form["resource"] == [imitation.mcp_url] and form["grant_type"] == ["refresh_token"]
        assert imitation.violations == []


def test_a_refused_token_is_renewed_once_and_the_request_sent_again(home):
    with loopback() as imitation:
        server = signed_in(home, imitation)
        imitation.expire_access()
        result = asyncio.run(call(server, "call", "echo"))
        assert result["status"] == "success", result
        assert (
            len([r for r in imitation.seen("POST", "/token") if b"refresh_token" in r["body"]]) == 1
        )
        calls = [r for r in imitation.seen("POST", "/mcp") if b'"tools/call"' in r["body"]]
        assert len(calls) == 1  # a refused call is not one the server ran
        assert imitation.violations == []


def test_when_renewal_fails_the_user_is_told_the_command_that_signs_in_again(home, capsys):
    with loopback() as imitation:
        server = signed_in(home, imitation)
        imitation.expire_access()
        imitation.expire_refresh()
        result = asyncio.run(call(server))
        assert result["status"] == "failed"
        assert result["error"]["message"] == (
            "Your sign-in to MCP server docs has expired; sign in again with /mcp login docs, "
            "or with gearfifth mcp login docs in a terminal"
        )
        assert result["error"]["side_effect"] == "none"
        assert saved(home)[imitation.mcp_url]["state"] == "expired"
        assert "access_token" not in saved(home)[imitation.mcp_url]
        assert main(["test", "docs"], home=home) == 1
        assert capsys.readouterr().err == (
            "Gear Fifth: Your sign-in to MCP server docs has expired; sign in again with: "
            "gearfifth mcp login docs\n"
        )
        assert main(["list"], home=home) == 0
        assert "sign-in expired: gearfifth mcp login docs" in capsys.readouterr().out


def test_a_fresh_token_that_is_refused_too_ends_without_another_renewal(home):
    with loopback() as imitation:
        server = signed_in(home, imitation)
        imitation.expire_access()
        original = imitation.valid_access
        imitation.valid_access = lambda header: None  # every token is refused now
        result = asyncio.run(call(server))
        assert result["status"] == "failed"
        assert result["error"]["message"].startswith(
            "MCP server docs refused your sign-in; sign in again"
        )
        assert (
            len([r for r in imitation.seen("POST", "/token") if b"refresh_token" in r["body"]]) == 1
        )
        imitation.valid_access = original


def test_a_token_renewed_before_a_request_and_then_refused_is_not_renewed_again(home, monkeypatch):
    with loopback() as imitation:
        server = signed_in(home, imitation)
        later = time.time() + 3600
        monkeypatch.setattr(mcp_auth, "_now", lambda: later)
        imitation.valid_access = lambda header: None
        result = asyncio.run(call(server))
        assert result["error"]["message"].startswith("MCP server docs refused your sign-in")
        renewals = [r for r in imitation.seen("POST", "/token") if b"refresh_token" in r["body"]]
        assert len(renewals) == 1


async def test_an_answer_before_the_listener_has_a_state_is_never_taken():
    listener = mcp_auth._Listener("docs", lambda: None)
    await listener.open()
    try:
        async with httpx.AsyncClient(trust_env=False) as client:
            page = await client.get(f"http://{listener.authority}/callback?state=&code=c")
        assert page.status_code == 400 and not listener.answer.done()
    finally:
        await listener.close()


def test_a_server_that_names_another_sign_in_service_is_refused(home):
    with loopback() as imitation:
        server = signed_in(home, imitation)
        record = saved(home)[imitation.mcp_url]
        second = imitation.add_service("second", imitation.base + "/second")
        imitation.rules["authorization_servers"] = [second.issuer]
        imitation.expire_access()
        result = asyncio.run(call(server))
        assert result["status"] == "failed"
        assert result["error"]["message"].startswith(
            f"MCP server docs now names another sign-in service ({second.issuer}) than the one "
            "you signed in with; Gear Fifth sent your sign-in to neither; sign in again with"
        )
        # Nothing went to the new service, and the old one was not asked to renew.
        assert not [r for r in imitation.requests if "/second" in r["url"]]
        assert [r for r in imitation.seen("POST", "/token") if b"refresh_token" in r["body"]] == []
        assert saved(home)[imitation.mcp_url]["refresh_token"] == record["refresh_token"]


def test_the_token_goes_only_to_the_address_it_was_issued_for(home):
    with loopback() as imitation:
        server = signed_in(home, imitation)
        token = saved(home)[imitation.mcp_url]["access_token"]
        # The same host at another path, and the same server answering with a
        # redirect to another origin: neither gets the token.
        other = {"url": imitation.base + "/other/mcp"}
        asyncio.run(call(other))
        assert all(
            "authorization" not in r["headers"] for r in imitation.requests if "/other/" in r["url"]
        )
        with loopback() as elsewhere:
            imitation.rules["redirect"] = elsewhere.mcp_url
            result = asyncio.run(call(server))
            assert "answered with a redirect (HTTP 307)" in result["error"]["message"]
            assert elsewhere.requests == []
        imitation.rules["redirect"] = None
        assert token not in json.dumps(dict(os.environ))
        tool = McpTool({"docs": server, "local": {"command": sys.executable}}, env={"PATH": "/bin"})
        assert token not in json.dumps(tool.servers, default=str)


def test_more_access_asked_for_is_joined_to_the_next_sign_in(home):
    with loopback(insufficient_for="write") as imitation:
        server = signed_in(home, imitation)
        result = asyncio.run(call(server, "call", "write"))
        assert result["error"]["message"].startswith(
            "MCP server docs needs more access than you signed in for (files:write); sign in again"
        )
        assert saved(home)[imitation.mcp_url]["wanted_scope"] == "files:write"
        browser = Browser(imitation)
        assert asyncio.run(sign_in(home, server, browser))[0] is True
        assert parse_qs(urlsplit(browser.opened[0]).query)["scope"] == ["files:read files:write"]


# ------------------------------------------------------------------ in the terminal


def test_without_a_browser_the_address_it_ends_on_can_be_pasted(home):
    with loopback() as imitation:
        server = configure(home, imitation)
        browser = Browser(imitation, opens=False)
        lines: list[str] = []
        pasted: asyncio.Queue = asyncio.Queue()

        async def run():
            task = asyncio.ensure_future(
                mcp_auth.sign_in(
                    "docs", server, say=lines.append, opener=browser, pasted=pasted.get, home=home
                )
            )
            while not browser.opened:
                await asyncio.sleep(0.01)
            location = await asyncio.to_thread(browser.sent_back, browser.opened[0])
            await pasted.put("not an address")
            await pasted.put(location.replace("state=", "state=X"))
            await pasted.put("  " + location + "  ")
            return await task

        assert asyncio.run(run()) is True
        assert "No browser opens here. Open this address in a browser on any computer:" in lines
        assert any(
            line.startswith("If the browser is on another computer, paste here") for line in lines
        )
        assert any(line.startswith("That is not the address the browser ends on") for line in lines)
        assert "Ignored an answer that does not belong to this sign-in." in lines
        assert saved(home)[imitation.mcp_url]["state"] == "signed_in"


def test_login_and_logout_take_only_a_name(home, capsys):
    configure(home, "https://docs.example.test/mcp")
    assert main(["login", "docs", "--token", "abc"], home=home) == 2
    assert main(["login"], home=home) == 2
    assert "Use gearfifth mcp add" in capsys.readouterr().err
    assert main(["login", "nothing"], home=home) == 2
    assert "No MCP server is named nothing" in capsys.readouterr().err


def test_login_refuses_servers_that_do_not_sign_in(home, capsys):
    (home / ".gearfifth/config.toml").write_text(
        '[mcp_servers.local]\ncommand = "/bin/cat"\n'
        '[mcp_servers.fixed]\nurl = "https://fixed.example.test/mcp"\nbearer_token_env = "FIXED"\n'
    )
    assert main(["login", "local"], home=home) == 2
    assert "is a program Gear Fifth starts" in capsys.readouterr().err
    assert main(["login", "fixed"], home=home) == 2
    assert "uses the token in FIXED" in capsys.readouterr().err


def test_logout_revokes_the_tokens_and_removes_them(home, capsys):
    with loopback() as imitation:
        signed_in(home, imitation)
        record = saved(home)[imitation.mcp_url]
        assert main(["logout", "docs"], home=home) == 0
        assert capsys.readouterr().out == (
            "Signed out of docs: Gear Fifth removed its tokens, and the sign-in service revoked them.\n"
        )
        revoked = [parse_qs(r["body"].decode()) for r in imitation.seen("POST", "/revoke")]
        assert [(f["token"][0], f["token_type_hint"][0]) for f in revoked] == [
            (record["refresh_token"], "refresh_token"),
            (record["access_token"], "access_token"),
        ]
        assert imitation.service.refresh[record["refresh_token"]]["revoked"]
        assert not (home / ".gearfifth" / mcp_auth.FILE_NAME).exists()
        assert main(["logout", "docs"], home=home) == 0
        assert capsys.readouterr().out == "You are not signed in to docs.\n"
        assert main(["test", "docs"], home=home) == 1
        assert capsys.readouterr().err == (
            "Gear Fifth: MCP server docs needs you to sign in; sign in with: gearfifth mcp login docs\n"
        )
        assert main(["list"], home=home) == 0
        assert "sign-in needed: gearfifth mcp login docs" in capsys.readouterr().out


def test_add_offers_the_sign_in_at_once(home, capsys):
    with loopback() as imitation:
        server = {"url": imitation.mcp_url}
        configure(home, imitation)
        answers = iter(["", None])

        async def ask():
            return next(answers)

        browser = Browser(imitation)
        assert asyncio.run(offer_sign_in(home, "docs", server, ask, opener=browser)) == 0
        out = capsys.readouterr().out
        assert out.startswith("docs needs you to sign in.\nSign in now? [Y/n] Signing in to docs")
        assert saved(home)[imitation.mcp_url]["state"] == "signed_in"


def test_add_says_how_to_sign_in_later_when_declined(home, capsys):
    with loopback() as imitation:
        server = {"url": imitation.mcp_url}
        configure(home, imitation)

        async def ask():
            return "n"

        assert asyncio.run(offer_sign_in(home, "docs", server, ask, opener=Browser())) == 0
        assert capsys.readouterr().out.endswith("Sign in later with: gearfifth mcp login docs\n")
        assert saved(home)[imitation.mcp_url] == {"state": "needed"}


def test_add_outside_a_terminal_contacts_no_server(home, capsys):
    with loopback() as imitation:
        (home / ".gearfifth/config.toml").write_text("")
        assert main(["add", "docs", "--url", imitation.mcp_url], home=home) == 0
        assert imitation.requests == []


# ------------------------------------------------------------------ the file


def test_the_token_file_is_refused_through_a_link_and_with_a_second_name(home, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text('{"version": 1, "servers": {}}')
    path = home / ".gearfifth" / mcp_auth.FILE_NAME
    path.symlink_to(target)
    with pytest.raises(GearFifthError) as caught:
        mcp_auth.status("https://docs.example.test/mcp", home)
    assert "is a symbolic link, so Gear Fifth does not read or change it" in caught.value.message
    with pytest.raises(GearFifthError):
        mcp_auth.remember_needed("https://docs.example.test/mcp", home)
    assert path.is_symlink() and target.read_text() == '{"version": 1, "servers": {}}'
    path.unlink()
    os.link(target, path)
    with pytest.raises(GearFifthError) as caught:
        mcp_auth.status("https://docs.example.test/mcp", home)
    assert "has a second name (a hard link)" in caught.value.message


def test_the_token_file_is_made_private_and_said_once(home):
    mcp_auth.remember_needed("https://docs.example.test/mcp", home)
    path = home / ".gearfifth" / mcp_auth.FILE_NAME
    os.chmod(path, 0o644)
    os.chmod(path.parent, 0o755)
    assert mcp_auth.status("https://docs.example.test/mcp", home) == "sign-in needed"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    notices = credentials.take_notices(home)
    assert any("which holds your MCP sign-ins, could be read by other users" in n for n in notices)
    assert credentials.take_notices(home) == []


def test_a_damaged_token_file_is_refused_with_what_to_do(home):
    path = home / ".gearfifth" / mcp_auth.FILE_NAME
    path.write_text('{"version": 1, "servers": {"x": {"state": "signed_in"}}}')
    os.chmod(path, 0o600)
    with pytest.raises(GearFifthError) as caught:
        mcp_auth.status("x", home)
    assert caught.value.message == (
        f"{path} is not a valid file of MCP sign-ins; delete it, then sign in again with: "
        "gearfifth mcp login NAME"
    )


def test_saves_replace_the_file_in_one_rename_and_remove_leftovers(home):
    folder = home / ".gearfifth"
    leftover = folder / f".{mcp_auth.FILE_NAME}.123.abcd.tmp"
    leftover.write_text("partial")
    mcp_auth.remember_needed("https://a.example.test/mcp", home)
    mcp_auth.remember_needed("https://b.example.test/mcp", home)
    assert not leftover.exists()
    assert set(saved(home)) == {"https://a.example.test/mcp", "https://b.example.test/mcp"}
    assert [p.name for p in folder.iterdir() if p.name.endswith(".tmp")] == []


def test_a_locked_file_waits_for_the_other_writer(home, monkeypatch):
    import fcntl

    monkeypatch.setattr(credentials, "LOCK_SECONDS", 0.2)
    fd = os.open(home / ".gearfifth", os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        with pytest.raises(GearFifthError) as caught:
            mcp_auth.remember_needed("https://a.example.test/mcp", home)
        assert caught.value.code == "busy"
    finally:
        os.close(fd)
    mcp_auth.remember_needed("https://a.example.test/mcp", home)


# ------------------------------------------------------------------ small parts


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (
            'Bearer resource_metadata="https://a.test/.well-known/oauth-protected-resource", scope="files:read"',
            [
                (
                    "bearer",
                    {
                        "resource_metadata": "https://a.test/.well-known/oauth-protected-resource",
                        "scope": "files:read",
                    },
                )
            ],
        ),
        (
            'Basic realm="x", Bearer error=invalid_token, scope="a b"',
            [("basic", {"realm": "x"}), ("bearer", {"error": "invalid_token", "scope": "a b"})],
        ),
        ("Negotiate abc==, Bearer", [("negotiate", {}), ("bearer", {})]),
        ('Bearer realm="a \\"q\\" b"', [("bearer", {"realm": 'a "q" b'})]),
        ('Bearer scope="one", scope="two"', [("bearer", {"scope": "one"})]),
    ],
)
def test_www_authenticate_challenges_are_read_as_rfc_9110_writes_them(header, expected):
    assert mcp_auth.parse_challenges([header]) == expected


def test_a_client_id_setting_must_be_printable_and_for_an_address():
    from gearfifth.mcp import validate_servers

    validate_servers({"docs": {"url": "https://a.test/mcp", "oauth_client_id": "abc"}})
    for bad in (
        {"url": "https://a.test/mcp", "oauth_client_id": "a\nb"},
        {"url": "https://a.test/mcp", "oauth_client_id": ""},
        {"command": "/bin/cat", "oauth_client_id": "abc"},
        {"url": "https://a.test/mcp", "bearer_token_env": "T", "oauth_client_id": "abc"},
    ):
        with pytest.raises(GearFifthError):
            validate_servers({"docs": bad})


def test_the_browser_opens_only_web_addresses_and_not_in_a_terminal_without_display(monkeypatch):
    assert not mcp_auth._openable("javascript:alert(1)")
    assert not mcp_auth._openable("file:///etc/passwd")
    assert not mcp_auth._openable("https://a.test/x y")
    assert mcp_auth._openable("https://a.test/authorize?x=1")
    monkeypatch.undo()  # the real open_browser, with webbrowser itself replaced below
    import webbrowser

    opened = []
    monkeypatch.setattr(webbrowser, "open", lambda url, new=0: opened.append(url) or True)
    monkeypatch.setattr(sys, "platform", "linux")
    for name in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER"):
        monkeypatch.delenv(name, raising=False)
    assert mcp_auth.open_browser("https://a.test/") is False and opened == []
    monkeypatch.setenv("DISPLAY", ":0")
    assert mcp_auth.open_browser("https://a.test/") is True and opened == ["https://a.test/"]


def test_a_probe_sends_no_token_even_when_signed_in(home):
    with loopback() as imitation:
        server = signed_in(home, imitation)
        challenge = asyncio.run(mcp_auth.probe("docs", server))
        assert challenge is not None and challenge.scope == "files:read"
        assert "authorization" not in imitation.seen("POST", "/mcp")[-1]["headers"]


def test_a_connection_with_a_fixed_token_never_uses_a_sign_in(home, tmp_path):
    with loopback() as imitation:
        signed_in(home, imitation)
        connection = _Connection(
            {"url": imitation.mcp_url}, {}, "fixed-token-value", tmp_path, "docs"
        )
        connection.client = httpx.AsyncClient(trust_env=False)

        async def run():
            try:
                with pytest.raises(GearFifthError) as caught:
                    await connection.request("initialize", {})
                return caught.value.message
            finally:
                await connection.close()

        message = asyncio.run(run())
        assert message.startswith("MCP server docs refused the request (HTTP 401)")
        assert (
            imitation.seen("POST", "/mcp")[-1]["headers"]["authorization"]
            == "Bearer fixed-token-value"
        )


def test_help_and_the_command_line_know_login_and_logout(home, capsys):
    from gearfifth.cli_arguments import reject_mistyped_command

    assert main(["--help"], home=home) == 0
    shown = capsys.readouterr().out
    assert "login NAME           sign in to a server that asks for it, in the browser" in shown
    assert "logout NAME          sign out of a server and remove its tokens" in shown
    with pytest.raises(GearFifthError) as caught:
        reject_mistyped_command(["mpc", "login", "docs"], True)
    assert caught.value.message.startswith('Did you mean "gearfifth mcp login docs"?')
