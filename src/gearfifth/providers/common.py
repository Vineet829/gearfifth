"""Shared provider contracts, bounded parsing, and credential-safe errors."""

from __future__ import annotations

import asyncio
import html
import json
import re
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, AsyncIterator, Awaitable, Protocol, TypeVar
from urllib.parse import urlsplit, urlunsplit

from gearfifth.network import is_loopback
from gearfifth.protocol import GearFifthError

MAX_REPLY_BYTES = 32 * 1024 * 1024
MAX_TOOL_ARGUMENTS_BYTES = 1024 * 1024
MAX_ARGUMENT_DEPTH = 64
MAX_ERROR_BODY_BYTES = 16 * 1024
EFFORT_LEVELS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
T = TypeVar("T")


class Provider(Protocol):
    """A model adapter; the agent reaches a model only through this interface.

    ``info()`` returns at least ``{"provider": str, "model": str}``.
    ``capabilities()`` returns a dictionary. The core reads ``context_window``
    (tokens); adapters also report ``tool_calls``, ``streaming``,
    ``parallel_tool_calls``, ``images`` and ``max_output_tokens``. Leave out a
    value that is unknown rather than guessing it.

    ``stream(request, cancel)`` returns an async iterator over one model reply.
    ``request`` holds ``model``, ``system``, ``messages`` (``role`` and a list
    of content blocks: ``text``, ``tool_use``, ``tool_result``, ``thinking``,
    ``redacted_thinking``) and ``tools`` (each with ``name``, ``description``
    and ``input_schema``), plus ``max_output_tokens`` when configured. The
    iterator yields dictionaries keyed by ``type``:

    - ``text_delta`` with ``text``: reply text, in order.
    - ``tool_call`` with ``call``: ``id``, ``name`` and ``arguments``.
    - ``content`` with ``blocks``: optional complete, ordered reply blocks. They
      replace the blocks built from deltas and calls, for example to keep
      thinking blocks for replay.
    - ``usage`` with ``usage``: native counts for this attempt, as
      ``input_tokens`` (including cached input), ``output_tokens``,
      ``cache_read_tokens`` and ``cache_write_tokens``. Leave out counts the
      provider did not report; each event replaces the previous one.
    - ``retry_usage`` with ``usage``: counts from failed attempts that were
      retried before any content.
    - ``done`` with ``stop``: ends the reply. ``stop["kind"]`` is ``end_turn``,
      ``tool_use``, ``max_tokens``, ``refusal`` or ``other`` with a ``reason``.
    - ``error`` with ``error``: a ``GearFifthError.to_dict()`` record that ends the
      reply.

    A stream that ends without ``done`` is a ``provider_protocol`` failure.
    Raise ``GearFifthError`` for failures. When ``cancel`` is set, stop promptly;
    up to two ``usage`` or ``retry_usage`` events may still be yielded first.
    Never retry after text or a tool call was yielded. An adapter may define
    ``aclose()`` or ``close()``; its owner calls it once.
    """

    def info(self) -> dict: ...
    def capabilities(self) -> dict: ...
    def stream(self, request: dict, cancel: asyncio.Event | None = None) -> AsyncIterator[dict]: ...


@dataclass(frozen=True)
class ModelOptions:
    """Per-model and per-server settings an adapter applies to every request.

    ``None`` means "not set": the adapter then sends nothing for that field and
    reports the value as unknown. ``headers`` holds resolved header values,
    including values read from variables, so it is kept out of ``repr``;
    ``secrets`` lists the values to hide from error messages.
    """

    context_window: int | None = None
    max_output_tokens: int | None = None
    temperature: float | None = None
    tools: bool = True
    send_effort: bool = True
    parallel_tool_calls: bool | None = None
    # All reasoning goes back with ``replay_reasoning``; with ``replay_task_reasoning``
    # only that of the turns after the last user text, as local presets do by default.
    replay_reasoning: bool = False
    replay_task_reasoning: bool = False
    # Ollama's own route only: how long the model stays loaded ("10m", or seconds).
    keep_alive: int | str | None = None
    stream_usage: bool = True
    max_tokens_field: str | None = None
    auth: str | None = None
    key_variable: str | None = None
    # The service whose saved key is sent, for messages; never the key itself.
    key_service: str | None = None
    # Names of the variables that credential headers in headers_env read, for messages;
    # never their values.
    secret_variables: tuple[str, ...] = ()
    preset: str | None = None
    tool_hint: str = ""
    headers: tuple[tuple[str, str], ...] = field(default=(), repr=False)
    secrets: tuple[str, ...] = field(default=(), repr=False)


