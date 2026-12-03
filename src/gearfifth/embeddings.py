"""Embedding models on the user's own model server, on this computer only.

Docs mode can search by meaning when a model server that the user already
configured offers an embedding model. This module finds such a model, asks it
for vectors and, for the evaluation, asks a local reranker to order passages.
It never starts a server, never downloads a model and never uses a hosted or
remote service: every address must be a loopback address, and a model that
Ollama routes to another host (``remote_host``) is never chosen.

How each runtime is asked (checked against its public documentation, 2026-11-22):

- **Ollama.** ``GET /api/tags`` lists the models; a row with ``remote_host`` runs
  elsewhere and is skipped. ``POST /api/show`` gives ``capabilities``, which hold
  ``"embedding"`` for an embedding model. ``POST /api/embed`` takes ``model``,
  ``input`` (a list) and ``truncate``; Gear Fifth sends ``truncate: false``, so
  a text too long for the model fails visibly instead of being cut. The reply
  has ``embeddings`` (L2-normalised) and ``prompt_eval_count``, the input tokens.
  (docs.ollama.com/api/tags, /api-reference/show-model-details, /api/embed,
  /capabilities/embeddings; ollama/types/model/capability.go; ollama/api/types.go)
- **LM Studio.** ``GET /api/v1/models`` lists rows whose ``type`` is ``"llm"``,
  ``"embedding"`` or ``"decision"``; ``loaded_instances`` says whether one is
  loaded. Vectors come from the OpenAI-compatible ``POST /v1/embeddings``.
  (lmstudio.ai/docs/developer/rest/list, /openai-compat/embeddings)
- **llama.cpp server.** ``POST /v1/embeddings`` works when the model's pooling is
  not ``none``; vectors are normalised. Its model lists do not say whether a
  model embeds, so only a model whose name is a known embedding model is
  offered. ``POST /v1/rerank`` with ``query``, ``documents`` and ``top_n`` answers
  ``results`` of ``{index, relevance_score}`` when started with ``--rerank``.
  (ggml-org/llama.cpp tools/server/README.md)
- **vLLM, and other OpenAI-compatible servers.** One model per server:
  ``GET /v1/models`` names it, and a known embedding model's name is offered.
  ``/v1/embeddings`` replies with ``data[].embedding``, ``data[].index`` and
  ``usage.prompt_tokens``; ``/v1/rerank`` replies as llama.cpp's.
  (docs.vllm.ai/en/latest/models/pooling_models/, .../embed/, .../scoring/;
  OpenAI's embeddings reference, which LM Studio links to)

Every request is bounded in time and in reply size, follows no redirect and
uses no proxy. A reply in another shape, of the wrong length or with vectors
of different sizes is an EmbeddingError with a plain reason, never a crash.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit

import httpx

from .network import is_loopback
from .protocol import GearFifthError

# Runtimes asked for embedding models, by the preset name of the configured server.
RUNTIMES = {
    "ollama": "Ollama",
    "lmstudio": "LM Studio",
    "llamacpp": "llama.cpp server",
    "vllm": "vLLM",
    "sglang": "SGLang",
}
LIST_SECONDS = 2.0  # per request while looking for a model
QUERY_SECONDS = 15.0  # one question's vector
BATCH_SECONDS = 120.0  # one batch of passages
BATCH = 32  # passages per request
MAX_REPLY_BYTES = 32 * 1024 * 1024
MAX_SHOWN = 32  # Ollama models asked for their capabilities


@dataclass(frozen=True)
class Family:
    """A known embedding model family and the text it expects (from its model card)."""

    name: str
    pattern: str
    query: str  # with {text}
    document: str  # with {context} and {text}


# In the order of preference of the design (G1 section 3.4): multilingual retrieval
# models first. A model whose family is unknown gets no prefixes.
FAMILIES = (
    Family(
        "embeddinggemma",
        r"embeddinggemma",
        "task: search result | query: {text}",
        "title: {context} | text: {text}",
    ),
    Family(
        "qwen3-embedding",
        r"qwen3-?embedding",
        "Instruct: Given a question, retrieve passages of the user's documents that answer "
        "it\nQuery:{text}",
        "{context}\n{text}",
    ),
    Family("bge-m3", r"bge-m3", "{text}", "{context}\n{text}"),
    Family(
        "nomic-embed-text",
        r"nomic-embed-text",
        "search_query: {text}",
        "search_document: {context}\n{text}",
    ),
    Family(
        "mxbai-embed-large",
        r"mxbai-embed",
        "Represent this sentence for searching relevant passages: {text}",
        "{context}\n{text}",
    ),
    Family(
        "snowflake-arctic-embed",
        r"snowflake-arctic-embed",
        "Represent this sentence for searching relevant passages: {text}",
        "{context}\n{text}",
    ),
    Family("e5", r"(^|[/_:-])(multilingual-)?e5-", "query: {text}", "passage: {context}\n{text}"),
    Family("granite-embedding", r"granite-embedding", "{text}", "{context}\n{text}"),
    Family("gte", r"(^|[/_:-])gte-", "{text}", "{context}\n{text}"),
    Family("all-minilm", r"all-minilm", "{text}", "{context}\n{text}"),
)
PLAIN = Family("", "", "{text}", "{context}\n{text}")


def family_of(model: str) -> Family | None:
    lowered = model.lower()
    if "rerank" in lowered:
        return None
    return next((family for family in FAMILIES if re.search(family.pattern, lowered)), None)


def _rank(model: str) -> int:
    family = family_of(model)
    return FAMILIES.index(family) if family else len(FAMILIES)


@dataclass(frozen=True)
class Embedder:
    """One embedding model on a server on this computer."""

    runtime: str  # a key of RUNTIMES
    endpoint: str  # the configured address, such as http://127.0.0.1:11434/v1
    model: str  # the name the server knows it by
    key: str  # what stored vectors belong to; a changed key means new vectors
    family: str = ""  # a Family name, or "" for none known
    loaded: bool = True

    @property
    def server(self) -> str:
        return RUNTIMES.get(self.runtime, f"the model server at {_host(self.endpoint)}")

    @property
    def label(self) -> str:
        """As the user reads it: "embeddinggemma on Ollama"."""
        return f"{self.model.removesuffix(':latest')} on {self.server}"

    @property
    def offer(self) -> str:
        """The line that offers this model: what it is and where it runs."""
        line = f"Search by meaning can use {self.label} (this computer)"
        if self.runtime == "lmstudio" and not self.loaded:
            # LM Studio loads a model on its first request, and may unload another.
            line += "; LM Studio loads it on first use, which may unload your chat model"
        return line + "."

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, value) -> Embedder | None:
        """An embedder saved with an index, or None when the record is not one."""
        if not isinstance(value, dict):
            return None
        fields = ("runtime", "endpoint", "model", "key")
        if not all(isinstance(value.get(field), str) and value[field] for field in fields):
            return None
        try:
            local_root(value["endpoint"])
        except GearFifthError:
            return None
        return cls(
            value["runtime"],
            value["endpoint"],
            value["model"],
            value["key"],
            str(value.get("family") or ""),
            bool(value.get("loaded", True)),
        )

    def query_text(self, text: str) -> str:
        return _family(self.family).query.format(text=text)

    def document_text(self, context: str, text: str) -> str:
        return _family(self.family).document.format(context=context or "none", text=text)


def _family(name: str) -> Family:
    return next((family for family in FAMILIES if family.name == name), PLAIN)


@dataclass(frozen=True)
class Embedded:
    vectors: list[list[float]]
    tokens: int | None  # input tokens as the server reported them; None when it did not


class EmbeddingError(GearFifthError):
    """The embedding server could not give vectors; ``reason`` says why in plain words."""

    def __init__(self, reason: str, *, too_long: bool = False):
        super().__init__("embedding_unavailable", reason)
        self.reason = reason
        self.too_long = too_long


def _host(endpoint: str) -> str:
    try:
        parsed = urlsplit(endpoint)
        return f"{parsed.hostname}:{parsed.port}" if parsed.port else str(parsed.hostname)
    except ValueError:
        return endpoint


def local_root(endpoint: str) -> str:
    """The server's root URL (without /v1); refuses any address not on this computer."""
    try:
        parsed = urlsplit(endpoint)
        host = parsed.hostname or ""
        _ = parsed.port  # a malformed port raises here
    except ValueError:
        raise GearFifthError("invalid_arguments", f"{endpoint} is not a valid address") from None
    if parsed.scheme not in ("http", "https") or not is_loopback(host):
        raise GearFifthError(
            "policy_denied",
            f"{endpoint} is not on this computer; search by meaning uses only a model "
            "server on this computer",
        )
    root = endpoint.rstrip("/")
    return root[:-3] if root.endswith("/v1") else root


