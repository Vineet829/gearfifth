"""Signing in to MCP servers that require it: the client side of MCP authorization.

Gear Fifth follows the authorization part of the MCP specification, revision
2025-11-25 (the one it requests), with the checks that revision 2026-07-28 adds
on top: the issuer in the browser's answer (RFC 9207), ``application_type`` in a
registration, and a client bound to the authorization server it came from.

1. A request without a token is answered with HTTP 401 and a WWW-Authenticate
   challenge (RFC 9110 11.6.1, RFC 6750 3). Its ``resource_metadata`` (RFC 9728
   5.1) is the address of the protected-resource metadata; without it, the
   well-known address at the server's path is tried, then the one at the root
   (RFC 9728 3.1), in the order the MCP specification gives.
2. That metadata names the resource and its authorization servers (RFC 9728 2).
   Its ``resource`` must be the server's address or a parent of it on the same
   origin (RFC 9728 3.3 asks for the identical address; the MCP specification's
   root form implies the parent, and the MCP SDKs accept it the same way).
3. The first authorization server's metadata is read from the RFC 8414 3.1
   address, then from the OpenID Connect ones (RFC 8414 5), in the MCP order.
   Its ``issuer`` must be the one asked for (RFC 8414 3.3), every address it
   names must use HTTPS (OAuth 2.1 1.5), and it must offer PKCE with S256.
4. The client identifier is ``oauth_client_id`` from the server's settings when
   the user put one there, else one from dynamic registration (RFC 7591) when
   the server offers it, else the user is told how to get one. Client ID
   metadata documents are not used: they need a document that Gear Fifth
   publishes at an HTTPS address of its own, and there is none.
5. Authorization code with PKCE S256 (OAuth 2.1 4.1.1, RFC 7636 4), a ``state``
   checked on return, ``resource`` (RFC 8707 2) in both requests, and a redirect
   to a loopback address on a free port (RFC 8252 7.3, OAuth 2.1 8.4.2).
6. Tokens (OAuth 2.1 3.2.3) are renewed with the refresh token (4.3), whose
   rotation is kept (4.3.2), and revoked on sign-out (RFC 7009 2).

What this module guarantees:

- Sign-ins live in one file, ``~/.gearfifth/mcp-tokens.json``, with the
  protections of the saved model keys: the state folder and its lock come from
  ``gearfifth.credentials``, the file is private to the user (access read back),
  links and files of others are refused, and a save replaces it in one rename.
- A token is sent only in the Authorization header of a request to the exact
  address it was issued for. Redirects are never followed, and no token is put
  in an environment, so commands, hooks, language servers and other MCP servers
  never receive one. No message holds a token.
- Every token, refresh token and client secret this process reads or receives
  is registered with ``hide_in_records``, so the session journal, exports and
  crash records hold ``<redacted>`` in its place.
- Nothing about a sign-in is taken from a command line: the browser's answer
  comes back to the loopback listener, or is pasted at the prompt.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import errno
import fcntl
import hashlib
import html
import json
import os
import re
import secrets
import stat
import sys
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable
from urllib.parse import parse_qsl, quote, quote_plus, urlencode, urlsplit, urlunsplit

import httpx

from . import credentials
from .network import client_options, failure_hint, is_loopback
from .protocol import GearFifthError
from .providers.common import hide_in_records, redact_records
from .providers.registry import header_text

FILE_NAME = "mcp-tokens.json"
CALLBACK_PATH = "/callback"
# How long a sign-in waits for the browser's answer.
SIGN_IN_SECONDS = 300
# Each request to an authorization server or for metadata.
REQUEST_SECONDS = 15
# How long one connection to the loopback listener may take to send its request.
LISTENER_READ_SECONDS = 10
MAX_BODY = 1024 * 1024
MAX_FILE_BYTES = 1024 * 1024
MAX_TOKEN_BYTES = 16 * 1024
MAX_REQUEST_BYTES = 16 * 1024
# A token is renewed this long before it expires, or at half its lifetime when
# that is shorter, so that a token valid for a minute is not renewed at every use.
RENEW_EARLY_SECONDS = 60
CLIENT_NAME = "Gear Fifth"
PROTOCOL_VERSION = "2025-11-25"
_JSON = {"Accept": "application/json"}
# RFC 6749 3.3: scope-token = 1*( %x21 / %x23-5B / %x5D-7E )
_SCOPE_TOKEN = re.compile(r"[\x21\x23-\x5b\x5d-\x7e]+")
_STATES = ("signed_in", "needed", "expired")

# While set, the MCP connection sends no token and a 401 ends at once with the
# challenge: used to learn whether a server needs sign-in.
_probing: contextvars.ContextVar[bool] = contextvars.ContextVar("mcp_auth_probing", default=False)
# The token a request was already renewed or retried for in this task: a second
# refusal of it ends with "sign in again" instead of another renewal.
_retried: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "mcp_auth_retried", default=None
)
# One renewal at a time in this process, per event loop; a lock file
# (RENEW_LOCK, _renewal_turn) keeps other processes' renewals out, waited for without
# blocking the event loop, while the token file's own lock is held only for a save.
_renewing: weakref.WeakKeyDictionary = weakref.WeakKeyDictionary()
RENEW_LOCK = ".mcp-tokens.renew.lock"
# How long a renewal waits for another process's renewal: at most one token request.
RENEW_WAIT = REQUEST_SECONDS + 15
# Where the MCP server is, for the addresses a sign-in may contact (_allowed): "local"
# (on this computer), "private" (an address the user configured on a private network)
# or "public".
_reach: contextvars.ContextVar[str] = contextvars.ContextVar("mcp_auth_reach", default="public")


# ------------------------------------------------------------------ errors


class SignInNeeded(GearFifthError):
    """A server needs the user to sign in, or to sign in again; says how.

    ``reason`` is needed, expired, refused (a fresh token was refused), changed
    (the server names another authorization server) or scope (more access).
    """

    def __init__(
        self,
        name: str,
        url: str,
        reason: str,
        challenge: Challenge | None = None,
        detail: str = "",
    ):
        self.name, self.url, self.reason = name, url, reason
        self.challenge, self.detail = challenge, detail
        super().__init__("io", self.text(session=True), side_effect="none")

    def text(self, session: bool) -> str:
        """The message, for a session (which also has /mcp login) or a terminal."""
        subject = f"MCP server {self.name}"
        first = {
            "needed": f"{subject} needs you to sign in",
            "expired": f"Your sign-in to {subject} has expired",
            "refused": f"{subject} refused your sign-in",
            "changed": (
                f"{subject} now names another sign-in service ({self.detail}) than the one "
                "you signed in with; Gear Fifth sent your sign-in to neither"
            ),
            "scope": f"{subject} needs more access than you signed in for"
            + (f" ({self.detail})" if self.detail else ""),
        }[self.reason]
        again = "" if self.reason == "needed" else "again "
        command = f"gearfifth mcp login {self.name}"
        if session:
            return f"{first}; sign in {again}with /mcp login {self.name}, or with {command} in a terminal"
        return f"{first}; sign in {again}with: {command}"


class _Rejected(GearFifthError):
    """An authorization server answered a token request with an OAuth error."""

    def __init__(self, error: str, description: Any = None):
        self.error = error
        text = _shown(error, 80) + (f" ({_shown(description, 200)})" if description else "")
        super().__init__("io", f"the sign-in service refused it: {text}")


class _Refusal(GearFifthError):
    """Something about a sign-in that Gear Fifth refuses; ``reason`` says what."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__("io", f"Gear Fifth did not sign in: {reason}")


def _refused(text: str) -> GearFifthError:
    return _Refusal(text)


def _shown(value: Any, limit: int = 300) -> str:
    """Server text on one line, shortened, for a message; a token in it is hidden."""
    from .mcp import _server_text

    return redact_records(_server_text(value, limit))


def _name_of(label: str) -> str:
    """The server's name from a connection's label, "MCP server NAME"."""
    prefix = "MCP server "
    return label[len(prefix) :] if label.startswith(prefix) else "NAME"


def _now() -> float:
    """The time on the wall clock, which token lifetimes count in. Tests replace it."""
    return time.time()