def apply_options(body: dict, request: dict, options: ModelOptions, max_field: str) -> dict:
    """Fill configured defaults that the request itself did not set."""
    if request.get("max_output_tokens") is None and options.max_output_tokens is not None:
        body[max_field] = options.max_output_tokens
    if request.get("temperature") is None and options.temperature is not None:
        body["temperature"] = options.temperature
    return body


def option_capabilities(caps: dict, options: ModelOptions) -> dict:
    if options.context_window is not None:
        caps["context_window"] = options.context_window
    if options.max_output_tokens is not None:
        caps["max_output_tokens"] = options.max_output_tokens
    if not options.tools:
        caps["tool_calls"] = False
        caps["parallel_tool_calls"] = False
    elif options.parallel_tool_calls is not None:
        caps["parallel_tool_calls"] = options.parallel_tool_calls
    return caps


def request_tools(request: dict, options: ModelOptions) -> dict:
    """A chat-only model never receives tool schemas."""
    if options.tools or not request.get("tools"):
        return request
    return {**request, "tools": []}


@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    base_delay: float = 1.0
    max_delay: float = 30.0

    def __post_init__(self) -> None:
        if not 1 <= self.max_attempts <= 100 or not 0 <= self.base_delay <= self.max_delay <= 300:
            raise GearFifthError("invalid_arguments", "Invalid bounded provider retry policy")


def check_base_url(value: str) -> str:
    """Normalize endpoints, allowing plain HTTP only on literal loopback hosts."""

    def invalid(message: str) -> GearFifthError:
        return GearFifthError("invalid_arguments", message)

    if not isinstance(value, str) or any(ord(char) < 33 for char in value) or "\\" in value:
        raise invalid("the endpoint is not a valid URL")
    try:
        url = urlsplit(value)
        host, port = url.hostname, url.port
    except ValueError:
        raise invalid("the endpoint is not a valid URL") from None
    if url.scheme not in {"http", "https"} or not host:
        raise invalid("the endpoint must start with https://, or http:// for a local server")
    if url.username is not None or url.password is not None:
        raise invalid(
            "the endpoint must not contain a user name or password; set the API key in the environment"
        )
    if "?" in value:
        raise invalid("the endpoint must not contain a query")
    if "#" in value:
        raise invalid("the endpoint must not contain a fragment")
    local = is_loopback(host)
    if url.scheme == "http" and not local:
        raise invalid("the endpoint must use https; plain http is allowed only for a local server")
    authority = f"[{host}]" if ":" in host else host.lower()
    if port is not None and port != (443 if url.scheme == "https" else 80):
        authority += f":{port}"
    return urlunsplit((url.scheme, authority, url.path, "", "")).rstrip("/")


def check_effort(level: str) -> str:
    if level not in EFFORT_LEVELS:
        raise GearFifthError(
            "invalid_arguments",
            f"unknown effort {json.dumps(level)}: use one of {', '.join(EFFORT_LEVELS)}",
        )
    return level


def dumps(value: Any) -> str:
    """serde_json-compatible compact, sorted object representation for replay/cache keys."""
    return json.dumps(
        value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False
    )


def _depth(value: Any) -> int:
    if isinstance(value, dict):
        return 1 + max((_depth(item) for item in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_depth(item) for item in value), default=0)
    return 0


