"""HTTP streaming with startup-only retries and complete observed attempt accounting."""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import AsyncIterator, Iterator
from typing import Any, Protocol
from urllib.parse import urlsplit

import httpx

from gearfifth.network import client_options, failure_hint, is_loopback
from gearfifth.protocol import GearFifthError, add_usage, recorded_attempt
from gearfifth.providers.common import (
    MAX_ERROR_BODY_BYTES,
    MAX_REPLY_BYTES,
    RetryPolicy,
    cancellable,
    cancelled,
    context_overflow,
    own_fault,
    page_words,
    protocol_error,
    redact_error,
    shorten,
    status_error,
    text_of,
    too_large,
)
from gearfifth.providers.registry import header_text
from gearfifth.providers.sse import SseEvent, SseParser

# Ends the message of a refused connection to a server on this computer.
NOT_RUNNING = "; is the model server running?"


class StreamMapper(Protocol):
    done: bool
    event_limit: int

    def on_event(self, event: SseEvent) -> list[dict]: ...
    def on_end(self) -> list[dict]: ...


# The fields an event stream can start with; a reply that starts otherwise is not one.
_STREAM_STARTS = (b"data:", b"event:", b"id:", b"retry:", b":")
# The first bytes of a reply are kept until its first event, to explain a reply
# that turns out not to be an event stream.
_KEPT_BYTES = 64 * 1024


def _error_text(data: dict) -> tuple[str | None, str]:
    """The code and message of a JSON error body, in any of the usual layouts."""
    error = data.get("error")
    if isinstance(error, dict):
        code = error.get("code") if isinstance(error.get("code"), str) else error.get("type")
        return (code if isinstance(code, str) else None), text_of(error.get("message")) or text_of(
            error
        )
    if error is not None:
        return None, text_of(error)
    for key in ("message", "detail"):
        if key in data:
            return None, text_of(data[key])
    return None, ""


def _no_event(stream: bool, sent: bytes) -> GearFifthError:
    """A reply that ended before its first event; retried like a dropped connection."""
    if not stream:
        return GearFifthError(
            "provider_network", "the server closed the connection without a reply"
        )
    return GearFifthError(
        "provider_network",
        "the server closed the stream before it sent any event"
        + (" (it sent only keep-alive comments)" if sent else ""),
    )


def _quoted(text: str) -> str:
    """A server's text for one line of a message: its whitespace collapsed, shortened."""
    return shorten(" ".join(text.split()))


def whole_reply(raw: bytes, content_type: str, mapper: StreamMapper) -> list[dict]:
    return list(_whole_reply_events(raw, content_type, mapper))


def _whole_reply_events(raw: bytes, content_type: str, mapper: StreamMapper) -> Iterator[dict]:
    """Read a successful reply that is not an event stream.

    A complete answer that the server sent without streaming is used as it is;
    an error body is reported with the server's own words; anything else is
    named for what it is. None of these is retried: the server answered.
    """
    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff").strip()
    label = content_type or "no content type"
    if text[:1] == "{":
        try:
            data = json.loads(text)
        except (ValueError, RecursionError):
            data = None
        if isinstance(data, dict):
            complete = getattr(mapper, "complete_events", None) or getattr(mapper, "complete", None)
            # A reply object may carry "error": null.
            items = complete(data) if complete is not None and data.get("error") is None else None
            if items is not None:
                # Preserve observed usage and text even if the final tool batch is invalid.
                yield from items
                if not mapper.done:
                    yield from mapper.on_end()
                return
            code, message = _error_text(data)
            if message:
                kind = (
                    "provider_context_too_long"
                    if context_overflow(code, message)
                    else "provider_protocol"
                )
                raise GearFifthError(
                    kind,
                    f"the server answered with an error instead of a reply: {_quoted(message)}",
                )
            raise protocol_error(
                f"the server answered with JSON that is not a model reply ({label}): {_quoted(text)}"
            )
    if text[:1] == "<":
        words = page_words(text) or ""
        raise protocol_error(
            f"the server answered with a web page instead of a stream of events ({label}): "
            + (_quoted(words) or "(no text)")
        )
    raise protocol_error(
        f"the server answered with something that is not a stream of events ({label}): "
        + _quoted(text)
    )