def _client(timeout: float, transport=None) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=timeout, follow_redirects=False, trust_env=False, transport=transport
    )


async def _request(client, method: str, url: str, body=None) -> tuple[int, object, str]:
    """(status, parsed JSON or None, a short error text) of one bounded request."""
    request = client.build_request(method, url, json=body)
    response = await client.send(request, stream=True)
    try:
        content = bytearray()
        async for chunk in response.aiter_bytes():
            content.extend(chunk)
            if len(content) > MAX_REPLY_BYTES:
                return response.status_code, None, "a reply larger than 32 MB"
        try:
            data = json.loads(content.decode("utf-8"))
        except (UnicodeError, ValueError, RecursionError):
            return response.status_code, None, ""
        detail = ""
        if not response.is_success and isinstance(data, dict):
            error = data.get("error")
            if isinstance(error, dict):
                error = error.get("message")
            detail = str(error or data.get("detail") or "")[:200]
        return response.status_code, data, detail
    finally:
        await response.aclose()


async def _bounded(work, cancel: asyncio.Event | None):
    """Await ``work`` unless cancel is set first; then it is stopped and cancelled raises."""
    if cancel is None:
        return await work
    task = asyncio.ensure_future(work)
    stopper = asyncio.ensure_future(cancel.wait())
    try:
        await asyncio.wait({task, stopper}, return_when=asyncio.FIRST_COMPLETED)
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise GearFifthError("cancelled", "Stopped")
        return task.result()
    finally:
        stopper.cancel()
        await asyncio.gather(stopper, return_exceptions=True)


