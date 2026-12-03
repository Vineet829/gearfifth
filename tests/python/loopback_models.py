"""A scripted loopback HTTP server that imitates model servers' documented replies.

Tests give it routes: ``(method, path) -> handler``. A handler receives the parsed
request and returns ``(status, body)``, or an awaitable of it for an answer that
takes a while, where a dict body is sent as JSON and a list of dicts is sent as
a Server-Sent Events stream ending in ``[DONE]``. Every request is recorded with
its headers and JSON body. Nothing leaves the machine: the server listens on
127.0.0.1 only. ``served_in_thread`` runs servers on a loop of their own, for a
test that drives a terminal from blocking code.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import threading
from contextlib import contextmanager
from dataclasses import dataclass, field
from urllib.parse import parse_qs


class Ndjson(list):
    """A reply sent as newline-delimited JSON, as Ollama's own routes stream."""


@dataclass
class Seen:
    method: str
    path: str
    headers: dict
    body: object
    query: str = ""


@dataclass
class ModelServer:
    routes: dict
    requests: list[Seen] = field(default_factory=list)
    server: asyncio.AbstractServer | None = None

    async def __aenter__(self) -> "ModelServer":
        self.server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        return self

    async def __aexit__(self, *_) -> None:
        self.server.close()
        await self.server.wait_closed()

    @property
    def port(self) -> int:
        return self.server.sockets[0].getsockname()[1]

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def paths(self) -> list[str]:
        return [f"{seen.method} {seen.path}" for seen in self.requests]

    async def _serve(self, reader, writer) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            method, target, _ = lines[0].split(" ", 2)
            headers = {}
            for line in lines[1:]:
                if ":" in line:
                    name, value = line.split(":", 1)
                    headers[name.strip().lower()] = value.strip()
            raw = await reader.readexactly(int(headers.get("content-length", "0")))
            body = json.loads(raw) if raw else None
            path, _, query = target.partition("?")
            seen = Seen(method, path, headers, body, query)
            self.requests.append(seen)
            handler = self.routes.get((method, seen.path))
            answer = handler(seen) if handler else (404, {"error": "not found"})
            status, reply = await answer if inspect.isawaitable(answer) else answer
            if isinstance(reply, Ndjson):
                payload = b"".join(json.dumps(item).encode() + b"\n" for item in reply)
                kind = b"application/x-ndjson"
            elif isinstance(reply, list):
                payload = (
                    b"".join(b"data: " + json.dumps(item).encode() + b"\n\n" for item in reply)
                    + b"data: [DONE]\n\n"
                )
                kind = b"text/event-stream"
            else:
                payload, kind = json.dumps(reply).encode(), b"application/json"
            writer.write(
                f"HTTP/1.1 {status} X\r\nContent-Length: {len(payload)}\r\n".encode()
                + b"Content-Type: "
                + kind
                + b"\r\nConnection: close\r\n\r\n"
                + payload
            )
            await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError):
            pass
        finally:
            writer.close()


def reply(status: int, body):
    """A handler that always answers the same."""
    return lambda _seen: (status, body)


def model_list(names, **fields):
    """An OpenAI-style model list of ``names``; ``fields`` are added to every entry."""
    return reply(200, {"object": "list", "data": [{"id": name, **fields} for name in names]})


def held(status: int, body, release: threading.Event):
    """A handler that answers only once ``release`` is set, as a slow server does."""

    async def answer(_seen):
        while not release.is_set():
            await asyncio.sleep(0.02)
        return status, body

    return answer


@contextmanager
def served_in_thread(*route_sets):
    """Start one ``ModelServer`` per routes dict on a loop in a thread; yield them."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    servers = [ModelServer(routes) for routes in route_sets]
    try:
        for server in servers:
            asyncio.run_coroutine_threadsafe(server.__aenter__(), loop).result(5)
        yield servers
    finally:
        for server in servers:
            if server.server is not None:
                asyncio.run_coroutine_threadsafe(server.__aexit__(), loop).result(5)
        loop.call_soon_threadsafe(loop.stop)
        thread.join(5)
        loop.close()


def tokens_of(value) -> int:
    """The imitation's token count: one token for every 4 bytes of JSON."""
    return len(json.dumps(value, ensure_ascii=False).encode()) // 4


