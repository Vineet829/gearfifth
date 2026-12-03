"""Proxy and certificate settings for provider and MCP HTTP connections.

Connections to loopback hosts always go direct with the default trust store, so
a local model server keeps working behind a company proxy. Connections to other
hosts honour HTTPS_PROXY, HTTP_PROXY, ALL_PROXY and NO_PROXY (lower case wins,
as in curl and urllib) and SSL_CERT_FILE and SSL_CERT_DIR.

httpx's own ``trust_env`` stays off. It would also apply macOS system proxy
settings, and httpx releases before 0.24 read ``~/.netrc`` credentials. Gear Fifth
reads no credential source besides the key variables of the configured servers and
the keys the user saved with ``gearfifth connect`` (``gearfifth.credentials``).

Keys still reach only the configured host: a non-loopback endpoint must use
HTTPS (``check_base_url`` and MCP validation), so a proxy relays an encrypted
tunnel and never sees request headers. Only a certificate authority that the
user trusts through SSL_CERT_FILE or SSL_CERT_DIR can read that traffic.
"""

from __future__ import annotations

import importlib.util
import ipaddress
import os
import re
import ssl
from collections.abc import Mapping
from urllib.parse import SplitResult, urlsplit

import httpx

from . import DOCS_URL
from .protocol import GearFifthError

PROXY_VARIABLES = ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "NO_PROXY")
CERTIFICATE_VARIABLES = ("SSL_CERT_FILE", "SSL_CERT_DIR")
VARIABLES = PROXY_VARIABLES + CERTIFICATE_VARIABLES


def _value(environ: Mapping[str, str], name: str) -> str | None:
    # OpenSSL reads only the upper-case certificate variables.
    names = (name.lower(), name) if name in PROXY_VARIABLES else (name,)
    for candidate in names:
        value = environ.get(candidate, "").strip()
        if value:
            return value
    return None


def is_loopback(host: str) -> bool:
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return host == "localhost"
    # An IPv4 address written as IPv6 (::ffff:a.b.c.d) is judged as that IPv4
    # address, which this computer connects to, on every Python release; early
    # 3.12 releases, such as 3.12.0, call ::ffff:127.0.0.1 not loopback.
    mapped = getattr(address, "ipv4_mapped", None)
    return (mapped or address).is_loopback


def _bypassed(host: str, port: int, no_proxy: str | None) -> bool:
    """Match curl's NO_PROXY forms: *, host, .domain, host:port and IP networks."""
    for entry in (no_proxy or "").replace(",", " ").lower().split():
        if entry == "*":
            return True
        name, _, entry_port = entry.rpartition(":") if entry.count(":") == 1 else (entry, "", "")
        if entry.startswith("[") and "]" in entry:
            name, _, rest = entry[1:].partition("]")
            entry_port = rest.removeprefix(":")
        if entry_port and entry_port != str(port):
            continue
        try:
            if ipaddress.ip_address(host) in ipaddress.ip_network(name, strict=False):
                return True
            continue
        except ValueError:
            pass
        name = name.removeprefix("*").removeprefix(".")
        if name and (host == name or host.endswith("." + name)):
            return True
    return False


def _proxy(url: SplitResult, environ: Mapping[str, str]) -> tuple[str, str] | None:
    """Return the variable name and proxy URL that apply to ``url``, if any."""
    host, port = url.hostname or "", url.port or (443 if url.scheme == "https" else 80)
    if is_loopback(host) or _bypassed(host, port, _value(environ, "NO_PROXY")):
        return None
    for name in ("HTTPS_PROXY" if url.scheme == "https" else "HTTP_PROXY", "ALL_PROXY"):
        value = _value(environ, name)
        if value is None:
            continue
        # A bare host:port means an HTTP proxy, as in curl.
        candidate = value if "://" in value else "http://" + value
        try:
            parsed = urlsplit(candidate)
            parsed.port  # noqa: B018 - raises ValueError for an invalid port
            scheme = parsed.scheme.lower() if parsed.hostname else ""
        except ValueError:
            scheme = ""
        # The value is not repeated: a proxy URL can hold a user name and password.
        if scheme not in {"http", "https", "socks5", "socks5h"}:
            raise GearFifthError(
                "invalid_arguments",
                f"{name} is not a proxy URL Gear Fifth can use; set it to http://HOST:PORT",
            )
        if scheme.startswith("socks") and importlib.util.find_spec("socksio") is None:
            raise GearFifthError(
                "invalid_arguments",
                f"{name} names a SOCKS proxy, which needs the socksio package in Gear Fifth's "
                f"environment ({DOCS_URL}FRONTENDS.md#proxies-and-certificates says how to add "
                "it); or set it to an HTTP proxy",
            )
        # Its password stays out of this process's records, as a model key does.
        from .providers.common import hide_in_records

        hide_in_records(parsed.password)
        return name, candidate
    return None