async def event_stream(
    response: httpx.Response, mapper: StreamMapper, cancel: asyncio.Event | None
) -> AsyncIterator[dict]:
    chunks = response.aiter_bytes().__aiter__()
    received = 0
    content_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    # A mapper may bring its own framing, as Ollama's newline-delimited JSON does.
    parser = (
        mapper.parser(content_type)
        if hasattr(mapper, "parser")
        else SseParser(mapper.event_limit, mapper.event_limit)
    )
    # Until the first event, the reply's first bytes; a server that ignores the
    # request to stream, or a gateway's error page, still answers with 200.
    kept = bytearray()
    events = 0
    # A mapper with its own framing names its content type and how its lines start.
    starts = getattr(mapper, "stream_starts", _STREAM_STARTS)
    streaming = content_type == getattr(mapper, "stream_type", "text/event-stream")
    whole = False
    while not mapper.done:
        try:
            chunk = await cancellable(anext(chunks), cancel)
        except StopAsyncIteration:
            if streaming:
                for event in parser.finish():
                    events += 1
                    for item in mapper.on_event(event):
                        yield item
                    if mapper.done:
                        return
            if not events:
                start = bytes(kept).lstrip(b"\xef\xbb\xbf \t\r\n")
                if not start or start.startswith(_STREAM_STARTS):
                    # Nothing arrived, or keep-alive comments only: the server delivered
                    # nothing, so this fails like a dropped connection, before any content.
                    raise _no_event(content_type == "text/event-stream" or bool(start), start)
                for item in _whole_reply_events(bytes(kept), content_type, mapper):
                    yield item
                return
            for item in mapper.on_end():
                yield item
            return
        received += len(chunk)
        if received > MAX_REPLY_BYTES:
            raise too_large("the reply", MAX_REPLY_BYTES)
        if not events:
            kept.extend(chunk[: max(0, _KEPT_BYTES - len(kept))] if streaming else chunk)
        if whole:
            continue
        if not streaming:
            start = bytes(kept).lstrip(b"\xef\xbb\xbf \t\r\n")
            if starts is not _STREAM_STARTS:
                if not start:
                    continue
            elif len(start) < len(b"retry:") and not start.startswith(b":"):
                continue
            if not start.startswith(starts):
                whole = True  # Not an event stream: read it whole, then explain it.
                continue
            # An event stream sent with another content type.
            streaming, chunk = True, bytes(kept)
        for event in parser.push(chunk):
            events += 1
            for item in mapper.on_event(event):
                yield item
            if mapper.done:
                return
        # Surface a parser error after yielding every earlier event in the chunk,
        # even if the endpoint leaves the connection open afterward.
        if parser.failed is not None:
            raise parser.failed


async def _error_body(response: httpx.Response, cancel: asyncio.Event | None) -> str:
    content = bytearray()
    chunks = response.aiter_bytes().__aiter__()
    while len(content) < MAX_ERROR_BODY_BYTES:
        try:
            chunk = await cancellable(anext(chunks), cancel)
        except StopAsyncIteration:
            return content.decode("utf-8", errors="replace")
        remaining = MAX_ERROR_BODY_BYTES - len(content)
        content.extend(chunk[:remaining])
        if len(chunk) >= remaining:
            return content.decode("utf-8", errors="replace") + "…"
    return content.decode("utf-8", errors="replace") + "…"


def check_headers(
    headers: dict[str, str], api_key: str | None = None, key_variable: str | None = None
) -> None:
    """Refuse a header value that HTTP cannot carry, by header name, before any request.

    Otherwise the HTTP library fails later with a message that looks like a
    network or server problem, and may show part of the value.
    """
    for name, value in headers.items():
        if isinstance(value, str) and header_text(value):
            continue
        source = (
            f", which comes from the environment variable {key_variable},"
            if key_variable and api_key and isinstance(value, str) and api_key in value
            else ""
        )
        raise GearFifthError(
            "invalid_arguments",
            f"the header {name}{source} holds characters an HTTP header cannot carry; "
            "use printable ASCII only",
        )


def _usage_prefix(retried: dict, usage: dict | None) -> list[dict]:
    prefix = []
    if retried:
        prefix.append({"type": "retry_usage", "usage": retried})
    if usage is not None:
        prefix.append({"type": "usage", "usage": usage})
    return prefix


def _redact(error: GearFifthError, secrets: tuple[str | None, ...]) -> GearFifthError:
    for secret in secrets:
        error = redact_error(error, secret)
    return error


def _system_reason(caught: BaseException) -> str | None:
    """The operating system's words for the error under a network failure, if any."""
    seen = set()
    while caught is not None and id(caught) not in seen:
        seen.add(id(caught))
        if isinstance(caught, OSError) and caught.strerror:
            return caught.strerror
        caught = caught.__cause__ or caught.__context__
    return None


