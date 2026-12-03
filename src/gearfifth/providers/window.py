"""The context window a local server really runs with, and what to say when it is small.

Local runtimes load a model with a window of their own choosing, often far
below what the model was trained for, and some of them cut the conversation
without a word when it does not fit. Adapters read the window where the
runtime reports it, so that Gear Fifth can summarize in time and tell the user
the one setting that fixes a small window. Nothing here guesses: a runtime
that does not report its window leaves it unknown.

Every read is bounded, sends only the headers the adapter sends with its
requests, follows no redirect and never raises; a failure leaves the window
unknown.
"""

from __future__ import annotations

import asyncio
import json
from urllib.parse import urlencode

import httpx

from gearfifth.network import client_options
from gearfifth.protocol import GearFifthError
from gearfifth.providers.common import cancellable

# Below this, a Build-mode task does not fit: the first request alone is about
# 2,000 to 2,500 tokens, and one ordinary file read adds as much again.
MIN_WINDOW = 16_000
# The window the notice's fixes name, and the one Gear Fifth asks Ollama for.
SUGGESTED_WINDOW = 32_768
MAX_PROBE_BYTES = 4 * 1024 * 1024
PROBE_TIMEOUT = 5.0

LABELS = {
    "ollama": "Ollama",
    "llamacpp": "llama.cpp server",
    "lmstudio": "LM Studio",
    "vllm": "vLLM",
    "sglang": "SGLang",
    "mlx": "mlx-lm server",
}
# The one thing that gives each runtime a larger window, said as an instruction.
FIXES = {
    "ollama": f"start Ollama with OLLAMA_CONTEXT_LENGTH={SUGGESTED_WINDOW} ollama serve, or raise "
    "the context length in the Ollama app's settings",
    "llamacpp": f"start llama-server with -c {SUGGESTED_WINDOW}",
    "lmstudio": f"load the model in LM Studio again with a context length of {SUGGESTED_WINDOW}",
    "vllm": f"start vLLM with --max-model-len {SUGGESTED_WINDOW}",
    "sglang": f"start SGLang with --context-length {SUGGESTED_WINDOW}",
}