def _duration(seconds: float) -> str:
    if seconds >= 60 and seconds % 60 == 0:
        count, unit = int(seconds // 60), "minute"
    else:
        count, unit = seconds, "second"
    return f"{count:g} {unit}{'' if count == 1 else 's'}"


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _hide(record: dict) -> None:
    for key in ("access_token", "refresh_token", "client_secret"):
        if record.get(key):
            hide_in_records(record[key])


# ------------------------------------------------------------------ addresses


def _port(parts) -> int | None:
    return parts.port or {"https": 443, "http": 80}.get(parts.scheme)


def _origin(parts) -> str:
    return f"{parts.scheme}://{parts.netloc}"


def _checked(value: Any, *, local: bool, what: str) -> str:
    """``value`` as an address Gear Fifth may contact for a sign-in, or a refusal.

    HTTPS only (OAuth 2.1 1.5); plain HTTP and loopback addresses only when the
    MCP server itself is on this computer (``local``), as for tests and local
    servers. No user name, password or fragment.
    """
    if (
        not isinstance(value, str)
        or not value
        or len(value) > 4096
        or not value.isprintable()
        or any(c.isspace() for c in value)
    ):
        raise _refused(f"{what} is not a valid address")
    try:
        parts = urlsplit(value)
        host = parts.hostname or ""
        parts.port
    except ValueError:
        raise _refused(f"{what} is not a valid address") from None
    if parts.username or parts.password or parts.fragment or not host:
        raise _refused(f"{what} ({_shown(value, 200)}) holds a user name, a fragment or no host")
    loopback = is_loopback(host)
    if parts.scheme == "https" and (local or not loopback):
        return value
    if parts.scheme == "http" and loopback and local:
        return value
    if loopback and parts.scheme in ("http", "https"):
        raise _refused(
            f"{what} ({_shown(value, 200)}) is on this computer, which only a server on this "
            "computer may name"
        )
    raise _refused(f"{what} ({_shown(value, 200)}) is not an HTTPS address")


def _checked_issuer(value: Any, *, local: bool) -> str:
    """An authorization server's issuer: an address without query (RFC 8414 2)."""
    issuer = _checked(value, local=local, what="the sign-in service's identifier")
    if urlsplit(issuer).query:
        raise _refused(f"the sign-in service's identifier ({_shown(issuer, 200)}) has a query")
    return issuer


def _covers(resource: str, url: str) -> bool:
    """Whether the resource a server claims is its own address or a parent of it.

    Same scheme, host and port; the path the same, or a parent at a ``/``.
    """
    try:
        claimed, actual = urlsplit(resource), urlsplit(url)
        same = (
            claimed.scheme.lower() == actual.scheme.lower()
            and (claimed.hostname or "") == (actual.hostname or "")
            and _port(claimed) == _port(actual)
        )
    except ValueError:
        return False
    if not same or claimed.query or claimed.fragment or claimed.username or claimed.password:
        return False
    base, path = claimed.path.rstrip("/"), actual.path.rstrip("/")
    return path == base or path.startswith(base + "/")


def _resource_candidates(url: str) -> list[str]:
    """The well-known protected-resource metadata addresses, in the MCP order."""
    parts = urlsplit(url)
    root = f"{_origin(parts)}/.well-known/oauth-protected-resource"
    path = parts.path if parts.path not in ("", "/") else ""
    return [root + path, root] if path else [root]


def _metadata_candidates(issuer: str) -> list[str]:
    """The authorization server metadata addresses, in the MCP order (RFC 8414 3.1, 5)."""
    parts = urlsplit(issuer)
    origin, path = _origin(parts), parts.path.rstrip("/")
    if path:
        return [
            f"{origin}/.well-known/oauth-authorization-server{path}",
            f"{origin}/.well-known/openid-configuration{path}",
            f"{origin}{path}/.well-known/openid-configuration",
        ]
    return [
        f"{origin}/.well-known/oauth-authorization-server",
        f"{origin}/.well-known/openid-configuration",
    ]


# ------------------------------------------------------------------ challenges


@dataclass
class Challenge:
    """What a Bearer challenge in WWW-Authenticate says (RFC 6750 3, RFC 9728 5.1)."""

    resource_metadata: str | None = None
    scope: str | None = None
    error: str | None = None


def parse_challenges(values: list[str]) -> list[tuple[str, dict[str, str]]]:
    """The challenges in WWW-Authenticate header values (RFC 9110 11.6.1).

    Each is a lower-case scheme and its parameters, with lower-case names; a
    parameter given twice keeps its first value; a token68 is left out.
    """
    text = ", ".join(values)
    result: list[tuple[str, dict[str, str]]] = []
    index, size = 0, len(text)
    token = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
    # A token68 ends its challenge; a parameter is a name, "=" and a value.
    token68 = re.compile(r"[A-Za-z0-9\-._~+/]+=*[ \t]*(?:,|$)")
    parameter = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+[ \t]*=[ \t]*[^=,\s]")

    def spaces(at: int) -> int:
        while at < size and text[at] in " \t":
            at += 1
        return at

    def value_at(at: int) -> tuple[str, int]:
        if at < size and text[at] == '"':
            at += 1
            chars = []
            while at < size and text[at] != '"':
                if text[at] == "\\" and at + 1 < size:
                    at += 1
                chars.append(text[at])
                at += 1
            return "".join(chars), at + 1
        match = token.match(text, at)
        return (match.group(), match.end()) if match else ("", at)

    while index < size:
        index = spaces(index)
        if index < size and text[index] == ",":
            index += 1
            continue
        match = token.match(text, index)
        if not match:
            index += 1
            continue
        scheme, index = match.group().lower(), match.end()
        params: dict[str, str] = {}
        result.append((scheme, params))
        index = spaces(index)
        whole = token68.match(text, index)
        if whole and not parameter.match(text, index):
            index = whole.end()
            continue
        while index < size:
            index = spaces(index)
            name = token.match(text, index)
            if not name:
                break
            after = spaces(name.end())
            if after >= size or text[after] != "=":
                break  # the next challenge's scheme
            value, index = value_at(spaces(after + 1))
            params.setdefault(name.group().lower(), value)
            index = spaces(index)
            if index < size and text[index] == ",":
                index += 1
            else:
                break
    return result


def bearer_challenge(values: list[str]) -> Challenge | None:
    """The first Bearer challenge in WWW-Authenticate values, or None."""
    for scheme, params in parse_challenges(values):
        if scheme == "bearer":
            return Challenge(
                params.get("resource_metadata"), params.get("scope"), params.get("error")
            )
    return None


# ------------------------------------------------------------------ HTTP


def _client(url: str) -> httpx.AsyncClient:
    """The HTTP client for one request to ``url``; never follows a redirect.

    Tests replace it to imitate servers at HTTPS addresses.
    """
    return httpx.AsyncClient(
        follow_redirects=False,
        timeout=httpx.Timeout(REQUEST_SECONDS, connect=10),
        **client_options(url),
    )


async def _http(
    method: str,
    url: str,
    *,
    what: str,
    headers: dict | None = None,
    content: bytes | None = None,
) -> tuple[int, bytes]:
    """One request; the status and at most MAX_BODY bytes of the body.

    Every address is checked first (_allowed): one that a remote server named must be
    a public internet address."""
    await _allowed(url, what)
    try:
        async with _client(url) as client:
            async with client.stream(method, url, headers=headers, content=content) as response:
                body = bytearray()
                async for chunk in response.aiter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_BODY:
                        raise GearFifthError("io", f"{what} sent more than 1 MiB")
                return response.status_code, bytes(body)
    except httpx.HTTPError as caught:
        reason = failure_hint(caught, url) or _shown(caught, 160) or type(caught).__name__
        raise GearFifthError(
            "io", f"Gear Fifth could not reach {what} at {_shown(url, 200)} ({reason})"
        ) from None


def _object(body: bytes, what: str) -> dict:
    try:
        value = json.loads(body.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        raise _refused(f"{what} is not a JSON object")
    return value


async def _get_json(url: str, what: str) -> tuple[int, dict | None]:
    status, body = await _http("GET", url, what=what, headers=_JSON)
    return status, (_object(body, what) if status == 200 else None)


# ------------------------------------------------------------------ addresses a server names


def _lookup(host: str, port: int):
    """The addresses ``host`` resolves to, as page reading looks them up. Tests replace it."""
    from .tools.web import lookup

    return lookup(host, port)


def _address_kind(address: str) -> str | None:
    """None for a public internet address, else its kind (tools.web.address_kind)."""
    from .tools.web import address_kind

    try:
        return address_kind(address)
    except ValueError:
        return "unrecognized"


async def _server_reach(url: str) -> str:
    """Where the MCP server at ``url`` is: "local", "private" or "public" (_reach)."""
    parts = urlsplit(url)
    host = parts.hostname or ""
    if is_loopback(host):
        return "local"
    try:
        addresses = await _lookup(host, _port(parts) or 443)
    except OSError:
        return "public"
    if any(_address_kind(address) not in (None, "loopback") for address in addresses):
        # The user set up a server on a private network: its sign-in may be there too.
        return "private"
    return "public"


@contextlib.asynccontextmanager
async def _reaching(url: str):
    """Within it, the addresses a sign-in for the server at ``url`` contacts are
    judged by where that server is (_allowed)."""
    marker = _reach.set(await _server_reach(url))
    try:
        yield
    finally:
        _reach.reset(marker)


async def _allowed(url: str, what: str) -> None:
    """Refuse an address that is not public, unless the MCP server itself is on this
    computer (any address) or on a private network the user configured (private
    addresses, not this computer's). The name is looked up as page reading looks it
    up (tools.web.lookup, address_kind): every address it resolves to must pass.

    MCP 2025-11-25, Security Best Practices, on requests a server makes the client
    send: clients SHOULD block private and reserved address ranges (RFC 9728 7.7).
    """
    reach = _reach.get()
    if reach == "local":
        return
    parts = urlsplit(url)
    host = parts.hostname or ""
    try:
        addresses = await _lookup(host, _port(parts) or 443)
    except OSError:
        raise GearFifthError(
            "io", f"Gear Fifth could not find {what} at {_shown(host, 200)}; check the address"
        ) from None
    for address in addresses:
        kind = _address_kind(address)
        if kind is None or (reach == "private" and kind != "loopback"):
            continue
        raise _refused(
            f"{what} ({_shown(url, 200)}) is at a {kind} address ({address}); a sign-in for a "
            "server that is not on this computer or on your private network goes only to "
            "public addresses"
        )


# ------------------------------------------------------------------ discovery


async def _resource_metadata(url: str, challenge: Challenge | None, local: bool) -> dict | None:
    """The server's protected-resource metadata, checked; None when it has none.

    The address in the challenge is used when there is one; otherwise the
    well-known addresses, the one at the path first (MCP, RFC 9728 3.1).
    """
    what = "the server's sign-in information (protected-resource metadata)"
    if challenge is not None and challenge.resource_metadata:
        address = _checked(challenge.resource_metadata, local=local, what="its resource_metadata")
        status, value = await _get_json(address, what)
        if value is None:
            raise _refused(f"{what} at {_shown(address, 200)} answered HTTP {status}")
        return _checked_resource(value, url, local)
    for address in _resource_candidates(url):
        status, value = await _get_json(address, what)
        if value is not None:
            return _checked_resource(value, url, local)
    return None


def _checked_resource(value: dict, url: str, local: bool) -> dict:
    """Protected-resource metadata that names this server and HTTPS issuers (RFC 9728 2, 3.3)."""
    resource = value.get("resource")
    if not isinstance(resource, str) or not _covers(resource, url):
        raise _refused(
            f"the server's sign-in information is for {_shown(resource, 200)}, not for "
            f"{_shown(url, 200)}"
        )
    _checked(resource, local=local, what="the resource it names")
    servers = value.get("authorization_servers")
    if not isinstance(servers, list) or not servers:
        raise _refused("the server's sign-in information names no sign-in service")
    issuers = [_checked_issuer(server, local=local) for server in servers]
    scopes = value.get("scopes_supported")
    if scopes is not None and (
        not isinstance(scopes, list) or not all(isinstance(scope, str) for scope in scopes)
    ):
        raise _refused("the server's scopes_supported is not a list of names")
    methods = value.get("bearer_methods_supported")
    if isinstance(methods, list) and "header" not in methods:
        raise _refused("the server does not take tokens in the Authorization header")
    return {"resource": resource, "authorization_servers": issuers, "scopes_supported": scopes}


async def _server_metadata(issuer: str, local: bool) -> dict:
    """The authorization server's metadata, checked (RFC 8414 3.3, OAuth 2.1 1.5, MCP PKCE)."""
    what = f"the sign-in service {_shown(issuer, 200)}"
    for address in _metadata_candidates(issuer):
        status, value = await _get_json(address, f"the metadata of {what}")
        if value is None:
            continue
        if value.get("issuer") != issuer:
            raise _refused(
                f"the metadata at {_shown(address, 200)} names the issuer "
                f"{_shown(value.get('issuer'), 200)}, not {_shown(issuer, 200)}"
            )
        return _checked_metadata(value, issuer, local)
    raise _refused(f"{what} publishes no metadata at {', '.join(_metadata_candidates(issuer))}")


def _checked_metadata(value: dict, issuer: str, local: bool) -> dict:
    checked = {"issuer": issuer}
    for key, needed in (
        ("authorization_endpoint", True),
        ("token_endpoint", True),
        ("registration_endpoint", False),
        ("revocation_endpoint", False),
    ):
        if value.get(key) is None and not needed:
            continue
        address = value.get(key)
        if address is None:
            raise _refused(f"the sign-in service's metadata has no {key}")
        checked[key] = _checked(address, local=local, what=f"its {key}")
    query = dict(parse_qsl(urlsplit(checked["authorization_endpoint"]).query))
    if set(query) & {"response_type", "client_id", "redirect_uri", "state", "code_challenge"}:
        raise _refused("its authorization_endpoint already holds sign-in parameters")
    # MCP Authorization Code Protection: no code_challenge_methods_supported, or no
    # S256 in it, means no PKCE that Gear Fifth may use: refuse to proceed.
    methods = value.get("code_challenge_methods_supported")
    if not isinstance(methods, list) or "S256" not in methods:
        raise _refused(
            "the sign-in service does not say that it supports PKCE with S256 "
            "(code_challenge_methods_supported), which the MCP specification requires"
        )
    responses = value.get("response_types_supported")
    if isinstance(responses, list) and "code" not in responses:
        raise _refused("the sign-in service does not offer the code response type")
    grants = value.get("grant_types_supported")
    if isinstance(grants, list) and "authorization_code" not in grants:
        raise _refused("the sign-in service does not offer the authorization code grant")
    checked["iss_supported"] = value.get("authorization_response_iss_parameter_supported") is True
    auth = value.get("token_endpoint_auth_methods_supported")
    checked["auth_methods"] = auth if isinstance(auth, list) else None
    scopes = value.get("scopes_supported")
    checked["scopes_supported"] = scopes if isinstance(scopes, list) else None
    return checked


def _scope(
    challenge: Challenge | None, resource: dict, metadata: dict, record: dict | None
) -> str | None:
    """The scope to ask for (MCP Scope Selection Strategy and Step-Up Authorization).

    The challenge's scope, else every scope in scopes_supported, joined with what
    an earlier sign-in asked for and what a server said it needs more of.
    """
    names: list[str] = []
    if challenge is not None and challenge.scope:
        names += challenge.scope.split()
    else:
        names += resource.get("scopes_supported") or []
    for key in ("requested_scope", "wanted_scope"):
        names += ((record or {}).get(key) or "").split()
    names = list(dict.fromkeys(names))
    if names and "offline_access" in (metadata.get("scopes_supported") or []):
        # MCP Refresh Tokens: clients MAY ask for offline_access when the
        # authorization server lists it.
        names = list(dict.fromkeys([*names, "offline_access"]))
    for name in names:
        if not _SCOPE_TOKEN.fullmatch(name):
            raise _refused(f"the scope {_shown(name, 80)} holds characters a scope cannot hold")
    return " ".join(names) or None


# ------------------------------------------------------------------ the client


async def _client_for(
    server: dict, metadata: dict, redirect_uri: str, scope: str | None, local: bool, name: str
) -> dict:
    """Who Gear Fifth is to this authorization server, in the MCP order of preference.

    1. ``oauth_client_id`` the user set; 2. Client ID metadata documents are not
    used (see the module's description); 3. dynamic registration (RFC 7591 3);
    4. tell the user how to get a client identifier.
    """
    configured = server.get("oauth_client_id")
    if configured:
        return {
            "client_id": configured,
            "auth_method": "none",
            "client_source": "configured",
        }
    endpoint = metadata.get("registration_endpoint")
    if not endpoint:
        raise GearFifthError(
            "io",
            f"The sign-in service of MCP server {name} ({metadata['issuer']}) does not register "
            "apps by itself. Register an app with it whose redirect address is "
            f"http://127.0.0.1{CALLBACK_PATH}, put its client ID in your settings as "
            f'oauth_client_id = "..." under [mcp_servers.{name}] in ~/.gearfifth/config.toml, '
            f"then run gearfifth mcp login {name} again",
        )
    methods = metadata.get("auth_methods")
    if methods is None or "none" in methods:
        wanted = "none"
    elif "client_secret_basic" in methods:
        wanted = "client_secret_basic"
    elif "client_secret_post" in methods:
        wanted = "client_secret_post"
    else:
        raise _refused("the sign-in service accepts no way of signing in that Gear Fifth offers")
    body = {
        "client_name": CLIENT_NAME,
        "redirect_uris": [redirect_uri],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": wanted,
        # MCP 2026-07-28 Client Registration: a command-line tool is a native app.
        "application_type": "native",
    }
    if scope:
        body["scope"] = scope
    what = "the sign-in service's registration"
    status, data = await _http(
        "POST",
        endpoint,
        what=what,
        headers={**_JSON, "Content-Type": "application/json"},
        content=json.dumps(body).encode(),
    )
    value = _object(data, what) if status in (200, 201) else None
    if value is None:
        try:
            error = _object(data, what)
        except GearFifthError:
            error = {}
        said = error.get("error_description") or error.get("error")
        raise _refused(
            f"the sign-in service did not register Gear Fifth (HTTP {status}"
            + (f": {_shown(said, 200)}" if said else "")
            + ")"
        )
    client_id, secret = value.get("client_id"), value.get("client_secret")
    method = value.get("token_endpoint_auth_method") or (
        "client_secret_basic" if secret else "none"
    )
    uris = value.get("redirect_uris")
    if (
        not isinstance(client_id, str)
        or not client_id
        or not header_text(client_id)
        or len(client_id) > 2048
        or secret is not None
        and (not isinstance(secret, str) or not header_text(secret) or len(secret) > 2048)
        or method not in ("none", "client_secret_basic", "client_secret_post")
        or method != "none"
        and not secret
        or isinstance(uris, list)
        and redirect_uri not in uris
    ):
        raise _refused("the sign-in service's registration answer cannot be used")
    client = {"client_id": client_id, "auth_method": method, "client_source": "registered"}
    if secret:
        client["client_secret"] = secret
        hide_in_records(secret)
    return client


async def _token_request(record: dict, form: dict, what: str, resource: str) -> dict:
    """A token request with the client's authentication; the checked reply (OAuth 2.1 3.2)."""
    form = dict(form)
    headers = {**_JSON, "Content-Type": "application/x-www-form-urlencoded"}
    if record["auth_method"] == "client_secret_basic":
        pair = f"{quote_plus(record['client_id'])}:{quote_plus(record['client_secret'])}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    else:
        form["client_id"] = record["client_id"]
        if record["auth_method"] == "client_secret_post":
            form["client_secret"] = record["client_secret"]
    status, body = await _http(
        "POST",
        record["token_endpoint"],
        what=what,
        headers=headers,
        content=urlencode(form).encode(),
    )
    if status != 200:
        try:
            error = _object(body, what)
        except GearFifthError:
            error = {}
        if isinstance(error.get("error"), str):
            raise _Rejected(error["error"], error.get("error_description"))
        raise GearFifthError("io", f"{what} answered HTTP {status}")
    return _token_reply(_object(body, what), resource)


def _token_reply(value: dict, resource: str) -> dict:
    """The tokens of a token reply, checked (OAuth 2.1 3.2.3, RFC 6750)."""
    access, refresh = value.get("access_token"), value.get("refresh_token")
    kind, lifetime, scope = value.get("token_type"), value.get("expires_in"), value.get("scope")
    if isinstance(lifetime, str) and lifetime.isdigit():
        lifetime = int(lifetime)

    def usable(token: Any) -> bool:
        return (
            isinstance(token, str)
            and bool(token)
            and len(token.encode()) <= MAX_TOKEN_BYTES
            and header_text(token)
        )

    if (
        not usable(access)
        or not isinstance(kind, str)
        or kind.lower() != "bearer"
        or refresh is not None
        and not usable(refresh)
        or lifetime is not None
        and (isinstance(lifetime, bool) or not isinstance(lifetime, (int, float)) or lifetime < 0)
        or scope is not None
        and not isinstance(scope, str)
    ):
        raise _refused("the sign-in service's token reply cannot be used")
    # Access tokens are opaque to the client (OAuth 2.1 1.4); the one thing a client
    # can check is a resource the reply names, as some servers add.
    named = value.get("resource")
    if named is not None:
        listed = named if isinstance(named, list) else [named]
        if resource not in listed:
            raise _refused(
                f"the sign-in service issued a token for {_shown(named, 200)}, not for "
                f"{_shown(resource, 200)}"
            )
    hide_in_records(access)
    if refresh:
        hide_in_records(refresh)
    now = _now()
    tokens = {"access_token": access, "obtained_at": now}
    tokens["expires_at"] = now + lifetime if lifetime is not None else None
    if refresh:
        tokens["refresh_token"] = refresh
    if scope:
        tokens["scope"] = scope
    return tokens


# ------------------------------------------------------------------ the file


def tokens_path(home: Path | None = None) -> Path:
    """Where the sign-ins are kept; nothing is read or created."""
    return Path(credentials.default_home() if home is None else home) / ".gearfifth" / FILE_NAME


_AGAIN = "then sign in again with: gearfifth mcp login NAME"


def _file_refused(path: Path, reason: str, fix: str) -> GearFifthError:
    return GearFifthError(
        "io", f"{path} {reason}, so Gear Fifth does not read or change it; {fix}, {_AGAIN}"
    )


def _private_file(fd: int, path: Path, info: os.stat_result, folder: int) -> None:
    """Remove others' access to the file and say so once; say it when that fails."""
    done, left = credentials._tighten(fd, info, 0o600)
    if done and left is None:
        credentials._notice(
            f"{path}, which holds your MCP sign-ins, could be read by other users of this "
            f"computer; Gear Fifth made it private to you ({' and '.join(done)})",
            folder,
        )
    elif left is not None:
        credentials._notice(
            f"{path}, which holds your MCP sign-ins, can be read by other users of this "
            f"computer: Gear Fifth could not make it private, because {left}; sign out with "
            "gearfifth mcp logout NAME and keep the home folder on a disk that keeps file "
            "permissions",
            folder,
        )


def _read(folder: int, path: Path) -> dict:
    """The sign-ins by server address; {} when there is no file. Refuses unsafe files."""
    try:
        fd = os.open(
            FILE_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=folder
        )
    except FileNotFoundError:
        return {}
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise _file_refused(path, "is a symbolic link", "remove the link") from None
        raise GearFifthError("io", f"cannot use the MCP sign-ins in {path}: {error.strerror}")
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise _file_refused(path, "is not a regular file", "remove it")
        if info.st_uid != os.getuid():
            raise _file_refused(path, "belongs to another user", "remove it")
        if info.st_nlink != 1:
            raise _file_refused(path, "has a second name (a hard link)", "delete both")
        _private_file(fd, path, info, folder)
        raw = bytearray()
        while len(raw) <= MAX_FILE_BYTES:
            chunk = os.read(fd, 64 * 1024)
            if not chunk:
                break
            raw.extend(chunk)
    except OSError as error:
        raise GearFifthError(
            "io", f"cannot use the MCP sign-ins in {path}: {error.strerror}"
        ) from None
    finally:
        os.close(fd)
    damaged = GearFifthError(
        "io", f"{path} is not a valid file of MCP sign-ins; delete it, {_AGAIN}"
    )
    try:
        value = json.loads(raw.decode("utf-8")) if len(raw) <= MAX_FILE_BYTES else None
    except (UnicodeError, ValueError, RecursionError):
        raise damaged from None
    if not isinstance(value, dict) or value.get("version") != 1:
        raise damaged
    servers = value.get("servers")
    if not isinstance(servers, dict) or not all(
        isinstance(url, str) and _valid_record(record) for url, record in servers.items()
    ):
        raise damaged
    for record in servers.values():
        _hide(record)
    return servers


def _valid_record(record: Any) -> bool:
    if not isinstance(record, dict) or record.get("state") not in _STATES:
        return False
    for key in ("access_token", "refresh_token", "client_secret"):
        if key in record and not (isinstance(record[key], str) and header_text(record[key])):
            return False
    texts = (
        "resource",
        "issuer",
        "token_endpoint",
        "revocation_endpoint",
        "client_id",
        "auth_method",
        "client_source",
        "scope",
        "requested_scope",
        "wanted_scope",
    )
    if any(key in record and not isinstance(record[key], str) for key in texts):
        return False
    numbers = ("expires_at", "obtained_at")
    if any(
        record.get(key) is not None
        and (isinstance(record[key], bool) or not isinstance(record[key], (int, float)))
        for key in numbers
    ):
        return False
    if record["state"] == "signed_in":
        needed = ("resource", "issuer", "token_endpoint", "client_id", "auth_method")
        return all(record.get(key) for key in (*needed, "access_token"))
    return True


def _remove_leftovers(folder: int) -> None:
    """Remove the temporary files of saves that stopped before their rename (lock held)."""
    try:
        names = os.listdir(folder)
    except OSError:
        return
    for name in names:
        if name.startswith(f".{FILE_NAME}.") and name.endswith(".tmp"):
            try:
                os.unlink(name, dir_fd=folder)
            except OSError:
                pass


def _write(folder: int, servers: dict, path: Path) -> None:
    """Replace the file: a private temporary file, then one rename; removed when empty."""
    if not servers:
        try:
            os.unlink(FILE_NAME, dir_fd=folder)
        except FileNotFoundError:
            return
        os.fsync(folder)
        return
    data = (
        json.dumps({"version": 1, "servers": servers}, indent=2, sort_keys=True) + "\n"
    ).encode()
    temporary = f".{FILE_NAME}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    fd = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
        0o600,
        dir_fd=folder,
    )
    try:
        try:
            os.fchmod(fd, 0o600)
            # Before any token is written, an inherited access-control list goes.
            left = credentials._tighten(fd, os.fstat(fd), 0o600)[1]
            view = memoryview(data)
            while view:
                view = view[os.write(fd, view) :]
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, FILE_NAME, src_dir_fd=folder, dst_dir_fd=folder)
    except BaseException:
        try:
            os.unlink(temporary, dir_fd=folder)
        except OSError:
            pass
        raise
    os.fsync(folder)
    if left is not None:
        credentials._notice(
            f"{path}, which holds your MCP sign-ins, can be read by other users of this "
            f"computer: Gear Fifth could not make it private, because {left}",
            folder,
        )


