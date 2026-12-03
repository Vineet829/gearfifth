"""A deterministic imitation of local embedding servers, for tests on loopback only.

It answers the routes Gear Fifth uses, in the shapes the runtimes document:
Ollama's ``/api/tags``, ``/api/show`` and ``/api/embed``; LM Studio's
``/api/v1/models``; the OpenAI-compatible ``/v1/models``, ``/v1/embeddings``
and ``/v1/rerank`` of llama.cpp server and vLLM. Its "model" is a hashed bag of
words: each word (lower case, a plural "s" dropped) adds +1 or -1 to one of
DIMENSIONS numbers, chosen by a hash of the word. Its "reranker" counts the
question's words found in each document.

This proves the machinery, not the quality: the plumbing, the storage, the
fusion, the counting and every failure can be tested without a model, but a
bag of words knows no paraphrase, so scores measured with it say nothing about
a real embedding model. ``concepts`` maps chosen words to one shared word, so
that a test can tell a result found by meaning from one found by keywords; the
evaluation runs without it.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import re
from dataclasses import dataclass, field

from loopback_models import chat_chunks

DIMENSIONS = 128
# The text after these marks is what a family's prefix wraps (see gearfifth.embeddings).
_PREFIXES = re.compile(
    r"^(?:task: search result \| query: |title: .*? \| text: |search_query: |search_document: )",
    re.S,
)
_STOP = frozenset(
    "a an and are be by do does for how i in is it of on or the to what when which who".split()
)


def words(text: str, concepts: dict[str, str] | None = None) -> list[str]:
    found = []
    for word in re.findall(r"[^\W_]+", _PREFIXES.sub("", text).casefold()):
        if word in _STOP:
            continue
        if len(word) > 3 and word.endswith("s"):
            word = word[:-1]
        found.append((concepts or {}).get(word, word))
    return found


def vector(text: str, dimensions: int = DIMENSIONS, concepts=None) -> list[float]:
    values = [0.0] * dimensions
    for word in words(text, concepts):
        digest = hashlib.sha256(word.encode()).digest()
        position = int.from_bytes(digest[:4], "big") % dimensions
        values[position] += 1.0 if digest[4] & 1 else -1.0
    norm = math.sqrt(sum(value * value for value in values))
    if norm == 0:
        values[0], norm = 1.0, 1.0  # an empty text still gets a unit vector
    return [value / norm for value in values]


@dataclass
class Imitation:
    """What the imitation server does; tests change these between requests."""

    model: str = "embeddinggemma:latest"
    digest: str = "a" * 64
    dimensions: int = DIMENSIONS
    concepts: dict = field(default_factory=dict)
    # Failures: "shape" (no embeddings), "count" (one vector too few), "status" (HTTP 500),
    # "size" (vectors of dimensions // 2 numbers), or None.
    failure: str | None = None
    delay: float = 0.0  # seconds before each embedding reply
    tokens: bool = True  # report input token counts
    too_long: int | None = None  # refuse texts longer than this many characters
    remote: bool = False  # list the embedding model as one that runs on another host
    chat: object = None  # handler for /v1/chat/completions, or None for "Done."
    embedded: list = field(default_factory=list)  # every text asked for, in order

    # ------------------------------------------------------------------ helpers

    def _vectors(self, texts: list[str]) -> list[list[float]]:
        size = self.dimensions // 2 if self.failure == "size" else self.dimensions
        return [vector(text, size, self.concepts) for text in texts]

    async def _embedding(self, seen, shape: str):
        body = seen.body or {}
        texts = body.get("input")
        texts = [texts] if isinstance(texts, str) else list(texts or [])
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.failure == "status":
            return 500, {"error": "the imitation failed on purpose"}
        if self.too_long is not None and any(len(text) > self.too_long for text in texts):
            return 400, {"error": "the input length exceeds the context length"}
        self.embedded.extend(texts)
        vectors = self._vectors(texts)
        if self.failure == "count":
            vectors = vectors[:-1]
        count = sum(len(words(text)) for text in texts)
        if shape == "ollama":
            reply = {"model": body.get("model"), "embeddings": vectors}
            if self.failure == "shape":
                reply = {"model": body.get("model"), "embedding": vectors}
            if self.tokens:
                reply["prompt_eval_count"] = count
            return 200, reply
        reply = {
            "object": "list",
            "data": [
                {"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vectors)
            ],
            "model": body.get("model"),
        }
        if self.failure == "shape":
            reply = {"object": "list", "vectors": vectors}
        if self.tokens:
            reply["usage"] = {"prompt_tokens": count, "total_tokens": count}
        return 200, reply

    def _chat(self, seen):
        if self.chat is not None:
            return self.chat(seen)
        return 200, chat_chunks(text="Done.")

    # ------------------------------------------------------------------ routes

    def ollama(self) -> dict:
        def tags(_seen):
            row = {"name": self.model, "model": self.model, "digest": self.digest}
            if self.remote:
                row.update(remote_model=self.model, remote_host="https://models.example.invalid")
            return 200, {"models": [{"name": "chat-model:latest", "digest": "b" * 64}, row]}

        def show(seen):
            if (seen.body or {}).get("model") == self.model:
                shown = {"capabilities": ["embedding"]}
                if self.remote:
                    shown["remote_host"] = "https://models.example.invalid"
                return 200, shown
            return 200, {"capabilities": ["completion", "tools"]}

        async def embed(seen):
            return await self._embedding(seen, "ollama")

        return {
            ("GET", "/api/tags"): tags,
            ("POST", "/api/show"): show,
            ("POST", "/api/embed"): embed,
            ("POST", "/v1/chat/completions"): self._chat,
        }

    def lmstudio(self, loaded: bool = True) -> dict:
        def models(_seen):
            return 200, {
                "models": [
                    {"type": "llm", "key": "chat-model", "loaded_instances": [{"id": "x"}]},
                    {
                        "type": "embedding",
                        "key": self.model,
                        "loaded_instances": [{"id": self.model}] if loaded else [],
                        "max_context_length": 2048,
                    },
                ]
            }

        return {**self.openai(), ("GET", "/api/v1/models"): models}

    def openai(self) -> dict:
        """llama.cpp server or vLLM: a model list by name, embeddings and reranking."""

        def models(_seen):
            return 200, {"object": "list", "data": [{"id": "chat-model"}, {"id": self.model}]}

        async def embed(seen):
            return await self._embedding(seen, "openai")

        def rerank(seen):
            body = seen.body or {}
            question = set(words(body.get("query", ""), self.concepts))
            scores = [
                len(question & set(words(document, self.concepts)))
                / (1 + len(set(words(document))) ** 0.5)
                for document in body.get("documents", [])
            ]
            order = sorted(range(len(scores)), key=lambda i: -scores[i])
            top = body.get("top_n") or len(order)
            return 200, {
                "results": [{"index": i, "relevance_score": scores[i]} for i in order[:top]]
            }

        return {
            ("GET", "/v1/models"): models,
            ("POST", "/v1/embeddings"): embed,
            ("POST", "/v1/rerank"): rerank,
            ("POST", "/v1/chat/completions"): self._chat,
        }