def tool_arguments(text: str) -> Any:
    if not text.strip():
        return {}
    try:
        value = json.loads(text, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
        return value if _depth(value) <= MAX_ARGUMENT_DEPTH else text
    except (ValueError, RecursionError):
        return text


def replayed_arguments(value: Any) -> dict:
    if isinstance(value, dict):
        return value
    return {"INVALID_JSON": value if isinstance(value, str) else dumps(value)}


def integer(value: Any) -> int | None:
    return value if type(value) is int and 0 <= value <= 2**64 - 1 else None


def optional_counts(**values: Any) -> dict:
    return {key: count for key, value in values.items() if (count := integer(value)) is not None}


def stop(kind: str, mapping: dict[str, str]) -> dict:
    return {"kind": mapping[kind]} if kind in mapping else {"kind": "other", "reason": kind}


def protocol_error(message: str) -> GearFifthError:
    return GearFifthError("provider_protocol", message, False)


def too_large(subject: str, limit: int) -> GearFifthError:
    unit = (
        f"{limit // (1024 * 1024)} MiB"
        if limit % (1024 * 1024) == 0
        else (f"{limit // 1024} KiB" if limit % 1024 == 0 else f"{limit} bytes")
    )
    return protocol_error(f"{subject} is larger than the limit of {unit}")


UNREADABLE = "the server sent a reply Gear Fifth could not read"


def parse_event(data: str, provider: str = "provider") -> dict:
    try:
        parsed = json.loads(data)
    except (ValueError, RecursionError):
        raise protocol_error(f"{UNREADABLE}: a {provider} event is not valid JSON") from None
    if not isinstance(parsed, dict):
        raise protocol_error(
            f"{UNREADABLE}: a {provider} event is {kind_of(parsed)}, not an object"
        )
    return parsed


class Opt:
    """A shape that may also be null."""

    def __init__(self, shape: Any) -> None:
        self.shape = shape


class Either:
    """A shape that matches any one of several shapes."""

    def __init__(self, *shapes: Any) -> None:
        self.shapes = shapes


# A field whose value Gear Fifth checks itself, or does not read.
ANY = object()
_EXPECTED = {str: "text", int: "a whole number", bool: "true or false", float: "a number"}


def kind_of(value: Any) -> str:
    """A value's JSON kind, in words."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "true or false"
    if isinstance(value, (int, float)):
        return "a number"
    if isinstance(value, str):
        return "text"
    if isinstance(value, list):
        return "a list"
    if isinstance(value, dict):
        return "an object"
    return "a value"


def _expected(shape: Any) -> str:
    if isinstance(shape, Opt):
        return _expected(shape.shape) + " or null"
    if isinstance(shape, Either):
        return " or ".join(_expected(item) for item in shape.shapes)
    if isinstance(shape, dict):
        return "an object"
    if isinstance(shape, list):
        return "a list"
    return _EXPECTED.get(shape, "a value")


def _top_matches(value: Any, shape: Any) -> bool:
    if isinstance(shape, Opt):
        return value is None or _top_matches(value, shape.shape)
    if isinstance(shape, Either):
        return any(_top_matches(value, item) for item in shape.shapes)
    if shape is ANY:
        return True
    if isinstance(shape, dict):
        return isinstance(value, dict)
    if isinstance(shape, list):
        return isinstance(value, list)
    if shape is int:
        return type(value) is int
    if shape is float:
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if shape is bool:
        return isinstance(value, bool)
    return isinstance(value, shape) and not isinstance(value, bool)


def _mismatch(value: Any, shape: Any, where: str) -> tuple[str, Any, str] | None:
    if shape is ANY or isinstance(shape, Opt) and value is None:
        return None
    if isinstance(shape, Opt):
        return _mismatch(value, shape.shape, where)
    if isinstance(shape, Either):
        for item in shape.shapes:
            if _top_matches(value, item):
                return _mismatch(value, item, where)
        return where, value, _expected(shape)
    if not _top_matches(value, shape):
        return where, value, _expected(shape)
    if isinstance(shape, dict):
        for key, inner in shape.items():
            if key in value:
                found = _mismatch(value[key], inner, f"{where}.{key}" if where else key)
                if found:
                    return found
    elif isinstance(shape, list):
        for index, item in enumerate(value):
            found = _mismatch(item, shape[0], f"{where}[{index}]")
            if found:
                return found
    return None


def unreadable(source: str, field: str, value: Any, expected: str) -> GearFifthError:
    """The plain error for a reply field of the wrong kind, naming the field."""
    return protocol_error(
        f"{UNREADABLE}: {field} in a {source} is {kind_of(value)}, not {expected}"
    )


def check_shape(value: Any, shape: Any, source: str) -> None:
    """Refuse a reply part whose fields Gear Fifth reads are of the wrong kind.

    ``shape`` is a dict of field shapes (fields not named are not read), a
    one-item list for a list, a type, ``Opt``, ``Either`` or ``ANY``.
    """
    found = _mismatch(value, shape, "")
    if found:
        field, wrong, expected = found
        raise unreadable(source, field or "the reply", wrong, expected)


def own_fault(error: BaseException) -> GearFifthError:
    """An error of Gear Fifth's own while it read a reply: kept in a crash record, said so.

    The adapters check every field they read, so an exception that escapes them is
    a defect in Gear Fifth, not something the server did.
    """
    from gearfifth.crash import write_record

    try:
        where = f"details are in {write_record(error, 'model-adapter')}"
    except (OSError, GearFifthError):
        where = "no crash record could be saved"
    return GearFifthError(
        "internal",
        "Gear Fifth could not read the reply because of an error of its own "
        f"({type(error).__name__}); {where}; please report it",
        False,
    )


def text_of(value: Any) -> str:
    """An error message field as text, whatever kind of value the server sent."""
    if isinstance(value, str):
        return value
    if value is None:
        return ""
    try:
        return json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError):
        return ""


def context_overflow(code: str | None, message: str) -> bool:
    return code in (
        "context_length_exceeded",
        "exceed_context_size_error",
    ) or message.lstrip().lower().startswith(
        (
            "prompt is too long",
            "input length and `max_tokens` exceed context limit",
            "this model's maximum context length",
            "this endpoint's maximum context length",
            "your input exceeds the context window",
        )
    )


def thinking_mismatch(message: str) -> bool:
    return re.sub(r"^messages\.[0-9]+\.content\.[0-9]+: ", "", message.lstrip()).startswith(
        "Invalid `signature` in `thinking` block. The block is bound to a different conversation."
    )


def shorten(text: str) -> str:
    text = text.strip()
    return text[:500] + "…" if len(text) > 500 else text


def page_words(text: str) -> str | None:
    """The words of a web page that a server, proxy or gateway sent instead of a reply:
    its title, or else its text without markup, on one line. None when ``text`` is not
    a page, so that the server's own text is shown as it is."""
    if text.lstrip()[:1] != "<":
        return None
    title = re.search(r"<title[^>]*>(.*?)</title>", text, re.IGNORECASE | re.DOTALL)
    words = title.group(1) if title else re.sub(r"<!--.*?-->|<[^>]*>", " ", text, flags=re.DOTALL)
    return " ".join(html.unescape(words).split())


def redact_error(error: GearFifthError, key: str | None) -> GearFifthError:
    key = (key or "").strip()
    message = error.message
    if key:
        if message.endswith("…"):
            text = message[:-1]
            for length in range(min(len(key) - 1, len(text)), 0, -1):
                if text.endswith(key[:length]):
                    text = text[:-length] + "<redacted>"
                    break
            message = text + "…"
        message = message.replace(key, "<redacted>")
    return GearFifthError(
        error.code,
        message,
        error.retryable,
        error.details,
        side_effect=error.side_effect,
        retry_after_ms=error.retry_after_ms,
    )


# Values that this process never writes to a session journal, an export or a crash
# record, such as the API key a connection sends. Shorter values are not hidden:
# they could match parts of ordinary words.
MIN_HIDDEN_LENGTH = 16
MAX_HIDDEN = 64
_recent: tuple[str, ...] = ()  # the newest MAX_HIDDEN values, oldest first
_hidden: tuple[str, ...] = ()  # the same values, longest first


def hide_in_records(value: str | None) -> None:
    """Keep ``value`` out of the records this process writes, as ``<redacted>``.

    Values shorter than ``MIN_HIDDEN_LENGTH`` characters are left alone.
    """
    global _recent, _hidden
    value = (value or "").strip()
    if len(value) >= MIN_HIDDEN_LENGTH and (not _recent or _recent[-1] != value):
        _recent = (*(item for item in _recent if item != value), value)[-MAX_HIDDEN:]
        # Longest first, so that a value that holds another is hidden whole.
        _hidden = tuple(sorted(_recent, key=len, reverse=True))


def hidden_values() -> tuple[str, ...]:
    """The values that ``redact_records`` replaces."""
    return _hidden


def redact_records(value: Any) -> Any:
    """``value``, text or lists and dicts that hold text, with each hidden value
    replaced by ``<redacted>``; the original is not changed."""
    hidden = _hidden
    return _redacted(value, hidden) if hidden else value


def _redacted(value: Any, hidden: tuple[str, ...]) -> Any:
    if isinstance(value, str):
        for secret in hidden:
            if secret in value:
                value = value.replace(secret, "<redacted>")
        return value
    if isinstance(value, list):
        return [_redacted(item, hidden) for item in value]
    if isinstance(value, tuple):
        return tuple(_redacted(item, hidden) for item in value)
    if isinstance(value, dict):
        return {_redacted(name, hidden): _redacted(item, hidden) for name, item in value.items()}
    return value


def retry_after_ms(value: str | None) -> int | None:
    if value is None:
        return None
    value = value.strip()
    if re.fullmatch(r"[0-9]{1,20}", value):
        return min(int(value) * 1000, 2**64 - 1)
    if not re.fullmatch(
        r"[A-Z][a-z]{2}, [0-9]{2} [A-Z][a-z]{2} [0-9]{4} [0-9]{2}:[0-9]{2}:[0-9]{2} GMT", value
    ):
        return None
    try:
        delay = (parsedate_to_datetime(value) - datetime.now(timezone.utc)).total_seconds()
        return int(delay * 1000) if delay > 0 else None
    except (ValueError, OverflowError):
        return None


_TOOL_MARKUP = re.compile(
    r"<tool_call>|<\|tool_call|<\|tool_calls_section_begin\|>|<｜tool▁calls|"
    r"<\|python_tag\|>|\[TOOL_CALLS\]|\[TOOL_REQUEST\]|<function=|to=functions\."
)
_TOOL_JSON = re.compile(
    r"\{\s*\"name\"\s*:\s*\"([A-Za-z0-9_.:-]{1,128})\"\s*,\s*\"(?:arguments|parameters)\"\s*:"
)


def looks_like_tool_markup(text: str, tool_names: Collection[str] | None = None) -> bool:
    """True when reply text contains a tool call written as text instead of tool_calls.

    Chat-template tokens count anywhere. The plain JSON form also appears in
    ordinary answers that show an example, so with ``tool_names`` it counts only
    when it names one of the tools the request offered.
    """
    if not text:
        return False
    head = text[: 64 * 1024]
    if _TOOL_MARKUP.search(head):
        return True
    return any(
        tool_names is None or found.group(1) in tool_names for found in _TOOL_JSON.finditer(head)
    )


def _auth_meaning(status: int, context: dict) -> str:
    where = f" at {context['endpoint']}" if context.get("endpoint") else ""
    variable = context.get("key_variable")
    headers = context.get("header_variables") or ()
    if not context.get("key_sent") and not headers:
        return (
            f"the provider{where} asks for an API key, but this connection sends none; "
            "set api_key_env to the name of the variable that holds the key"
        )
    service = context.get("key_service")
    if service:
        return (
            f"the provider{where} did not accept the saved key for {service}"
            + (" or its permissions" if status == 403 else "")
            + f"; run gearfifth connect {service} to replace it"
        )
    if variable:
        return f"the provider{where} rejected the key in {variable}" + (
            " or its permissions" if status == 403 else ""
        )
    if headers:
        # A gateway may take its credential in a header read from headers_env.
        return f"the provider{where} rejected the credentials in {', '.join(headers)}" + (
            " or their permissions" if status == 403 else ""
        )
    return f"the provider{where} rejected the API key or its permissions"


def status_error(
    status: int, body: str, retry_after: str | None = None, context: dict | None = None
) -> GearFifthError:
    """Classify an HTTP error reply.

    ``context`` may hold ``endpoint``, ``key_variable``, ``key_service`` (the
    service whose saved key was sent), ``key_sent`` and ``header_variables`` so
    that a key error names the address and where the key came from, never a value.
    The reply's own text stays last, where ``redact_error`` can hide a key that
    the shortening cut in two.
    """
    try:
        value = json.loads(body)
    except (ValueError, RecursionError):
        value = {}
    value = value if isinstance(value, dict) else {}
    error = value.get("error")
    details = error if isinstance(error, dict) else {}
    message = details.get(
        "message", error if isinstance(error, str) else value.get("message", body)
    )
    message = message if isinstance(message, str) else body
    # A page in place of an error body is shown by its words, never its markup.
    page = page_words(message) if message is body else None
    detail = shorten(message if page is None else page) or "(no details)"
    code = details.get("code") if isinstance(details.get("code"), str) else details.get("type")
    if status == 400 and context_overflow(code, detail):
        kind, meaning = (
            "provider_context_too_long",
            "the conversation is larger than the model's context window",
        )
    elif status == 400 and thinking_mismatch(detail):
        kind, meaning = (
            "provider_thinking_mismatch",
            "the provider refused earlier thinking, because the conversation before it changed",
        )
    elif status in (401, 403):
        kind = "provider_auth"
        meaning = (
            _auth_meaning(status, context)
            if context is not None
            else "the provider rejected the API key or its permissions; check its environment variable"
        )
    elif status == 408:
        kind, meaning = "provider_network", "the provider timed out"
    elif status == 429:
        kind, meaning = (
            "provider_rate_limited",
            "the provider's rate limit was reached; wait a little, then try again",
        )
    elif status == 501:
        # The server does not implement the request: sending it again cannot help.
        kind, meaning = (
            "provider_bad_request",
            "the server does not support this request; check --endpoint and the server's API",
        )
    elif 500 <= status <= 599:
        kind, meaning = (
            "provider_overloaded",
            "the provider had a problem on its side; try again later",
        )
    elif 400 <= status <= 499:
        kind, meaning = "provider_bad_request", "the provider rejected the request"
        if status == 404:
            where = f" at {context['endpoint']}" if context and context.get("endpoint") else ""
            meaning = (
                f"the provider{where} does not know this model or address; "
                "check --model and --endpoint"
            )
        elif status == 413:
            meaning = "the request was too large for the provider"
    else:
        kind, meaning = "provider_protocol", "the provider sent an unexpected reply"
    return GearFifthError(
        kind, f"{meaning} (HTTP {status}): {detail}", retry_after_ms=retry_after_ms(retry_after)
    )


def cancelled() -> GearFifthError:
    return GearFifthError("cancelled", "the model request was cancelled")


async def cancellable(operation: Awaitable[T], cancel: asyncio.Event | None) -> T:
    """Await work while promptly closing it when the caller's cancellation event fires."""
    if cancel is None:
        return await operation
    task = asyncio.ensure_future(operation)
    signal = asyncio.create_task(cancel.wait())
    try:
        done, _ = await asyncio.wait((task, signal), return_when=asyncio.FIRST_COMPLETED)
        if signal in done:
            raise cancelled()
        return await task
    finally:
        for pending in (task, signal):
            if not pending.done():
                pending.cancel()
        await asyncio.gather(task, signal, return_exceptions=True)