def network_reason(caught: BaseException) -> str:
    """A failed connection in words, without the HTTP library's exception names."""
    if isinstance(caught, httpx.ConnectTimeout):
        what = "the connection timed out"
    elif isinstance(caught, httpx.ReadTimeout):
        what = "the server sent nothing for too long"
    elif isinstance(caught, (httpx.WriteTimeout, httpx.PoolTimeout, httpx.TimeoutException)):
        what = "the request timed out"
    elif isinstance(caught, httpx.ConnectError):
        what = "could not connect"
    elif isinstance(caught, httpx.RemoteProtocolError):
        what = "the server closed the connection before the reply was complete"
    elif isinstance(caught, httpx.ReadError):
        what = "the connection broke while the reply was read"
    elif isinstance(caught, httpx.WriteError):
        what = "the connection broke while the request was sent"
    elif isinstance(caught, httpx.ProxyError):
        what = "the proxy refused the connection"
    elif isinstance(caught, httpx.UnsupportedProtocol):
        what = "the address uses a protocol Gear Fifth cannot use"
    else:
        what = "a network error"
    # The system's words, or the library's own sentence without an error number.
    detail = _system_reason(caught) or re.sub(r"^\[Errno -?\d+\]\s*", "", str(caught)).strip()
    return f"{what}: {detail}" if detail and detail.lower() not in what else what


# What a reply that failed after part of it was shown leaves, and what the user can do.
KEPT = (
    "The part shown is kept; no tool call from this reply was run. "
    "Send your message again to continue"
)


def cut_off(endpoint: str, reason: str) -> str:
    """A reply that stopped after part of it was shown: what happened, what is kept, what next."""
    return f"the reply from {endpoint} was cut off after part of it arrived ({reason}). {KEPT}"


def _unreachable(caught: BaseException, url: str, endpoint: str) -> GearFifthError:
    """Name the address and the likely cause of a failed connection."""
    reason = network_reason(caught)
    hint = failure_hint(caught, url)
    if hint:
        return GearFifthError(
            "provider_network", f"model connection to {endpoint} failed: {reason}. {hint}"
        )
    connecting = isinstance(caught, (httpx.ConnectError, httpx.ConnectTimeout, ConnectionError))
    if connecting and is_loopback(urlsplit(endpoint).hostname or ""):
        advice = NOT_RUNNING
    elif connecting:
        advice = "; check the endpoint address and your network"
    else:
        advice = ""
    return GearFifthError(
        "provider_network", f"model connection to {endpoint} failed ({reason}){advice}"
    )


def _retry_reason(status: int | None, caught: BaseException | None, code: str) -> str:
    """What made an attempt fail, in a few words for the retry notice."""
    if status is not None:
        return f"HTTP {status}"
    if isinstance(caught, httpx.TimeoutException):
        return "a timeout"
    if isinstance(caught, (httpx.ConnectError, ConnectionError)):
        return "a connection failure"
    if caught is not None:
        return "a network error"
    return {
        "provider_network": "a reply that ended early",
        "provider_overloaded": "the server reported it is busy",
        "provider_rate_limited": "a rate limit",
    }.get(code, "an error from the server")