@dataclass
class OllamaImitation:
    """Ollama's own routes and its OpenAI-compatible chat route, as documented.

    The first request for the model loads it: with ``options.num_ctx`` when the
    request carries one, as only ``/api/chat`` can, else with ``default_window``
    (Ollama's 4,096 below 24 GiB of video memory), and never above ``trained``.
    A request with another window loads it again. ``/api/ps`` lists the loaded
    model with its window. Over the window the oldest messages are dropped, the
    system messages and the last message kept, with no error, as Ollama's
    ``server/prompt.go`` does.

    ``respond(kept, body)`` plays the model on the messages that were kept and
    returns ``text``, ``thinking`` and ``calls`` (``(name, arguments)`` pairs).
    Each request's options and kept messages are recorded.
    """

    respond: object
    model: str = "m"
    trained: int = 40960
    default_window: int = 4096
    thinking: dict | None = None
    capabilities: list = field(default_factory=lambda: ["completion", "tools"])
    loaded: int | None = None
    loads: int = 0
    truncated: int = 0
    options: list = field(default_factory=list)
    kept: list = field(default_factory=list)

    def routes(self) -> dict:
        return {
            ("GET", "/api/version"): reply(200, {"version": "0.40.17"}),
            ("POST", "/api/show"): self._show,
            ("GET", "/api/ps"): self._ps,
            ("POST", "/api/chat"): self._chat,
            ("POST", "/v1/chat/completions"): self._openai_chat,
        }

    def _show(self, seen):
        if seen.body.get("model") not in (self.model, self.model + ":latest"):
            return 404, {"error": f"model '{seen.body.get('model')}' not found"}
        shown = {
            "capabilities": self.capabilities,
            "model_info": {"general.architecture": "qwen3", "qwen3.context_length": self.trained},
            "parameters": "temperature 0.6\nnum_ctx 2048",
        }
        if self.thinking is not None:
            shown["thinking"] = self.thinking
        return 200, shown

    def _ps(self, _seen):
        if self.loaded is None:
            return 200, {"models": []}
        row = {"name": self.model + ":latest", "model": self.model + ":latest"}
        row.update(size=6_000_000_000, size_vram=6_000_000_000, context_length=self.loaded)
        return 200, {"models": [row]}

    def _load(self, window: int) -> None:
        window = min(window, self.trained)
        if window != self.loaded:
            self.loaded, self.loads = window, self.loads + 1

    def _fit(self, messages: list, tools) -> list:
        start = len(messages) - 1
        for index in range(len(messages) - 2, -1, -1):
            system = [item for item in messages[:index] if item["role"] == "system"]
            if tokens_of([system + messages[index:], tools]) > self.loaded:
                break
            start = index
        kept = [item for item in messages[:start] if item["role"] == "system"]
        kept += messages[start:]
        self.truncated += len(kept) < len(messages)
        self.kept.append(kept)
        return kept

    def _chat(self, seen):
        body = seen.body
        self.options.append(body.get("options"))
        self._load((body.get("options") or {}).get("num_ctx") or self.default_window)
        kept = self._fit(body["messages"], body.get("tools"))
        answer = self.respond(kept, body)
        lines = []
        if answer.get("thinking"):
            lines.append({"message": {"role": "assistant", "thinking": answer["thinking"]}})
        text = answer.get("text", "")
        for part in (text[: len(text) // 2], text[len(text) // 2 :]):
            if part:
                lines.append({"message": {"role": "assistant", "content": part}, "done": False})
        calls = [
            {"function": {"index": index, "name": name, "arguments": arguments}}
            for index, (name, arguments) in enumerate(answer.get("calls", ()))
        ]
        if calls:
            lines.append({"message": {"role": "assistant", "content": "", "tool_calls": calls}})
        lines.append(
            {
                "message": {"role": "assistant", "content": ""},
                "done": True,
                "done_reason": "stop",
                "prompt_eval_count": tokens_of([kept, body.get("tools")]),
                "eval_count": tokens_of(answer) + 1,
            }
        )
        return 200, Ndjson(lines)

    def _openai_chat(self, seen):
        body = seen.body
        self._load(self.default_window)
        kept = self._fit(body["messages"], body.get("tools"))
        answer = self.respond(kept, body)
        calls = [(name, json.dumps(arguments)) for name, arguments in answer.get("calls", ())]
        chunks = chat_chunks(
            text=answer.get("text", ""),
            reasoning=answer.get("thinking", ""),
            field="reasoning",
            calls=calls,
        )
        chunks[-1]["usage"] = {
            "prompt_tokens": tokens_of([kept, body.get("tools")]),
            "completion_tokens": tokens_of(answer) + 1,
        }
        return 200, chunks


def chat_chunks(*, text="", reasoning="", field="reasoning_content", calls=(), usage=True):
    """Chat Completions stream chunks with optional reasoning, tool calls and usage."""
    chunks = []
    if reasoning:
        chunks.append({"choices": [{"delta": {field: reasoning}}]})
    if text:
        chunks.append({"choices": [{"delta": {"content": text}}]})
    for index, (name, arguments) in enumerate(calls):
        chunks.append(
            {
                "choices": [
                    {
                        "delta": {
                            "tool_calls": [
                                {
                                    "index": index,
                                    "id": f"call_{index}",
                                    "function": {"name": name, "arguments": arguments},
                                }
                            ]
                        }
                    }
                ]
            }
        )
    chunks.append({"choices": [{"delta": {}, "finish_reason": "tool_calls" if calls else "stop"}]})
    if usage:
        chunks.append({"choices": [], "usage": {"prompt_tokens": 20, "completion_tokens": 5}})
    return chunks


# ------------------------------------------- local runtimes' discovery routes
#
# Each reply follows the runtime's own documentation or source, read 2026-11-21:
# Ollama's API reference (/api/version, /api/tags, /api/ps with size and
# size_vram, /api/show); llama.cpp's tools/server/README.md and server-http.cpp
# (router mode, and 503 "Loading model" on every route while a model loads);
# LM Studio's REST reference (GET /api/v1/models).

LOADING_MODEL = {"error": {"code": 503, "message": "Loading model", "type": "unavailable_error"}}


def ollama_routes(models=(), *, running=(), tools=True):
    """Ollama with ``models`` downloaded; ``running`` holds ``(name, context_length,
    size, size_vram)`` for each model in memory."""
    return {
        ("GET", "/api/version"): reply(200, {"version": "0.40.17"}),
        ("GET", "/api/tags"): reply(200, {"models": [{"name": name} for name in models]}),
        ("GET", "/api/ps"): reply(
            200,
            {
                "models": [
                    {
                        "name": name,
                        "model": name,
                        "context_length": window,
                        "size": size,
                        "size_vram": vram,
                    }
                    for name, window, size, vram in running
                ]
            },
        ),
        ("POST", "/api/show"): reply(
            200, {"capabilities": ["completion", *(["tools"] if tools else [])]}
        ),
    }


def llamacpp_loading():
    """llama-server while it loads its model: every route answers 503."""
    paths = ("/health", "/props", "/models", "/v1/models")
    routes = {("GET", path): reply(503, LOADING_MODEL) for path in paths}
    routes[("POST", "/v1/chat/completions")] = reply(503, LOADING_MODEL)
    return routes


def llamacpp_router(statuses, windows=None):
    """llama-server in router mode; ``statuses`` maps each model to its status value
    (loaded, loading, unloaded, sleeping, downloading). /props without a model is
    the router's own; with ?model= it is that loaded instance's."""
    windows = windows or {}

    def props(seen):
        query = parse_qs(seen.query)
        if "model" not in query:
            return 200, {"role": "router", "max_instances": 4, "models_autoload": True}
        model = query["model"][0]
        if statuses.get(model) != "loaded":
            return 503, LOADING_MODEL
        return 200, {"default_generation_settings": {"n_ctx": windows.get(model, 4096)}}

    listed = {
        "object": "list",
        "data": [
            {
                "id": name,
                "object": "model",
                "owned_by": "llamacpp",
                "status": {"value": value}
                if value == "unloaded"
                else {"value": value, "args": ["llama-server", "-ctx", "4096"]},
            }
            for name, value in statuses.items()
        ],
    }
    return {
        ("GET", "/props"): props,
        ("GET", "/models"): reply(200, listed),
        ("GET", "/v1/models"): reply(200, listed),
        ("GET", "/health"): reply(200, {"status": "ok"}),
    }


def lmstudio_routes(models=()):
    """LM Studio with ``models`` as ``(key, loaded window or None)``."""
    return {
        ("GET", "/api/v1/models"): reply(
            200,
            {
                "models": [
                    {
                        "type": "llm",
                        "key": key,
                        "loaded_instances": [{"id": key, "config": {"context_length": window}}]
                        if window
                        else [],
                    }
                    for key, window in models
                ]
            },
        )
    }


def stalled(release: threading.Event):
    """A handler that never answers until ``release`` is set, for probe deadlines."""
    return held(200, {}, release)