def positive(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= 2**32 - 1 else None


def root_url(base_url: str) -> str:
    """The server's address without the ``/v1`` of its OpenAI-compatible routes."""
    return base_url[:-3] if base_url.endswith("/v1") else base_url


def probe_client(url: str, transport: httpx.AsyncBaseTransport | None) -> httpx.AsyncClient:
    # A transport passed in owns the connection, so proxy settings would go around it.
    options = client_options(url) if transport is None else {"trust_env": False}
    return httpx.AsyncClient(
        timeout=PROBE_TIMEOUT, follow_redirects=False, transport=transport, **options
    )


async def read_json(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    headers: dict | None = None,
    body: dict | None = None,
    cancel: asyncio.Event | None = None,
) -> object:
    """One bounded JSON read; None for any failure, an error status or a redirect."""
    try:
        request = client.build_request(method, url, headers=headers or {}, json=body)
        response = await cancellable(client.send(request, stream=True), cancel)
        try:
            if not response.is_success:
                return None
            content = bytearray()
            chunks = response.aiter_bytes().__aiter__()
            while True:
                try:
                    chunk = await cancellable(anext(chunks), cancel)
                except StopAsyncIteration:
                    break
                content.extend(chunk)
                if len(content) > MAX_PROBE_BYTES:
                    return None
            return json.loads(content.decode("utf-8"))
        finally:
            await response.aclose()
    except (httpx.HTTPError, OSError, GearFifthError, ValueError, RecursionError):
        return None


def same_model(row: dict, model: str, keys=("name", "model")) -> bool:
    """A listed model is this one; Ollama lists ``m`` as ``m:latest``."""
    return any(row.get(key) in (model, model + ":latest") for key in keys)


def ollama_loaded(data: object, model: str) -> dict | None:
    """The ``/api/ps`` row of ``model`` while it is loaded, else None."""
    rows = data.get("models") if isinstance(data, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and same_model(row, model):
            return row
    return None


def _llamacpp_window(data: object, _model: str) -> int | None:
    settings = data.get("default_generation_settings") if isinstance(data, dict) else None
    return positive(settings.get("n_ctx")) if isinstance(settings, dict) else None


def _lmstudio_window(data: object, model: str) -> int | None:
    rows = data.get("models") if isinstance(data, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("key") != model:
            continue
        for instance in row.get("loaded_instances") or []:
            config = instance.get("config") if isinstance(instance, dict) else None
            if isinstance(config, dict) and positive(config.get("context_length")):
                return config["context_length"]
    return None


def _listed_window(data: object, model: str) -> int | None:
    rows = data.get("data") if isinstance(data, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("id") == model:
            for key in ("max_model_len", "context_length", "context_window"):
                if positive(row.get(key)):
                    return row[key]
    return None


def _ollama_window(data: object, model: str) -> int | None:
    row = ollama_loaded(data, model)
    return positive(row.get("context_length")) if row else None


# Where each runtime reports the window it runs with, relative to the root or the
# base URL, and how to find it in the reply.
PROBES = {
    "ollama": ("root", "/api/ps", _ollama_window),
    "llamacpp": ("root", "/props", _llamacpp_window),
    "lmstudio": ("root", "/api/v1/models", _lmstudio_window),
    "vllm": ("base", "/models", _listed_window),
    "sglang": ("base", "/models", _listed_window),
}


async def server_window(
    runtime: str | None,
    base_url: str,
    model: str,
    *,
    headers: dict | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    cancel: asyncio.Event | None = None,
) -> int | None:
    """The window ``runtime`` reports for ``model`` at ``base_url``, or None.

    Ollama and LM Studio report it only while the model is loaded; llama.cpp
    reports the window per request slot, vLLM and SGLang the longest prompt
    they accept. A runtime without a probe, such as mlx-lm, stays unknown.
    """
    window, _router = await window_probe(
        runtime, base_url, model, headers=headers, transport=transport, cancel=cancel
    )
    return window


async def window_probe(
    runtime: str | None,
    base_url: str,
    model: str,
    *,
    headers: dict | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    cancel: asyncio.Event | None = None,
) -> tuple[int | None, bool]:
    """As server_window, and whether the server is llama-server in router mode.

    In router mode (llama-server started without a model) the server's own /props
    has no window; ``/props?model=ID`` is that model's instance's, and with
    ``autoload=false`` asking never loads the model (tools/server/README.md). A
    model that is not loaded yet has no window to report.
    """
    probe = PROBES.get(runtime or "")
    if probe is None:
        return None, False
    where, path, find = probe
    url = (root_url(base_url) if where == "root" else base_url) + path
    router = False
    async with probe_client(url, transport) as client:
        data = await read_json(client, "GET", url, headers=headers, cancel=cancel)
        if runtime == "llamacpp" and isinstance(data, dict) and data.get("role") == "router":
            router = True
            query = urlencode({"model": model, "autoload": "false"})
            data = await read_json(client, "GET", f"{url}?{query}", headers=headers, cancel=cancel)
    try:
        return find(data, model), router
    except (AttributeError, TypeError, KeyError):
        return None, router


def tools_capability(shown: object) -> bool | None:
    """Whether Ollama's ``/api/show`` lists ``tools`` among a model's capabilities;
    None when it lists none."""
    capabilities = shown.get("capabilities") if isinstance(shown, dict) else None
    return "tools" in capabilities if isinstance(capabilities, list) else None


def _llamacpp_tools(data: object, _model: str) -> bool | None:
    """llama-server's ``/props``: ``chat_template_caps`` of the loaded model's template
    (``supports_tools`` and ``supports_tool_calls``, as tools/server/README.md and
    common/jinja/caps.cpp name them)."""
    caps = data.get("chat_template_caps") if isinstance(data, dict) else None
    if not isinstance(caps, dict):
        return None
    values = [caps.get("supports_tools"), caps.get("supports_tool_calls")]
    if False in values:
        return False
    return True if all(value is True for value in values) else None


def _lmstudio_tools(data: object, model: str) -> bool | None:
    """LM Studio's ``/api/v1/models``: ``capabilities.trained_for_tool_use`` of the model."""
    rows = data.get("models") if isinstance(data, dict) else None
    for row in rows if isinstance(rows, list) else []:
        if isinstance(row, dict) and row.get("key") == model:
            caps = row.get("capabilities")
            value = caps.get("trained_for_tool_use") if isinstance(caps, dict) else None
            return value if isinstance(value, bool) else None
    return None


# Where a runtime says whether a model makes tool calls: method, path from the
# root, and how to read the reply. Other runtimes do not say.
TOOL_PROBES = {
    "ollama": ("POST", "/api/show", lambda data, _model: tools_capability(data)),
    "llamacpp": ("GET", "/props", _llamacpp_tools),
    "lmstudio": ("GET", "/api/v1/models", _lmstudio_tools),
}


async def server_tools(
    runtime: str | None,
    base_url: str,
    model: str,
    *,
    headers: dict | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    cancel: asyncio.Event | None = None,
) -> bool | None:
    """Whether ``runtime`` at ``base_url`` reports tool calls for ``model``; None when it
    does not say, or the read fails."""
    probe = TOOL_PROBES.get(runtime or "")
    if probe is None:
        return None
    method, path, find = probe
    url = root_url(base_url) + path
    body = {"model": model} if method == "POST" else None
    async with probe_client(url, transport) as client:
        data = await read_json(client, method, url, headers=headers, body=body, cancel=cancel)
    try:
        return find(data, model)
    except (AttributeError, TypeError, KeyError):
        return None


def tokens(value: int) -> str:
    return f"{value:,}"


def small_window_notice(status: dict) -> str | None:
    """One line when the window in effect is below ``MIN_WINDOW``, with its fix.

    ``status`` is an adapter's ``window_status()``. Returns None when the window
    is unknown or large enough. The line names the one change that gives this
    runtime a larger window; Gear Fifth itself refuses nothing.
    """
    window = status.get("window")
    if not window or window >= MIN_WINDOW:
        return None
    head = (
        f"{status.get('label') or 'This model'} runs with a {tokens(window)}-token context "
        f"window; Gear Fifth works best with at least {tokens(MIN_WINDOW)} for tool work, so "
        "it will summarize the conversation often."
    )
    declared = status.get("declared") == window
    requested = status.get("requested")
    if requested is None:
        fix = FIXES.get(
            status.get("runtime") or "", f"run the server with a {SUGGESTED_WINDOW}-token window"
        )
        if declared:
            fix += f", then set context_window = {SUGGESTED_WINDOW} for this model"
        return f"{head} To fix it, {fix}."
    # On Ollama's own route Gear Fifth sets the window itself.
    if declared:
        return (
            f"{head} To fix it, remove context_window for this model from your configuration; "
            f"Gear Fifth then asks Ollama for {tokens(SUGGESTED_WINDOW)} tokens."
        )
    if status.get("trained") == window:
        return f"{head} The model was trained for only {tokens(window)} tokens; choose one with a larger window."
    return (
        f"{head} Ollama runs it with less than the {tokens(requested)} tokens Gear Fifth asked "
        "for; `ollama ps` shows the window it uses."
    )