# --------------------------------------------------------------- finding a model


async def find(config: dict, *, transport=None, timeout: float = LIST_SECONDS) -> Embedder | None:
    """The best embedding model on a configured model server on this computer, or None.

    Only servers the configuration names are asked (the session's and those under
    [providers]), only of the kinds in RUNTIMES, and only at loopback addresses;
    nothing is asked of a hosted service or of a server whose kind is not known.
    A server that does not answer is skipped.
    """
    from .model_setup import configured_servers

    found: list[Embedder] = []
    seen = set()
    for server in configured_servers(config).values():
        try:
            local_root(server.endpoint)
        except GearFifthError:
            continue
        # A server of a kind not known here might be anything; it is not asked.
        if server.endpoint in seen or server.preset not in RUNTIMES:
            continue
        seen.add(server.endpoint)
        runtime = server.preset
        try:
            found.extend(
                await models(runtime, server.endpoint, transport=transport, timeout=timeout)
            )
        except (httpx.HTTPError, OSError, GearFifthError, ValueError):
            continue
    if not found:
        return None
    return min(found, key=lambda model: (not model.loaded, _rank(model.model), model.model))


async def models(runtime: str, endpoint: str, *, transport=None, timeout=LIST_SECONDS):
    """The embedding models one server on this computer offers."""
    root = local_root(endpoint)
    async with _client(timeout, transport) as client:
        if runtime == "ollama":
            return await _ollama(client, root, endpoint)
        if runtime == "lmstudio":
            return await _lmstudio(client, root, endpoint)
        return await _named(client, root, endpoint, runtime)


async def _ollama(client, root: str, endpoint: str) -> list[Embedder]:
    _, tags, _ = await _request(client, "GET", root + "/api/tags")
    rows = tags.get("models") if isinstance(tags, dict) else None
    result = []
    for row in (rows if isinstance(rows, list) else [])[:MAX_SHOWN]:
        if not isinstance(row, dict) or not isinstance(row.get("name"), str):
            continue
        if row.get("remote_host") or row.get("remote_model"):
            continue  # runs on another host
        name = row["name"]
        _, shown, _ = await _request(client, "POST", root + "/api/show", {"model": name})
        if not isinstance(shown, dict) or shown.get("remote_host") or shown.get("remote_model"):
            continue
        capabilities = shown.get("capabilities")
        if not isinstance(capabilities, list) or "embedding" not in capabilities:
            continue
        digest = row.get("digest") if isinstance(row.get("digest"), str) else ""
        family = family_of(name)
        result.append(
            Embedder(
                "ollama",
                endpoint,
                name,
                f"ollama/{name}" + (f"@{digest[:16]}" if digest else ""),
                family.name if family else "",
            )
        )
    return result


async def _lmstudio(client, root: str, endpoint: str) -> list[Embedder]:
    _, data, _ = await _request(client, "GET", root + "/api/v1/models")
    rows = data.get("models") if isinstance(data, dict) else None
    result = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or row.get("type") != "embedding":
            continue
        key = row.get("key")
        if not isinstance(key, str) or not key:
            continue
        family = family_of(key)
        loaded = bool([item for item in row.get("loaded_instances") or [] if item])
        result.append(
            Embedder(
                "lmstudio",
                endpoint,
                key,
                f"lmstudio/{key}",
                family.name if family else "",
                loaded,
            )
        )
    return result


async def _named(client, root: str, endpoint: str, runtime: str) -> list[Embedder]:
    """A server whose model list does not say which models embed: known names only."""
    _, data, _ = await _request(client, "GET", root + "/v1/models")
    rows = data.get("data") if isinstance(data, dict) else None
    result = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict) or not isinstance(row.get("id"), str):
            continue
        family = family_of(row["id"])
        if family is None:
            continue
        status = row.get("status")
        loaded = not isinstance(status, dict) or status.get("value") in (None, "loaded")
        result.append(
            Embedder(runtime, endpoint, row["id"], f"{runtime}/{row['id']}", family.name, loaded)
        )
    return result


# ------------------------------------------------------------------ vectors


