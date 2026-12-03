"""Proxy and certificate variables for provider and MCP connections.

Every server here listens on 127.0.0.1. Remote host names end in .test and are
never resolved: the recording proxy reads the CONNECT line and answers itself.
"""

import asyncio
import ipaddress
import json
import ssl

import certifi
import httpx
import pytest

from gearfifth import DOCS_URL
from gearfifth.mcp import _Connection
from gearfifth.network import VARIABLES, client_options, failure_hint, is_loopback, tls_failure
from gearfifth.protocol import GearFifthError
from gearfifth.providers.anthropic import AnthropicProvider
from gearfifth.providers.common import RetryPolicy
from gearfifth.providers.openai import OpenAiCompatProvider

REQUEST = {
    "model": "m",
    "system": "",
    "messages": [{"role": "user", "content": [{"type": "text", "text": "hi"}]}],
    "tools": [],
}


@pytest.fixture
def environ(monkeypatch):
    """Start from no network variables, whatever the machine running the tests sets."""
    for name in VARIABLES:
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    return monkeypatch


class Recorder:
    """A loopback HTTP endpoint that records every byte it receives."""

    def __init__(self, respond):
        self.respond, self.received, self.requests = respond, bytearray(), []
        self.server = None

    async def __aenter__(self):
        self.server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *_):
        self.server.close()
        await self.server.wait_closed()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def serve(self, reader, writer):
        try:
            while True:
                head = await reader.readuntil(b"\r\n\r\n")
                self.received.extend(head)
                length = 0
                for line in head.split(b"\r\n"):
                    if line.lower().startswith(b"content-length:"):
                        length = int(line.split(b":", 1)[1])
                body = await reader.readexactly(length)
                self.received.extend(body)
                self.requests.append((head.split(b"\r\n", 1)[0].decode(), head, body))
                if not await self.respond(writer, head, body, reader):
                    break
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


async def refuse_tunnel(writer, head, body, reader):
    writer.write(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n")
    await writer.drain()
    return False


async def tunnel_without_tls(writer, head, body, reader):
    writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
    await writer.drain()
    # Answer the client's TLS hello with plain text, then wait until the client gives
    # up. Text sent with the 200 reply, or a tunnel closed first, can end the
    # handshake as a reset connection instead of a TLS failure.
    await reader.read(65536)
    writer.write(b"this is not a TLS server\r\n\r\n")
    await writer.drain()
    await reader.read()
    return False


async def reject_request(writer, head, body, reader):
    payload = b'{"error":{"message":"rejected by the loopback test server"}}'
    writer.write(
        b"HTTP/1.1 400 Bad Request\r\nContent-Type: application/json\r\n"
        + f"Content-Length: {len(payload)}\r\n\r\n".encode()
        + payload
    )
    await writer.drain()
    return True


async def answer_mcp(writer, head, body, reader):
    request = json.loads(body)
    if "id" in request:
        payload = json.dumps(
            {"jsonrpc": "2.0", "id": request["id"], "result": {"protocolVersion": "2025-11-25"}}
        ).encode()
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            + f"Content-Length: {len(payload)}\r\n\r\n".encode()
            + payload
        )
    else:
        writer.write(b"HTTP/1.1 202 Accepted\r\nContent-Length: 0\r\n\r\n")
    await writer.drain()
    return True


def one_certificate(tmp_path):
    bundle = open(certifi.where()).read()
    end = bundle.index("-----END CERTIFICATE-----") + len("-----END CERTIFICATE-----")
    path = tmp_path / "company-ca.pem"
    path.write_text(bundle[bundle.index("-----BEGIN CERTIFICATE-----") : end] + "\n")
    return path


def test_an_ipv4_address_written_as_ipv6_is_loopback_on_every_python_release(monkeypatch):
    # As early Python 3.12 releases, such as 3.12.0, have it: only ::1 is IPv6 loopback.
    monkeypatch.setattr(ipaddress.IPv6Address, "is_loopback", property(lambda self: self._ip == 1))
    assert is_loopback("::ffff:127.0.0.1") and is_loopback("::ffff:7f00:2")
    assert is_loopback("::1") and is_loopback("127.0.0.1") and is_loopback("localhost")
    assert not is_loopback("::ffff:10.0.0.1") and not is_loopback("::2")
    assert not is_loopback("example.test")