async def open_stream(
    *,
    url: str,
    body: dict,
    headers: dict[str, str],
    mapper_factory: Any,
    retry: RetryPolicy,
    cancel: asyncio.Event | None = None,
    api_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    endpoint: str | None = None,
    key_variable: str | None = None,
    secrets: tuple[str, ...] = (),
    secret_variables: tuple[str, ...] = (),
    key_service: str | None = None,
) -> AsyncIterator[dict]:
    """Retry only before content; emit at most two buffered usage snapshots first.

    Before each retry, a ``retrying`` item names the next attempt and the reason,
    so that a frontend can show it while the wait lasts.

    Failed attempts stay incomplete even if the server reported native counts.
    Caller cancellation uses an Event so buffered accounting can still be yielded.
    Closing/cancelling the generator itself always closes its HTTP connection.
    ``endpoint``, ``key_variable``, ``key_service`` (the service whose saved key
    ``api_key`` is) and ``secret_variables`` only name what to check in error
    messages; ``secrets`` are header values to hide from them, like ``api_key``.
    """
    endpoint = endpoint or url
    check_headers(headers, api_key, key_variable)
    context = {
        "endpoint": endpoint,
        "key_variable": key_variable,
        "key_service": key_service,
        "key_sent": bool(api_key),
        "header_variables": secret_variables,
    }
    hidden = (api_key, *secrets)
    retried: dict = {}
    # A model on this computer may load from disk and read the whole prompt before
    # its first byte, which takes minutes on slow hardware; meanwhile the frontend
    # shows that it is waiting. A port with nothing listening still fails at once.
    read = 1800 if is_loopback(urlsplit(url).hostname or "") else 300
    timeout = httpx.Timeout(connect=30, read=read, write=300, pool=30)
    # A transport passed in owns the connection, so proxy settings would go around it.
    options = client_options(url) if transport is None else {"trust_env": False}
    async with httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, transport=transport, **options
    ) as client:
        sent, after = 0, None  # attempts handed to the connection; why the last one failed
        for attempt in range(1, retry.max_attempts + 1):
            usage = None
            started = False
            response = None
            error = None
            status = cause = None
            try:
                if cancel is not None and cancel.is_set():
                    raise cancelled()
                request = client.build_request("POST", url, headers=headers, json=body)
                sent = attempt
                response = await cancellable(client.send(request, stream=True), cancel)
                if response.is_redirect:
                    raise protocol_error(
                        f"HTTP {response.status_code}: the endpoint sent a redirect. Redirects are not followed, so the API key is never sent to another server. Set the endpoint to the final URL. Redirect target: {shorten(response.headers.get('location', '(not given)'))}"
                    )
                if not response.is_success:
                    status = response.status_code
                    raw = await _error_body(response, cancel)
                    raise status_error(
                        response.status_code, raw, response.headers.get("retry-after"), context
                    )
                async for item in event_stream(response, mapper_factory(), cancel):
                    if not started and item["type"] == "usage":
                        usage = item["usage"]
                        continue
                    if not started:
                        for prefix in _usage_prefix(retried, usage):
                            yield prefix
                        started = True
                    yield item
                return
            except GearFifthError as caught:
                error = caught
            except (httpx.HTTPError, OSError) as caught:
                cause = caught
                error = _unreachable(caught, url, endpoint)
            except (
                ValueError,
                TypeError,
                KeyError,
                AttributeError,
                IndexError,
                RecursionError,
            ) as caught:
                # The adapters check every field they read, so this is Gear Fifth's own fault.
                error = own_fault(caught)
            finally:
                if response is not None:
                    await response.aclose()
            if started:
                # Retrying here would duplicate already presented text/tool calls.
                if error.code == "provider_network":
                    reason = network_reason(cause) if cause is not None else error.message
                    error = GearFifthError("provider_network", cut_off(endpoint, reason))
                elif error.code not in {"cancelled", "internal"}:
                    # The server's own error, after part of its reply was shown.
                    error.message = f"{error.message.rstrip('.')}. {KEPT}"
                error.retryable = False
                raise _redact(error, hidden)
            if error.code == "cancelled" and attempt > 1:
                # A stop after a retry: the journal says which attempts were sent.
                error.details = {
                    "retry": {
                        "sent": sent,
                        "of": retry.max_attempts,
                        "under_way": sent == attempt,
                        "answered": response is not None,
                        "after": after,
                    }
                }
            retryable = error.code in {
                "provider_network",
                "provider_overloaded",
                "provider_rate_limited",
            }
            if not retryable or attempt == retry.max_attempts:
                if attempt > 1 and error.code != "cancelled":
                    error.message = f"after {attempt} attempts, {error.message}"
                for item in _usage_prefix(retried, usage):
                    yield item
                raise _redact(error, hidden)
            delay = min(
                retry.max_delay,
                error.retry_after_ms / 1000
                if error.retry_after_ms is not None
                else retry.base_delay * 2 ** (attempt - 1),
            )
            after = _retry_reason(status, cause, error.code)
            yield {
                "type": "retrying",
                "attempt": attempt + 1,
                "of": retry.max_attempts,
                "reason": after,
            }
            try:
                await cancellable(asyncio.sleep(delay), cancel)
            except GearFifthError as caught:
                if caught.code == "cancelled":
                    caught.details = {
                        "retry": {
                            "sent": sent,
                            "of": retry.max_attempts,
                            "under_way": False,
                            "answered": False,
                            "after": after,
                        }
                    }
                for item in _usage_prefix(retried, usage):
                    yield item
                raise _redact(caught, hidden) from None
            retried = add_usage(retried, recorded_attempt(usage, completed=False))