async def embed(
    embedder: Embedder,
    texts: list[str],
    *,
    timeout: float = BATCH_SECONDS,
    transport=None,
    cancel: asyncio.Event | None = None,
) -> Embedded:
    """Vectors for texts (already formatted with the family's prefix), in order.

    Raises EmbeddingError with a plain reason when the server does not answer in
    time, refuses, or replies in another shape; ``too_long`` is set when the
    server said a text is longer than the model takes.
    """
    root = local_root(embedder.endpoint)
    if embedder.runtime == "ollama":
        url, body = (
            root + "/api/embed",
            {"model": embedder.model, "input": texts, "truncate": False},
        )
    else:
        url, body = root + "/v1/embeddings", {"model": embedder.model, "input": texts}
    name = embedder.server

    async def ask():
        async with _client(timeout, transport) as client:
            return await _request(client, "POST", url, body)

    try:
        status, data, detail = await _bounded(asyncio.wait_for(ask(), timeout), cancel)
    except TimeoutError:
        raise EmbeddingError(f"{name} did not answer within {timeout:g} s") from None
    except (httpx.HTTPError, OSError) as error:
        raise EmbeddingError(
            f"{name} did not answer at {_host(embedder.endpoint)} ({type(error).__name__})"
        ) from None
    if status != 200:
        too_long = status in (400, 413, 500) and bool(
            re.search(r"context|too long|exceeds|maximum|length", detail, re.IGNORECASE)
        )
        raise EmbeddingError(
            f"{name} answered HTTP {status}" + (f": {detail}" if detail else ""), too_long=too_long
        )
    vectors, tokens = _parse(embedder.runtime, data, len(texts), name)
    return Embedded(vectors, tokens)


def _parse(runtime: str, data, count: int, name: str) -> tuple[list[list[float]], int | None]:
    def shape(detail: str) -> EmbeddingError:
        return EmbeddingError(f"{name} sent a reply in another shape ({detail})")

    if not isinstance(data, dict):
        raise shape("not a JSON object")
    if runtime == "ollama":
        rows = data.get("embeddings")
        tokens = data.get("prompt_eval_count")
    else:
        items = data.get("data")
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise shape("no data list")
        indexed = sorted(
            items, key=lambda item: item.get("index") if type(item.get("index")) is int else 0
        )
        rows = [item.get("embedding") for item in indexed]
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        tokens = usage.get("prompt_tokens")
    if not isinstance(rows, list):
        raise shape("no vectors")
    if len(rows) != count:
        raise shape(f"{len(rows)} vectors for {count} texts")
    from .docstore.vectors import unit

    vectors = []
    for row in rows:
        try:
            vectors.append(unit(row))
        except ValueError as error:
            raise shape(str(error)) from None
    if len({len(vector) for vector in vectors}) > 1:
        raise shape("vectors of different sizes in one reply")
    if type(tokens) is not int or tokens < 0:
        tokens = None
    return vectors, tokens


# ------------------------------------------------------------------ reranking


@dataclass(frozen=True)
class Reranker:
    """A reranking model on a llama.cpp or vLLM server on this computer."""

    endpoint: str
    model: str


async def rerank(
    reranker: Reranker,
    question: str,
    documents: list[str],
    *,
    timeout: float = QUERY_SECONDS,
    transport=None,
) -> list[tuple[int, float]]:
    """(index into documents, relevance) for every document, most relevant first."""
    root = local_root(reranker.endpoint)
    body = {
        "model": reranker.model,
        "query": question,
        "documents": documents,
        "top_n": len(documents),
    }

    async def ask():
        async with _client(timeout, transport) as client:
            return await _request(client, "POST", root + "/v1/rerank", body)

    try:
        status, data, detail = await asyncio.wait_for(ask(), timeout)
    except TimeoutError:
        raise EmbeddingError(f"the reranker did not answer within {timeout:g} s") from None
    except (httpx.HTTPError, OSError) as error:
        raise EmbeddingError(f"the reranker did not answer ({type(error).__name__})") from None
    if status != 200:
        raise EmbeddingError(
            f"the reranker answered HTTP {status}" + (f": {detail}" if detail else "")
        )
    results = data.get("results") if isinstance(data, dict) else None
    if not isinstance(results, list):
        raise EmbeddingError("the reranker sent a reply in another shape (no results)")
    ranked = []
    for item in results:
        index = item.get("index") if isinstance(item, dict) else None
        score = item.get("relevance_score") if isinstance(item, dict) else None
        if (
            type(index) is not int
            or not 0 <= index < len(documents)
            or type(score) not in (int, float)
            or not math.isfinite(score)
        ):
            raise EmbeddingError("the reranker sent a reply in another shape (a bad result)")
        ranked.append((index, float(score)))
    return sorted(ranked, key=lambda item: -item[1])