def test_model_endpoints_and_mcp_urls_use_the_same_loopback_check(monkeypatch):
    # As early Python 3.12 releases have it; the three checks agree on every release.
    from gearfifth.mcp import validate_servers
    from gearfifth.providers.common import check_base_url

    monkeypatch.setattr(ipaddress.IPv6Address, "is_loopback", property(lambda self: self._ip == 1))
    for host in ("[::ffff:127.0.0.1]", "[::ffff:7f00:1]", "[0:0:0:0:0:ffff:127.0.0.1]"):
        url = f"http://{host}:8080/v1"
        assert check_base_url(url) == url.removesuffix("/v1").replace("http://", "http://") + "/v1"
        validate_servers({"local": {"url": url}})


def test_loopback_hosts_ignore_every_network_variable(environ, tmp_path):
    for name in VARIABLES:
        environ.setenv(name, "http://proxy.example.test:3128")
    environ.setenv("SSL_CERT_FILE", str(one_certificate(tmp_path)))
    environ.setenv("SSL_CERT_DIR", str(tmp_path))
    for url in ("http://127.0.0.1:8080/v1", "http://localhost:11434/v1", "http://[::1]:9/mcp"):
        assert client_options(url) == {"trust_env": False}
        assert failure_hint(ConnectionError("refused"), url) == ""


def test_proxy_selection_follows_the_standard_variables(environ):
    remote = "https://api.example.test/v1"
    assert client_options(remote) == {"trust_env": False}
    environ.setenv("ALL_PROXY", "http://all.example.test:1")
    assert client_options(remote)["proxy"] == "http://all.example.test:1"
    environ.setenv("HTTPS_PROXY", "proxy.example.test:3128")
    assert client_options(remote)["proxy"] == "http://proxy.example.test:3128"
    environ.setenv("https_proxy", "http://lower.example.test:8080")
    assert client_options(remote)["proxy"] == "http://lower.example.test:8080"
    # HTTP_PROXY applies only to http:// URLs, which Gear Fifth allows only on loopback.
    environ.setenv("HTTP_PROXY", "http://plain.example.test:1")
    assert client_options(remote)["proxy"] == "http://lower.example.test:8080"
    for no_proxy in (
        "*",
        "example.test",
        ".example.test",
        "api.example.test:443",
        "x, api.example.test",
    ):
        environ.setenv("NO_PROXY", no_proxy)
        assert "proxy" not in client_options(remote), no_proxy
    for no_proxy in ("other.test", "api.example.test:8443", "ample.test"):
        environ.setenv("NO_PROXY", no_proxy)
        assert "proxy" in client_options(remote), no_proxy
    environ.setenv("NO_PROXY", "10.0.0.0/8")
    assert "proxy" not in client_options("https://10.1.2.3/v1")
    assert "proxy" in client_options("https://192.0.2.1/v1")


def test_unusable_proxy_values_are_named_without_repeating_them(environ):
    environ.setenv("HTTPS_PROXY", "ftp://user:hidden-password@proxy.example.test")
    with pytest.raises(GearFifthError) as caught:
        client_options("https://api.example.test")
    assert "HTTPS_PROXY" in caught.value.message
    assert "hidden-password" not in caught.value.message
    environ.setenv("HTTPS_PROXY", "socks5://proxy.example.test:1080")
    try:
        import socksio  # noqa: F401
    except ImportError:
        with pytest.raises(GearFifthError, match="socksio") as caught:
            client_options("https://api.example.test")
        # The message fits every kind of install: it names no installer's command.
        assert "pip install" not in caught.value.message
        assert DOCS_URL + "FRONTENDS.md#proxies-and-certificates" in caught.value.message