def _verify(environ: Mapping[str, str]) -> ssl.SSLContext | None:
    cafile, capath = _value(environ, "SSL_CERT_FILE"), _value(environ, "SSL_CERT_DIR")
    if cafile is None and capath is None:
        return None
    # OpenSSL accepts a missing directory and then trusts nothing; say so instead.
    if capath is not None and not os.path.isdir(capath):
        raise GearFifthError(
            "invalid_arguments",
            "SSL_CERT_DIR is not a directory; set it to a folder of PEM certificates",
        )
    try:
        # Like OpenSSL and curl, these replace the bundled certificate authorities.
        return ssl.create_default_context(cafile=cafile, capath=capath)
    except (OSError, ssl.SSLError) as error:
        name = "SSL_CERT_FILE" if cafile is not None else "SSL_CERT_DIR"
        raise GearFifthError(
            "invalid_arguments",
            f"{name} cannot be loaded ({type(error).__name__}); "
            "set it to a readable file of PEM certificates",
        ) from None


def client_options(url: str, environ: Mapping[str, str] | None = None) -> dict:
    """Keyword arguments for an ``httpx.AsyncClient`` that connects only to ``url``'s host."""
    environ = os.environ if environ is None else environ
    parsed = urlsplit(url)
    options: dict = {"trust_env": False}
    if is_loopback(parsed.hostname or ""):
        return options
    proxy = _proxy(parsed, environ)
    if proxy is not None:
        options["proxy"] = proxy[1]
    verify = _verify(environ)
    if verify is not None:
        options["verify"] = verify
    return options


def _causes(error: BaseException):
    seen = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or error.__context__


# OpenSSL's text as Python shows it, such as "[SSL: WRONG_VERSION_NUMBER] wrong version
# number (_ssl.c:1032)" or, without a reason code, "[SSL] record layer failure (_ssl.c:1032)".
_SSL_TEXT = re.compile(r"\[SSL(?:: ([A-Z0-9_]+))?\]\s*([^(\[]*?)\s*(?:\(_ssl\.c:\d+\))?\s*$")


def tls_failure(error: BaseException) -> str | None:
    """The reason of a TLS failure anywhere in ``error``'s chain; None for other errors.

    The HTTP library may pass the ``ssl.SSLError`` on as a cause, keep only its text
    in its own ConnectError, or wrap it again; each form counts. The reason is
    OpenSSL's verify message or reason code, else the error's text without its
    source location, such as "record layer failure". An ``ssl.SSLError`` deeper in
    the chain wins over the text of the errors that wrap it, because its verify
    message ("self-signed certificate") says more than the reason code.
    """
    causes = list(_causes(error))
    for cause in causes:
        if isinstance(cause, ssl.SSLError):
            reason = getattr(cause, "verify_message", None) or getattr(cause, "reason", None)
            if reason:
                return str(reason)
    for cause in causes:
        found = _SSL_TEXT.search(str(cause))
        if found:
            return found.group(1) or found.group(2) or "TLS error"
    if any(isinstance(cause, ssl.SSLError) for cause in causes):
        return "TLS error"
    return None


def failure_hint(error: BaseException, url: str, environ: Mapping[str, str] | None = None) -> str:
    """Explain a proxy, TLS or certificate failure; empty for any other error."""
    environ = os.environ if environ is None else environ
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if is_loopback(host):
        return ""
    try:
        proxied = _proxy(parsed, environ) is not None
    except GearFifthError:
        proxied = True
    reason = tls_failure(error)
    related = (
        reason is not None
        or isinstance(error, httpx.ProxyError)
        or proxied
        and isinstance(error, (httpx.ConnectError, httpx.ConnectTimeout))
    )
    if not related:
        return ""
    present = [name for name in VARIABLES if _value(environ, name) is not None]
    listed = ", ".join(present) if present else "none of " + ", ".join(VARIABLES)
    return (
        (f"TLS failed ({reason}). " if reason else "")
        + f"Network variables set: {listed}. Check that the proxy in HTTPS_PROXY or ALL_PROXY "
        f"accepts connections to {host} (or list the host in NO_PROXY), and that SSL_CERT_FILE "
        "or SSL_CERT_DIR names the certificate authority your network uses."
    )