def _load(home: Path | None = None) -> dict:
    """Every sign-in by server address, read without the lock (saves are one rename)."""
    path = tokens_path(home)
    folder = credentials._open_folder(path, create=False)
    if folder is None:
        return {}
    try:
        return _read(folder, path)
    finally:
        os.close(folder)


def hide_sign_ins(home: Path | None = None) -> None:
    """Keep the tokens and client secrets of every sign-in out of the records this
    process writes, also of servers it does not use: reading the file registers them
    (_hide), and a command could still print it."""
    try:
        _load(home)
    except GearFifthError:
        pass  # A file that cannot be read gives this process no token.


def _update(home: Path | None, change: Callable[[dict], Any]) -> Any:
    """Read, change and save the sign-ins with the state folder's lock held."""
    path = tokens_path(home)
    folder = credentials._open_folder(path, create=True)
    try:
        credentials._lock(folder, path)
        _remove_leftovers(folder)
        servers = _read(folder, path)
        result = change(servers)
        _write(folder, servers, path)
        return result
    except OSError as error:
        raise GearFifthError(
            "io", f"cannot save the MCP sign-ins in {path}: {error.strerror}"
        ) from None
    finally:
        os.close(folder)


def status(url: str, home: Path | None = None) -> str | None:
    """ "signed in", "sign-in needed", "sign-in expired", or None when nothing is known.

    A file of sign-ins that cannot be used is refused with its reason.
    """
    record = _load(home).get(url)
    if record is None:
        return None
    if record["state"] == "needed":
        return "sign-in needed"
    if record["state"] == "expired" or (
        record.get("expires_at") is not None
        and record["expires_at"] <= _now()
        and not record.get("refresh_token")
    ):
        return "sign-in expired"
    return "signed in"