def test_a_proxy_password_is_kept_out_of_the_records(environ):
    """A command that prints the variable leaves <redacted> in the journal and exports."""
    from gearfifth.providers import common

    environ.setattr(common, "_recent", ())
    environ.setattr(common, "_hidden", ())
    password = "px7-ProxyPassword4Qm-Zr8"
    environ.setenv("HTTPS_PROXY", f"http://me:{password}@proxy.example.test:3128")
    assert client_options("https://api.example.test/v1")["proxy"].endswith(
        "@proxy.example.test:3128"
    )
    assert common.redact_records(f"http://me:{password}@proxy") == "http://me:<redacted>@proxy"


def test_certificate_variables_replace_the_bundle_for_remote_hosts(environ, tmp_path):
    environ.setenv("SSL_CERT_FILE", str(one_certificate(tmp_path)))
    verify = client_options("https://api.example.test")["verify"]
    assert isinstance(verify, ssl.SSLContext) and len(verify.get_ca_certs()) == 1
    environ.delenv("SSL_CERT_FILE")
    empty = tmp_path / "empty"
    empty.mkdir()
    environ.setenv("SSL_CERT_DIR", str(empty))
    assert client_options("https://api.example.test")["verify"].get_ca_certs() == []
    environ.setenv("SSL_CERT_DIR", str(tmp_path / "missing"))
    with pytest.raises(GearFifthError, match="SSL_CERT_DIR is not a directory"):
        client_options("https://api.example.test")
    environ.delenv("SSL_CERT_DIR")
    (tmp_path / "broken.pem").write_text("not a certificate")
    environ.setenv("SSL_CERT_FILE", str(tmp_path / "broken.pem"))
    with pytest.raises(GearFifthError, match="SSL_CERT_FILE cannot be loaded"):
        client_options("https://api.example.test")


async def test_remote_provider_tunnels_through_the_proxy_and_the_key_stays_inside(environ):
    async with Recorder(refuse_tunnel) as proxy:
        environ.setenv("HTTPS_PROXY", proxy.url)
        provider = AnthropicProvider(
            "key-must-not-reach-the-proxy",
            "m",
            base_url="https://api.example.test",
            retry=RetryPolicy(max_attempts=1),
        )
        with pytest.raises(GearFifthError) as caught:
            async for _ in provider.stream(REQUEST):
                pass
    assert [line for line, _, _ in proxy.requests] == ["CONNECT api.example.test:443 HTTP/1.1"]
    assert b"key-must-not-reach-the-proxy" not in proxy.received
    assert b"authorization" not in proxy.received.lower()
    message = caught.value.message
    assert caught.value.code == "provider_network" and "the proxy refused the connection" in message
    assert "ProxyError" not in message
    assert "Network variables set: HTTPS_PROXY." in message
    assert "accepts connections to api.example.test" in message
    assert "SSL_CERT_FILE or SSL_CERT_DIR names the certificate authority" in message


async def test_tls_failure_through_a_proxy_lists_the_variables_in_use(environ, tmp_path):
    async with Recorder(tunnel_without_tls) as proxy:
        environ.setenv("HTTPS_PROXY", proxy.url)
        environ.setenv("SSL_CERT_FILE", str(one_certificate(tmp_path)))
        provider = OpenAiCompatProvider(
            "openai-compatible",
            "https://models.example.test/v1",
            None,
            "m",
            retry=RetryPolicy(max_attempts=1),
        )
        with pytest.raises(GearFifthError) as caught:
            async for _ in provider.stream(REQUEST):
                pass
    assert proxy.requests[0][0] == "CONNECT models.example.test:443 HTTP/1.1"
    assert "TLS failed (" in caught.value.message
    assert "Network variables set: HTTPS_PROXY, SSL_CERT_FILE." in caught.value.message


def test_plain_connection_failures_get_no_network_hint(environ):
    refused = httpx.ConnectError("All connection attempts failed")
    assert failure_hint(refused, "https://api.example.test") == ""
    environ.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    assert "HTTPS_PROXY" in failure_hint(refused, "https://api.example.test")
    environ.setenv("NO_PROXY", "api.example.test")
    assert failure_hint(refused, "https://api.example.test") == ""
    assert failure_hint(httpx.ReadTimeout("slow"), "https://other.example.test") == ""