def remember_needed(url: str, home: Path | None = None) -> None:
    """Note that a server asked for sign-in, for ``gearfifth mcp list``; holds no secret."""

    def change(servers: dict) -> None:
        servers.setdefault(url, {"state": "needed"})

    _update(home, change)


# ------------------------------------------------------------------ using tokens


def _expiring(record: dict) -> bool:
    expires = record.get("expires_at")
    if expires is None:
        return False
    lifetime = expires - (record.get("obtained_at") or expires)
    early = min(RENEW_EARLY_SECONDS, max(lifetime, 0) / 2)
    return _now() >= expires - early


def _renew_lock() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _renewing.get(loop)
    if lock is None:
        lock = _renewing[loop] = asyncio.Lock()
    return lock


@contextlib.asynccontextmanager
async def _renewal_turn(home: Path | None, name: str, url: str):
    """Hold the renewal lock file next to the tokens, waiting for another process's
    renewal without blocking the event loop (at most RENEW_WAIT seconds)."""
    path = tokens_path(home)
    folder = credentials._open_folder(path, create=False)
    if folder is None:
        raise SignInNeeded(name, url, "needed")
    try:
        fd = os.open(
            RENEW_LOCK, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=folder
        )
    except OSError as error:
        os.close(folder)
        raise GearFifthError(
            "io", f"cannot renew your MCP sign-ins in {path.parent}: {error.strerror}"
        ) from None
    os.close(folder)
    try:
        deadline = time.monotonic() + RENEW_WAIT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise GearFifthError(
                        "busy",
                        f"Another Gear Fifth has been renewing your sign-in to MCP server {name} "
                        f"for {RENEW_WAIT} s; try again",
                    ) from None
                await asyncio.sleep(0.05)
        yield
    finally:
        os.close(fd)


async def _renewed(url: str, seen: str, name: str, home: Path | None = None) -> dict:
    """A fresh access token for ``url``, renewed once with the refresh token.

    ``seen`` is the access token that is no longer good; when another Gear Fifth
    renewed it meanwhile, its new token is used instead. One renewal runs at a time,
    in this process and across processes (_renewal_turn), so that a rotated refresh
    token is used once (OAuth 2.1 4.3.1); the token file's own lock is taken only to
    save, never while the sign-in service is asked, so no process waits on another's
    network request with its event loop blocked.
    """
    async with _renew_lock(), _renewal_turn(home, name, url):
        path = tokens_path(home)
        try:
            record = _load(home).get(url)
        except OSError as error:
            raise GearFifthError(
                "io", f"cannot use the MCP sign-ins in {path}: {error.strerror}"
            ) from None
        if record is None or record["state"] != "signed_in":
            raise SignInNeeded(name, url, "expired" if record else "needed")
        if record["access_token"] != seen and not _expiring(record):
            return record
        used = record.get("refresh_token")

        def save(change: Callable[[dict | None], dict | None]) -> dict | None:
            def apply(servers: dict) -> dict | None:
                current = servers.get(url)
                if current is None or current.get("refresh_token") != used:
                    # Signed out or renewed elsewhere meanwhile: that stands.
                    return current
                updated = change(current)
                servers[url] = updated
                return updated

            try:
                return _update(home, apply)
            except OSError as error:
                raise GearFifthError(
                    "io", f"cannot save the MCP sign-ins in {path}: {error.strerror}"
                ) from None

        if not used:
            save(_expired)
            raise SignInNeeded(name, url, "expired")
        form = {
            "grant_type": "refresh_token",
            "refresh_token": used,
            "resource": record["resource"],
        }
        try:
            async with _reaching(url):
                tokens = await _token_request(
                    record, form, "the sign-in service's token address", record["resource"]
                )
        except _Rejected:
            kept = await asyncio.to_thread(save, _expired)
            if (
                kept is not None
                and kept.get("state") == "signed_in"
                and kept.get("access_token") not in (None, seen)
            ):
                return kept  # renewed by another Gear Fifth with the rotated token
            raise SignInNeeded(name, url, "expired") from None
        except GearFifthError as error:
            raise GearFifthError(
                "io",
                f"Gear Fifth could not renew your sign-in to MCP server {name} "
                f"({getattr(error, 'reason', error.message)}); try again, or sign in again "
                f"with gearfifth mcp login {name}",
            ) from None
        # A new refresh token replaces the old one (OAuth 2.1 4.3.2); without one,
        # the old one stays.

        def renewed(current: dict) -> dict:
            result = {**current, **tokens}
            if "refresh_token" not in tokens:
                result["refresh_token"] = used
            if "scope" not in tokens and current.get("scope"):
                result["scope"] = current["scope"]
            return result

        saved = await asyncio.to_thread(save, renewed)
        if saved is None or saved.get("state") != "signed_in":
            raise SignInNeeded(name, url, "needed")
        return saved


def _expired(record: dict) -> dict:
    """The record without its tokens; what is needed to sign in again stays."""
    kept = {
        key: value for key, value in record.items() if key not in ("access_token", "refresh_token")
    }
    return {**kept, "state": "expired"}