async def test_local_model_server_goes_direct_and_reads_no_netrc(environ, tmp_path):
    netrc = tmp_path / ".netrc"
    netrc.write_text("machine 127.0.0.1 login user password netrc-secret\n")
    netrc.chmod(0o600)
    environ.setenv("HOME", str(tmp_path))
    environ.setenv("NETRC", str(netrc))
    async with Recorder(refuse_tunnel) as proxy, Recorder(reject_request) as model:
        for name in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY"):
            environ.setenv(name, proxy.url)
        provider = OpenAiCompatProvider(
            "openai-compatible", model.url + "/v1", None, "m", retry=RetryPolicy(max_attempts=1)
        )
        with pytest.raises(GearFifthError) as caught:
            async for _ in provider.stream(REQUEST):
                pass
    assert "rejected by the loopback test server" in caught.value.message
    assert "Network variables" not in caught.value.message
    assert [line for line, _, _ in model.requests] == ["POST /v1/chat/completions HTTP/1.1"]
    assert b"authorization" not in model.received.lower()
    assert not proxy.requests


async def test_mcp_http_honours_the_proxy_for_remote_servers_only(environ, tmp_path):
    async with Recorder(refuse_tunnel) as proxy, Recorder(answer_mcp) as local:
        environ.setenv("HTTPS_PROXY", proxy.url)
        environ.setenv("HTTP_PROXY", proxy.url)
        remote = _Connection(
            {"url": "https://mcp.example.test/mcp", "timeout_ms": 1000},
            {},
            "mcp-token-stays-inside",
            tmp_path,
        )
        try:
            with pytest.raises(GearFifthError) as caught:
                await remote.start()
        finally:
            await remote.close()
        assert [line for line, _, _ in proxy.requests] == ["CONNECT mcp.example.test:443 HTTP/1.1"]
        assert b"mcp-token-stays-inside" not in proxy.received
        assert "Network variables set: HTTPS_PROXY, HTTP_PROXY." in caught.value.message
        assert caught.value.side_effect == "none"
        nearby = _Connection({"url": local.url + "/mcp", "timeout_ms": 1000}, {}, None, tmp_path)
        try:
            await nearby.start()
        finally:
            await nearby.close()
        assert len(proxy.requests) == 1
        assert [line for line, _, _ in local.requests] == ["POST /mcp HTTP/1.1"] * 2


@pytest.mark.parametrize("with_cause", [True, False])
def test_a_tls_failure_is_named_however_the_http_library_wraps_it(environ, with_cause):
    """The handshake can fail as "[SSL] record layer failure", whose SSLError has no
    reason code, and the HTTP library may keep only its text in a ConnectError."""
    text = "[SSL] record layer failure (_ssl.c:1032)"
    wrapped = httpx.ConnectError(text)
    if with_cause:
        wrapped.__cause__ = ssl.SSLError(1, text)
    hint = failure_hint(wrapped, "https://models.example.test/v1")
    assert hint.startswith("TLS failed (record layer failure). Network variables set: none of")
    environ.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    hint = failure_hint(wrapped, "https://models.example.test/v1")
    assert hint.startswith("TLS failed (record layer failure). Network variables set: HTTPS_PROXY.")
    coded = httpx.ConnectError("[SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:1032)")
    assert failure_hint(coded, "https://a.example.test").startswith("TLS failed (WRONG_VERSION")
    assert tls_failure(httpx.ConnectError("All connection attempts failed")) is None


def test_a_certificate_failure_names_the_verify_message_under_the_wrapping_errors():
    """The chain a self-signed loopback TLS server gives through httpx 0.28."""
    text = (
        "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed: self-signed certificate "
        "(_ssl.c:1032)"
    )
    verify = ssl.SSLCertVerificationError(1, text)
    verify.verify_message = "self-signed certificate"
    inner = httpx.ConnectError(text)
    inner.__cause__ = verify
    outer = httpx.ConnectError(text)
    outer.__cause__ = inner
    assert tls_failure(outer) == "self-signed certificate"
    assert failure_hint(outer, "https://models.example.test/v1").startswith(
        "TLS failed (self-signed certificate)."
    )