async def authorization(url: str, label: str = "", held: set[str] | None = None) -> dict[str, str]:
    """The Authorization header for a request to exactly ``url``, or {}.

    Called where an MCP connection builds its request headers. A token close to
    its expiry is renewed first; one that cannot be renewed ends with the
    command that signs in again. The access and refresh tokens are added to
    ``held``, the connection's set of values no text from the server may show.
    """
    if _probing.get():
        return {}
    try:
        record = _load().get(url)
    except GearFifthError as error:
        # The refusal of the server, if it needs a sign-in, says this again.
        credentials._notice(f"Gear Fifth did not use your MCP sign-ins: {error.message}")
        return {}
    if record is None or record["state"] != "signed_in":
        return {}
    if _expiring(record):
        record = await _renewed(url, record["access_token"], _name_of(label))
        # A token renewed for this request that is refused ends the sign-in.
        _retried.set(_digest(record["access_token"]))
    if held is not None:
        held.update(record[key] for key in ("access_token", "refresh_token") if record.get(key))
    return {"Authorization": "Bearer " + record["access_token"]}


async def after_refusal(connection: Any, response: httpx.Response) -> bool:
    """Look at an HTTP 401 or 403 answer to an MCP request; True to send it once more.

    Called where an MCP connection examines a refused request, for a server
    without a fixed token. A 401 to a token is answered with one renewal (or
    with the token another Gear Fifth saved meanwhile) and a retry; any other
    401 to a server that asks for Bearer tokens ends with the command that signs
    in. A 403 with insufficient_scope ends with the command that asks for more
    access. False leaves the answer to the connection's own message.
    """
    url, label = connection.config["url"], connection.label
    name = _name_of(label)
    challenge = bearer_challenge(response.headers.get_list("www-authenticate"))
    if response.status_code == 403:
        if challenge is None or challenge.error != "insufficient_scope" or _probing.get():
            return False
        record = _load().get(url)
        if record is None or record["state"] != "signed_in":
            return False
        wanted = " ".join(dict.fromkeys((challenge.scope or "").split()))

        def keep(servers: dict) -> None:
            if url in servers:
                servers[url]["wanted_scope"] = wanted

        if wanted:
            _update(None, keep)
        raise SignInNeeded(name, url, "scope", challenge, wanted)
    if response.status_code != 401:
        return False
    if _probing.get():
        # Any 401 to a request without a token asks for sign-in; the sign-in then
        # says when the server does not tell how.
        raise SignInNeeded(name, url, "needed", challenge)
    sent = response.request.headers.get("authorization", "")
    sent = sent[7:] if sent[:7].lower() == "bearer " else None
    record = _load().get(url)
    if record is None or record["state"] != "signed_in":
        if record is None and challenge is None:
            return False
        reason = "expired" if record is not None and record["state"] == "expired" else "needed"
        raise SignInNeeded(name, url, reason, challenge)
    current = record["access_token"]
    if sent is not None and _retried.get() == _digest(sent):
        raise SignInNeeded(name, url, "refused", challenge)
    if sent != current:
        # Signed in, or renewed by another Gear Fifth, after this request was built.
        if _retried.get() == _digest(current):
            raise SignInNeeded(name, url, "refused", challenge)
        _retried.set(_digest(current))
        return True
    await _same_service(url, record, challenge, name)
    renewed = await _renewed(url, sent, name)
    _retried.set(_digest(renewed["access_token"]))
    return True


async def _same_service(url: str, record: dict, challenge: Challenge | None, name: str) -> None:
    """Refuse to go on when the server now names another authorization server.

    Tokens and refresh tokens only ever go to the server they came from; this
    says so instead of renewing, and the user decides whether to sign in anew.
    """
    local = is_loopback(urlsplit(url).hostname or "")
    try:
        async with _reaching(url):
            resource = await _resource_metadata(url, challenge, local)
    except GearFifthError:
        return
    if resource is not None and record["issuer"] not in resource["authorization_servers"]:
        raise SignInNeeded(name, url, "changed", challenge, resource["authorization_servers"][0])


# ------------------------------------------------------------------ the listener


@dataclass
class _Answer:
    params: dict[str, str]
    writer: asyncio.StreamWriter | None


def _same_state(params: dict[str, str], state: str) -> bool:
    """Whether an answer carries this sign-in's state (never an empty one)."""
    return bool(state) and secrets.compare_digest(params.get("state", "").encode(), state.encode())


def _single(query: str) -> dict[str, str] | None:
    """The parameters of a query, or None when one is given twice."""
    pairs = parse_qsl(query, keep_blank_values=True)
    params = dict(pairs)
    return params if len(params) == len(pairs) else None


async def _page(writer: asyncio.StreamWriter, status: str, title: str, text: str) -> None:
    body = (
        '<!doctype html><html><head><meta charset="utf-8">'
        f"<title>{html.escape(title)}</title></head>"
        '<body style="font-family: system-ui, sans-serif; max-width: 36em; margin: 4em auto">'
        f"<h1>{html.escape(title)}</h1><p>{html.escape(text)}</p></body></html>"
    ).encode()
    head = (
        f"HTTP/1.1 {status}\r\n"
        "Content-Type: text/html; charset=utf-8\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Cache-Control: no-store\r\n"
        "Referrer-Policy: no-referrer\r\n"
        "X-Content-Type-Options: nosniff\r\n"
        "Content-Security-Policy: default-src 'none'; style-src 'unsafe-inline'\r\n"
        "Connection: close\r\n\r\n"
    ).encode()
    try:
        writer.write(head + body)
        await writer.drain()
    except (ConnectionError, RuntimeError):
        pass


class _Listener:
    """The loopback address the browser is sent back to (RFC 8252 7.3, 8.3).

    It listens on the loopback interface only, on a port the system picks, and
    takes one answer: a GET of the callback path at its own Host with this
    sign-in's state. Other paths get 404 and do not count; an answer with
    another state is refused and the wait goes on; once there is an answer,
    later requests are refused. ``close`` stops it.
    """

    def __init__(self, name: str, ignored: Callable[[], None]):
        self.name, self.ignored = name, ignored
        self.server: asyncio.AbstractServer | None = None
        self.authority = self.redirect_uri = ""
        self.state = ""
        self.answer: asyncio.Future | None = None
        self.writers: set[asyncio.StreamWriter] = set()

    async def open(self) -> None:
        self.answer = asyncio.get_running_loop().create_future()
        failure = None
        for host, shown in (("127.0.0.1", "127.0.0.1"), ("::1", "[::1]")):
            try:
                self.server = await asyncio.start_server(
                    self._serve, host, 0, limit=MAX_REQUEST_BYTES
                )
            except OSError as error:
                failure = error
                continue
            port = self.server.sockets[0].getsockname()[1]
            self.authority = f"{shown}:{port}"
            self.redirect_uri = f"http://{self.authority}{CALLBACK_PATH}"
            return
        raise GearFifthError(
            "io",
            "Gear Fifth could not listen on this computer's loopback address for the "
            f"browser's answer ({failure.strerror if failure else 'no address'})",
        )

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self.writers.add(writer)
        kept = False
        try:
            try:
                async with asyncio.timeout(LISTENER_READ_SECONDS):
                    head = await reader.readuntil(b"\r\n\r\n")
            except (asyncio.IncompleteReadError, asyncio.LimitOverrunError, TimeoutError):
                return
            except (ConnectionError, ValueError):
                return
            lines = head.decode("latin-1").split("\r\n")
            parts = lines[0].split(" ")
            headers: dict[str, str] = {}
            for line in lines[1:]:
                key, colon, value = line.partition(":")
                if colon:
                    headers.setdefault(key.strip().lower(), value.strip())
            if len(parts) != 3 or parts[0] != "GET" or headers.get("host") != self.authority:
                await _page(writer, "400 Bad Request", "Not found", "Nothing here.")
                return
            path, _, query = parts[1].partition("?")
            if path != CALLBACK_PATH:
                await _page(writer, "404 Not Found", "Not found", "Nothing here.")
                return
            if self.answer is None or self.answer.done():
                await _page(
                    writer,
                    "409 Conflict",
                    "Already answered",
                    "Gear Fifth already has the answer to this sign-in. Return to the terminal.",
                )
                return
            params = _single(query)
            if params is None or not _same_state(params, self.state):
                await _page(
                    writer,
                    "400 Bad Request",
                    "Not this sign-in",
                    "Gear Fifth is not waiting for this answer. Return to the terminal.",
                )
                self.ignored()
                return
            kept = True
            self.answer.set_result(_Answer(params, writer))
        finally:
            if not kept:
                self.writers.discard(writer)
                writer.close()

    async def finish(self, answer: _Answer, signed_in: bool) -> None:
        """Tell the browser how the sign-in ended, and close its connection."""
        if answer.writer is None:
            return
        if signed_in:
            title = f"Signed in to {self.name}"
            text = (
                f"Gear Fifth is signed in to {self.name}. You can close this page and return "
                "to the terminal."
            )
        else:
            title, text = "Sign-in did not finish", "Return to the terminal to see why."
        await _page(answer.writer, "200 OK", title, text)
        self.writers.discard(answer.writer)
        answer.writer.close()

    async def close(self) -> None:
        if self.server is None:
            return
        self.server.close()
        for writer in list(self.writers):
            writer.close()
        self.writers.clear()
        try:
            await asyncio.wait_for(self.server.wait_closed(), 2)
        except (TimeoutError, asyncio.TimeoutError):
            pass
        self.server = None


def _pasted(line: str, listener: _Listener) -> dict[str, str] | None:
    """The answer in an address the user pasted, or None when it is not one."""
    text = line.strip()
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if (
        parts.scheme != "http"
        or parts.netloc != listener.authority
        or parts.path != CALLBACK_PATH
        or parts.fragment
    ):
        return None
    return _single(parts.query)


# ------------------------------------------------------------------ the browser


def open_browser(url: str) -> bool:
    """Open ``url`` in the user's browser; False when there is none to open here.

    Off macOS, a browser opens only in a graphical session (or with BROWSER set),
    so that a terminal browser never takes over the terminal. Tests replace it.
    """
    if sys.platform != "darwin" and not any(
        os.environ.get(name) for name in ("DISPLAY", "WAYLAND_DISPLAY", "BROWSER")
    ):
        return False
    import webbrowser

    try:
        return bool(webbrowser.open(url, new=2))
    except Exception:
        return False


def _openable(url: str) -> bool:
    """Whether the browser would open a web page: http(s), one printable line."""
    parts = urlsplit(url)
    return (
        parts.scheme in ("http", "https")
        and bool(parts.hostname)
        and url.isprintable()
        and not any(c.isspace() for c in url)
    )


# ------------------------------------------------------------------ signing in


async def probe(name: str, server: dict, workspace: Path | None = None, seconds: float = 30):
    """Whether ``server`` asks for sign-in: its challenge, or None when it answered.

    It sends what a session sends first (initialize), without any token.
    """
    from .mcp import _Connection

    connection = _Connection(dict(server), {}, None, workspace or Path.cwd(), name)
    marker = _probing.set(True)
    try:
        await asyncio.wait_for(connection.start(), seconds)
    except SignInNeeded as needed:
        return needed.challenge or Challenge()
    except (TimeoutError, asyncio.TimeoutError):
        raise GearFifthError(
            "timeout", f"MCP server {name} did not answer within {seconds:g} s"
        ) from None
    finally:
        # Closed while still probing, so that ending its session sends no token either.
        await connection.close()
        _probing.reset(marker)
    return None


def check_settings(config: dict) -> None:
    """Check a server's ``oauth_client_id``, the client ID the user registered."""
    value = config.get("oauth_client_id")
    if value is None:
        return
    if not isinstance(value, str) or not value or len(value) > 2048 or not header_text(value):
        raise GearFifthError(
            "invalid_arguments", "MCP oauth_client_id must be a client ID in printable text"
        )
    if not config.get("url") or config.get("bearer_token_env"):
        raise GearFifthError(
            "invalid_arguments",
            "MCP oauth_client_id is for a server at an address without bearer_token_env",
        )


def _check_server(name: str, server: dict) -> str:
    if not server.get("url"):
        raise GearFifthError(
            "invalid_arguments",
            f"MCP server {name} is a program Gear Fifth starts; sign-in is for servers at an "
            "address. A program receives its credentials through the variables named with --env",
        )
    if server.get("bearer_token_env"):
        raise GearFifthError(
            "invalid_arguments",
            f"MCP server {name} uses the token in {server['bearer_token_env']}; to sign in "
            "instead, remove bearer_token_env from its settings",
        )
    return server["url"]


class _WrongTarget(GearFifthError):
    """The sign-in service refused the resource asked for (RFC 8707 2: invalid_target)."""


async def sign_in(
    name: str,
    server: dict,
    *,
    say: Callable[[str], None] = print,
    opener: Callable[[str], bool] | None = None,
    pasted: Callable[[], Awaitable[str | None]] | None = None,
    ask: Callable[[str], Awaitable[bool]] | None = None,
    cancel: asyncio.Event | None = None,
    seconds: float = SIGN_IN_SECONDS,
    home: Path | None = None,
    workspace: Path | None = None,
    session: bool = False,
) -> bool:
    """Sign in to ``server`` in the browser and save the tokens; True when signed in.

    False when the server answered without asking for sign-in and publishes no
    sign-in information. ``pasted`` reads a line the user pastes: the address the
    browser was sent back to, for a browser on another computer. ``ask`` asks the
    user a yes-or-no question (True for yes); without it such a question is a no.

    The token is asked for the narrowest resource, the server's own address (MCP
    2025-11-25, Authorization, Resource Parameter Implementation: the resource
    "MUST identify the MCP server" and clients "SHOULD provide the most specific
    URI"), also when its metadata names a parent address on the same origin. Only
    when the sign-in service refuses that address (invalid_target, RFC 8707 2) is
    the user asked, once, whether to sign in for the broader one.
    """
    url = _check_server(name, server)
    async with _reaching(url):
        return await _sign_in(
            name, server, url, say, opener, pasted, ask, cancel, seconds, home, workspace, session
        )


async def _sign_in(
    name, server, url, say, opener, pasted, ask, cancel, seconds, home, workspace, session
) -> bool:
    opener = open_browser if opener is None else opener
    local = is_loopback(urlsplit(url).hostname or "")
    challenge = await probe(name, server, workspace, server.get("timeout_ms", 30_000) / 1000)
    resource = await _resource_metadata(url, challenge, local)
    if resource is None:
        if challenge is None:
            say(f"MCP server {name} answers without asking for sign-in; it needs none.")
            return False
        raise _refused(
            f"MCP server {name} asks for sign-in but does not say how: it publishes no "
            "protected-resource metadata. If it takes a token instead, set the token in a "
            "variable and name it as its bearer_token_env"
        )
    issuer = resource["authorization_servers"][0]
    try:
        earlier = _load(home).get(url)
    except GearFifthError:
        earlier = None
    if earlier is not None and earlier.get("issuer") and earlier["issuer"] != issuer:
        # MCP 2026-07-28 Authorization Server Binding: a client identifier belongs
        # to the server that issued it.
        if earlier.get("client_source") == "configured" and server.get("oauth_client_id"):
            raise _refused(
                f"MCP server {name} now signs in with {issuer}, not with {earlier['issuer']}, "
                "for which its oauth_client_id was used. Register an app with the new service "
                f"and set its client ID, or sign out first with gearfifth mcp logout {name}"
            )
        say(
            f"MCP server {name} now signs in with {issuer}; it signed in with {earlier['issuer']} before."
        )
    metadata = await _server_metadata(issuer, local)
    scope = _scope(challenge, resource, metadata, earlier)
    listener = _Listener(
        name, lambda: say("Ignored an answer that does not belong to this sign-in.")
    )
    # The state exists before the listener does, so no answer can come before it.
    listener.state = secrets.token_urlsafe(32)
    await listener.open()
    answer = None
    # The server's own address first; the broader one its metadata names only after
    # the sign-in service refused the first and the user said yes.
    targets = [url] + ([resource["resource"]] if resource["resource"] != url else [])
    try:
        client = await _client_for(server, metadata, listener.redirect_uri, scope, local, name)
        for attempt, target in enumerate(targets):
            if attempt:
                listener.state = secrets.token_urlsafe(32)
                listener.answer = asyncio.get_running_loop().create_future()
            verifier = secrets.token_urlsafe(48)
            params = {
                "response_type": "code",
                "client_id": client["client_id"],
                "redirect_uri": listener.redirect_uri,
                "code_challenge": base64.urlsafe_b64encode(
                    hashlib.sha256(verifier.encode()).digest()
                )
                .rstrip(b"=")
                .decode(),
                "code_challenge_method": "S256",
                "state": listener.state,
                "resource": target,
            }
            if scope:
                params["scope"] = scope
            parts = urlsplit(metadata["authorization_endpoint"])
            query = "&".join(
                item for item in (parts.query, urlencode(params, quote_via=quote)) if item
            )
            address = urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))
            if not _openable(address):
                raise _refused("the sign-in address would not open a web page")
            say(f"Signing in to {name} ({url}) with {issuer}.")
            opened = opener(address)
            if opened:
                say("Your browser opens the sign-in page. If it does not, open this address:")
            else:
                say("No browser opens here. Open this address in a browser on any computer:")
            say("  " + address)
            say(
                f"Waiting for the sign-in, up to {_duration(seconds)}"
                + (" (Esc stops)." if session else " (Ctrl-C stops).")
            )
            if pasted is not None:
                say(
                    "If the browser is on another computer, paste here the address it ends on "
                    f"(it starts with {listener.redirect_uri})."
                )
            answer = await _wait(listener, pasted, cancel, seconds, say, name, session)
            try:
                tokens = await _finish(
                    answer.params, metadata, client, listener, verifier, {"resource": target}
                )
                break
            except _WrongTarget:
                await listener.finish(answer, False)
                answer = None
                if attempt + 1 >= len(targets):
                    raise _refused(
                        f"the sign-in service of MCP server {name} refused to issue a token for "
                        f"{target} (invalid_target)"
                    ) from None
                broader = targets[attempt + 1]
                question = (
                    f"The sign-in service of {name} does not issue a token for the server's own "
                    f"address, {url}, only for {broader}, which its metadata names and which "
                    f"also covers every other address under it on that server. Sign in for "
                    f"{broader}?"
                )
                say(question.removesuffix(f" Sign in for {broader}?"))
                if ask is None or not await ask(f"Sign in for {broader}?"):
                    raise _refused(
                        f"you did not agree to a token for {broader}; the sign-in service of "
                        f"{name} issues none for {url} alone"
                    ) from None
        record = {
            "state": "signed_in",
            "resource": target,
            "issuer": issuer,
            "token_endpoint": metadata["token_endpoint"],
            **client,
            **tokens,
        }
        if metadata.get("revocation_endpoint"):
            record["revocation_endpoint"] = metadata["revocation_endpoint"]
        if scope:
            record["requested_scope"] = scope
        if "scope" not in tokens and scope:
            record["scope"] = scope

        def save(servers: dict) -> None:
            servers[url] = record

        _update(home, save)
        await listener.finish(answer, True)
    except BaseException:
        if answer is not None:
            await listener.finish(answer, False)
        raise
    finally:
        await listener.close()
    say(
        f"Signed in to {name}. Sessions can use it now"
        + ("" if session else f"; gearfifth mcp logout {name} signs out")
        + "."
    )
    return True


async def _wait(
    listener: _Listener,
    pasted: Callable[[], Awaitable[str | None]] | None,
    cancel: asyncio.Event | None,
    seconds: float,
    say: Callable[[str], None],
    name: str,
    session: bool,
) -> _Answer:
    """The browser's answer, from the listener or pasted, within ``seconds``."""

    async def paste() -> _Answer:
        while True:
            line = await pasted()
            if line is None:
                # The input ended; the listener may still get the answer.
                await asyncio.Event().wait()
            if not line.strip():
                continue
            params = _pasted(line, listener)
            if params is None:
                say(
                    "That is not the address the browser ends on; paste the whole address, "
                    f"which starts with {listener.redirect_uri}"
                )
                continue
            if not _same_state(params, listener.state):
                say("Ignored an answer that does not belong to this sign-in.")
                continue
            return _Answer(params, None)

    typed = asyncio.ensure_future(paste()) if pasted is not None else None
    stopped = asyncio.ensure_future(cancel.wait()) if cancel is not None else None
    helpers = [task for task in (typed, stopped) if task is not None]
    try:
        done, _ = await asyncio.wait(
            [listener.answer, *helpers], timeout=seconds, return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        for task in helpers:
            task.cancel()
        await asyncio.gather(*helpers, return_exceptions=True)
    if listener.answer in done:
        return listener.answer.result()
    if typed is not None and typed in done:
        return typed.result()
    if stopped is not None and stopped in done:
        raise GearFifthError("cancelled", f"Signing in to {name} stopped; nothing was saved")
    again = f"/mcp login {name}" if session else f"gearfifth mcp login {name}"
    raise GearFifthError(
        "timeout",
        f"The sign-in to {name} did not finish within {_duration(seconds)}; nothing was saved. "
        f"To try again: {again}",
    )


async def _finish(
    params: dict[str, str],
    metadata: dict,
    client: dict,
    listener: _Listener,
    verifier: str,
    resource: dict,
) -> dict:
    """Check the browser's answer and exchange its code for tokens."""
    issuer = metadata["issuer"]
    # RFC 9207 2.4, as the MCP 2026-07-28 table applies it: an iss that is there
    # must be the issuer; one that is missing is refused when the server said it
    # sends one. On a mismatch, nothing in the answer is shown.
    iss = params.get("iss")
    if iss is None and metadata["iss_supported"]:
        raise _refused(
            "the browser's answer does not name the sign-in service, which said it would"
        )
    if iss is not None and iss != issuer:
        raise _refused(f"the browser's answer came from {_shown(iss, 200)}, not from {issuer}")
    if params.get("error") == "invalid_target":
        raise _WrongTarget("io", "the sign-in service refused the resource asked for")
    if params.get("error"):
        said = params.get("error_description")
        raise GearFifthError(
            "io",
            "The sign-in service did not sign you in: "
            + _shown(params["error"], 80)
            + (f" ({_shown(said, 200)})" if said else ""),
        )
    code = params.get("code")
    if not code:
        raise _refused("the browser's answer holds no authorization code")
    form = {
        "grant_type": "authorization_code",
        "code": code,
        # OAuth 2.1 10.2: servers must accept it, and OAuth 2.0 servers need it.
        "redirect_uri": listener.redirect_uri,
        "code_verifier": verifier,
        "resource": resource["resource"],
    }
    record = {**client, "token_endpoint": metadata["token_endpoint"]}
    try:
        return await _token_request(
            record, form, "the sign-in service's token address", resource["resource"]
        )
    except _Rejected as error:
        if error.error == "invalid_target":
            raise _WrongTarget("io", error.message) from None
        raise _refused(error.message) from None


# ------------------------------------------------------------------ signing out


async def sign_out(name: str, server: dict, *, say=print, home: Path | None = None) -> bool:
    """Remove the tokens for ``server``, revoking them where the server offers it.

    True when there was a sign-in.
    """
    url = _check_server(name, server)
    async with _reaching(url):
        return await _sign_out(name, server, url, say, home)


async def _sign_out(name: str, server: dict, url: str, say, home: Path | None) -> bool:
    record = _load(home).get(url)
    if record is None or record["state"] == "needed":
        if record is not None:
            _update(home, lambda servers: servers.pop(url, None))
        say(f"You are not signed in to {name}.")
        return False
    revoked, unconfirmed = [], []
    endpoint = record.get("revocation_endpoint")
    if endpoint and record["state"] == "signed_in":
        for kind in ("refresh_token", "access_token"):
            if not record.get(kind):
                continue
            form = {"token": record[kind], "token_type_hint": kind}
            try:
                status_code = await _revoke({**record, "token_endpoint": endpoint}, form)
            except GearFifthError as error:
                unconfirmed.append(error.message)
                continue
            (revoked if status_code == 200 else unconfirmed).append(f"HTTP {status_code}")
    _update(home, lambda servers: servers.pop(url, None))
    if record["state"] != "signed_in":
        say(f"Signed out of {name}.")
        return True
    line = f"Signed out of {name}: Gear Fifth removed its tokens"
    if revoked and not unconfirmed:
        line += ", and the sign-in service revoked them"
    elif unconfirmed:
        line += f"; the sign-in service did not confirm that it revoked them ({unconfirmed[0]})"
    say(line + ".")
    return True


async def _revoke(record: dict, form: dict) -> int:
    """One revocation request (RFC 7009 2.1) with the client's authentication."""
    headers = {**_JSON, "Content-Type": "application/x-www-form-urlencoded"}
    form = dict(form)
    if record["auth_method"] == "client_secret_basic":
        pair = f"{quote_plus(record['client_id'])}:{quote_plus(record['client_secret'])}"
        headers["Authorization"] = "Basic " + base64.b64encode(pair.encode()).decode()
    else:
        form["client_id"] = record["client_id"]
        if record["auth_method"] == "client_secret_post":
            form["client_secret"] = record["client_secret"]
    status_code, _ = await _http(
        "POST",
        record["token_endpoint"],
        what="the sign-in service's revocation address",
        headers=headers,
        content=urlencode(form).encode(),
    )
    return status_code
