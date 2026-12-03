"""Search by meaning in docs mode, with an imitation embedding server on loopback.

The imitation (embedding_imitation.py) answers in the documented shapes of
Ollama, LM Studio, llama.cpp server and vLLM, with hashed bag-of-words vectors.
These tests prove the machinery (finding and offering a model, the requests,
storage, fusion, counting, the background build and every failure), not the
quality of search by meaning, which requires a real model.
"""

import asyncio
import io
import json
import math
import os
import sqlite3
import subprocess
import sys
import time
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from embedding_imitation import DIMENSIONS, Imitation, vector
from loopback_models import ModelServer, chat_chunks, served_in_thread

from gearfifth import docstore, embeddings
from gearfifth.config import default_config
from gearfifth.core import Agent
from gearfifth.core import docs as passages
from gearfifth.docs_mode import DocsFlow
from gearfifth.docstore import vectors as vec
from gearfifth.presentation import Presenter
from gearfifth.protocol import GearFifthError
from gearfifth.session import Session
from gearfifth.tools import ToolRegistry

PRICES = "Item,price_eur\nKettle,39\nToaster,25\n"
CONTACT = "# Contact\n\nCall 0101 2345 for help on weekdays.\n"
MANUAL = (
    "# Dishwasher\n\nThe SMS6 has three programs.\n\n"
    "## Warranty\n\nParts are covered for 24 months and labour for 12 months.\n"
)


def folder(tmp_path, files=None):
    home, notes = tmp_path / "home", tmp_path / "notes"
    home.mkdir(exist_ok=True)
    notes.mkdir(exist_ok=True)
    for name, text in (files or {"manual.md": MANUAL, "prices.csv": PRICES}).items():
        (notes / name).write_text(text)
    return home, notes


def config_for(home, url, provider="ollama"):
    config = default_config()
    config.update(home=str(home), mode="docs")
    config["model"] = {"provider": provider, "model": "chat-model", "endpoint": f"{url}/v1"}
    return config


async def embed_all(index, embedder):
    """What the background builder does, in the test's own loop."""
    while True:
        batch, _ = index.pending(embedder.key, embeddings.BATCH)
        if not batch:
            return
        texts = [embedder.document_text(p.context, p.text) for p in batch]
        result = await embeddings.embed(embedder, texts)
        index.put_vectors(
            embedder.key,
            [(p.digest, v) for p, v in zip(batch, result.vectors)],
            {"requests": 1, "inputs": len(texts), "tokens": result.tokens},
        )


# ----------------------------------------------------------------- the vectors


def test_vectors_are_kept_as_sign_bits_and_int8_and_rescored_by_cosine():
    values = vec.unit([3.0, -4.0] + [0.0] * 14)
    assert values[:2] == [0.6, -0.8]
    bits, int8 = vec.pack(values)
    assert len(bits) == 2 and len(int8) == 16
    assert bits[0] == 0b1000_0000 and bits[1] == 0  # only the positive value sets its bit
    assert list(int8[:2]) == [76, (-102) & 0xFF]  # round(127 * 0.6), round(127 * -0.8)
    assert math.isclose(vec.rescore(values, int8), 1.0, abs_tol=0.01)
    for bad in ([0.0] * 16, [1.0] * 4, [float("nan")] * 16, ["x"] * 16, "text"):
        with pytest.raises(ValueError):
            vec.unit(bad)


def test_hamming_candidates_then_the_full_vector_choose_the_nearest():
    question = vector("warranty parts months")
    stored = [vector(text) for text in ("water hardness salt", "parts warranty months", "x y")]
    numbers = [vec.bits_number(vec.pack(v)[0]) for v in stored]
    q, _ = vec.query_form(question)
    assert vec.nearest_bits(q, numbers, 1) == [1]
    assert max(range(3), key=lambda i: vec.rescore(question, vec.pack(stored[i])[1])) == 1


def test_reciprocal_rank_fusion_adds_one_over_sixty_plus_rank():
    fused = vec.fuse(["a", "b", "c"], ["c", "d"])
    scores = dict(fused)
    assert math.isclose(scores["c"], 1 / 63 + 1 / 61)
    assert math.isclose(scores["a"], 1 / 61) and math.isclose(scores["d"], 1 / 62)
    assert [key for key, _ in fused] == ["c", "a", "b", "d"]  # b and d tie: b came first
    # Ties keep first appearance: the keyword list first.
    assert [key for key, _ in vec.fuse(["x"], ["y"])] == ["x", "y"]


# -------------------------------------------------------- finding a model


async def test_ollama_offers_its_local_embedding_model_and_never_a_remote_one(tmp_path):
    imitation = Imitation()
    async with ModelServer(imitation.ollama()) as server:
        home, _ = folder(tmp_path)
        found = await embeddings.find(config_for(home, server.url))
        assert found == embeddings.Embedder(
            "ollama",
            f"{server.url}/v1",
            "embeddinggemma:latest",
            "ollama/embeddinggemma:latest@" + "a" * 16,
            "embeddinggemma",
        )
        assert found.label == "embeddinggemma on Ollama"
        assert server.paths() == [
            "GET /api/tags",
            "POST /api/show",
            "POST /api/show",
        ], "only listings: no embedding request before the user accepts"
        imitation.remote = True
        assert await embeddings.find(config_for(home, server.url)) is None


async def test_lm_studio_and_llama_cpp_and_vllm_are_asked_as_they_document(tmp_path):
    home, _ = folder(tmp_path)
    imitation = Imitation(model="text-embedding-nomic-embed-text-v1.5")
    async with ModelServer(imitation.lmstudio(loaded=False)) as server:
        found = await embeddings.find(config_for(home, server.url, "lmstudio"))
        assert (found.runtime, found.family, found.loaded) == (
            "lmstudio",
            "nomic-embed-text",
            False,
        )
        assert found.offer == (
            "Search by meaning can use text-embedding-nomic-embed-text-v1.5 on LM Studio (this "
            "computer); LM Studio loads it on first use, which may unload your chat model."
        )
        assert found.query_text("cost?") == "search_query: cost?"
        assert found.document_text("Prices", "Kettle 39") == "search_document: Prices\nKettle 39"
        assert server.paths() == ["GET /api/v1/models"]
    for preset in ("llamacpp", "vllm"):
        imitation = Imitation(model="Qwen/Qwen3-Embedding-0.6B")
        async with ModelServer(imitation.openai()) as server:
            found = await embeddings.find(config_for(home, server.url, preset))
            assert (found.runtime, found.model, found.family) == (
                preset,
                "Qwen/Qwen3-Embedding-0.6B",
                "qwen3-embedding",
            )
            assert server.paths() == ["GET /v1/models"]
    # A model list without a known embedding model offers nothing.
    async with ModelServer(Imitation(model="some-chat-model").openai()) as server:
        assert await embeddings.find(config_for(home, server.url, "vllm")) is None


async def test_a_hosted_or_remote_server_is_never_asked(tmp_path):
    home, _ = folder(tmp_path)
    config = default_config()
    config.update(home=str(home))
    config["model"] = {
        "provider": "openai-compatible",
        "model": "m",
        "endpoint": "https://models.example.invalid/v1",
    }
    assert await embeddings.find(config) is None  # no request is made: it would fail here
    for address in ("https://models.example.invalid/v1", "http://192.0.2.7:11434/v1"):
        with pytest.raises(GearFifthError, match="not on this computer"):
            embeddings.local_root(address)
        stored = embeddings.Embedder("ollama", address, "m", "ollama/m")
        assert embeddings.Embedder.from_dict(stored.to_dict()) is None
        with pytest.raises(GearFifthError, match="not on this computer"):
            await embeddings.embed(stored, ["x"])


# -------------------------------------------------------------- the requests


async def test_ollama_is_asked_with_truncate_false_and_its_token_count_is_kept(tmp_path):
    imitation = Imitation()
    async with ModelServer(imitation.ollama()) as server:
        embedder = embeddings.Embedder(
            "ollama", f"{server.url}/v1", imitation.model, "k", "embeddinggemma"
        )
        result = await embeddings.embed(embedder, [embedder.query_text("cost of a kettle")])
        [seen] = server.requests
        assert seen.path == "/api/embed"
        assert seen.body == {
            "model": "embeddinggemma:latest",
            "input": ["task: search result | query: cost of a kettle"],
            "truncate": False,
        }
        assert len(result.vectors[0]) == DIMENSIONS and result.tokens == 2
        imitation.tokens = False
        assert (await embeddings.embed(embedder, ["x"])).tokens is None  # unknown stays unknown


@pytest.mark.parametrize(
    ("failure", "reason"),
    [
        ("shape", "sent a reply in another shape (no vectors)"),
        ("count", "sent a reply in another shape (1 vectors for 2 texts)"),
        ("status", "answered HTTP 500: the imitation failed on purpose"),
    ],
)
async def test_a_reply_in_another_shape_is_a_plain_reason(tmp_path, failure, reason):
    imitation = Imitation(failure=failure)
    async with ModelServer(imitation.ollama()) as server:
        embedder = embeddings.Embedder("ollama", f"{server.url}/v1", imitation.model, "k")
        with pytest.raises(embeddings.EmbeddingError) as failed:
            await embeddings.embed(embedder, ["one", "two"])
        assert failed.value.reason == "Ollama " + reason


async def test_a_slow_or_absent_server_is_a_plain_reason_too(tmp_path):
    imitation = Imitation(delay=2)
    async with ModelServer(imitation.openai()) as server:
        embedder = embeddings.Embedder("vllm", f"{server.url}/v1", imitation.model, "k")
        with pytest.raises(embeddings.EmbeddingError, match="vLLM did not answer within 0.2 s"):
            await embeddings.embed(embedder, ["x"], timeout=0.2)
        url = server.url
    gone = embeddings.Embedder("vllm", f"{url}/v1", imitation.model, "k")
    with pytest.raises(embeddings.EmbeddingError, match="vLLM did not answer at 127.0.0.1:"):
        await embeddings.embed(gone, ["x"])


# ------------------------------------------------------------------ the index


async def test_vectors_are_stored_once_per_text_and_survive_a_rename(tmp_path):
    imitation = Imitation()
    home, notes = folder(tmp_path)
    async with ModelServer(imitation.ollama()) as server:
        embedder = embeddings.Embedder(
            "ollama", f"{server.url}/v1", imitation.model, "m1", "embeddinggemma"
        )
        index = docstore.build(notes, home)
        try:
            await embed_all(index, embedder)
            assert index.meaning_counts("m1") == (index.passages, index.passages)
            first = len(imitation.embedded)
            assert first == index.passages
            usage = index.embedding_usage()
            assert usage["requests"] == 1 and usage["inputs"] == first and usage["tokens"] > 0
            # The document prefix and its context reach the model.
            assert any(
                t.startswith("title: Dishwasher › Warranty | text: ") for t in imitation.embedded
            )
            (notes / "manual.md").rename(notes / "renamed.md")
            index.refresh()
            assert index.pending("m1", 32) == ([], 0)  # same texts: no new request
            (notes / "prices.csv").write_text(PRICES + "Blender,59\n")
            index.refresh()
            batch, _ = index.pending("m1", 32)
            assert [p.text for p in batch] == [
                "Item | price_eur\nKettle | 39\nToaster | 25\nBlender | 59"
            ]
            (notes / "prices.csv").rename(notes / "costs.csv")
            index.refresh()
            assert index.pending("m1", 32)[0] == batch  # a rename changes no vector
            assert index.drop_vectors("m1") == 1  # the old prices passage
            assert index.drop_vectors("other") == index.passages - 1  # another model: all go
        finally:
            index.close()


async def test_merged_search_finds_by_meaning_what_keywords_miss(tmp_path):
    # The imitation is told that "cost" and "price" are one concept, so that a
    # result found by meaning can be told apart; a real model is not needed for this.
    imitation = Imitation(concepts={"cost": "price", "eur": "price"})
    home, notes = folder(tmp_path)
    async with ModelServer(imitation.ollama()) as server:
        embedder = embeddings.Embedder(
            "ollama", f"{server.url}/v1", imitation.model, "m", "embeddinggemma"
        )
        index = docstore.build(notes, home)
        try:
            await embed_all(index, embedder)
            assert index.search("What does a toaster cost?")[0].file == "prices.csv"  # "toaster"
            assert index.search("What does it cost?") == []
            [question] = (
                await embeddings.embed(embedder, [embedder.query_text("What does it cost?")])
            ).vectors
            found = index.hybrid("What does it cost?", "m", question, 4)
            assert found[0].file == "prices.csv" and found[0].score > 0
            with pytest.raises(GearFifthError, match="where the index holds 128"):
                index.hybrid("cost", "m", vec.unit([1.0] * 64), 4)
            with pytest.raises(GearFifthError) as size:
                index.put_vectors("m", [(b"x" * 16, vec.unit([1.0] * 64))], {"requests": 1})
            assert size.value.code == "embedding_size"
        finally:
            index.close()


def test_an_index_of_schema_1_is_brought_to_schema_2_and_read_again(tmp_path):
    home, notes = folder(tmp_path)
    docstore.build(notes, home).close()
    path = docstore.index_path(notes, home)
    connection = sqlite3.connect(path)
    for statement in (
        "DROP TABLE vectors",
        "DROP TABLE embedders",
        "DROP INDEX passages_by_digest",
        "ALTER TABLE passages DROP COLUMN digest",
        "ALTER TABLE passages DROP COLUMN context",
        "UPDATE meta SET value = '1' WHERE key = 'schema'",
        "PRAGMA user_version = 1",
    ):
        connection.execute(statement)
    connection.commit()
    connection.close()
    index = docstore.open_index(notes, home)
    try:
        assert index.pending("m", 32)[0] == []  # no digests until the files are read again
        report = index.refresh()
        assert report.changed == 0 and report.documents == 2  # read again, same content
        assert len(index.pending("m", 32)[0]) == index.passages
        assert json.loads((path.parent / "meta.json").read_text())["schema"] == 2
    finally:
        index.close()


# ------------------------------------------------------------- the session


class Keys:
    """A terminal that answers each question with the next scripted key."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.asked = []
        self.docs_ready = False

    async def ask_key(self, question, answers, hints):
        self.asked.append((question, [key for key, _ in hints]))
        key = self.answers.pop(0)
        return answers.get(key) if key is not None else None

    @asynccontextmanager
    async def running(self, cancel):
        yield


class Model:
    """A scripted chat model that records what it is sent."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def info(self):
        return {"provider": "ollama", "model": "chat-model"}

    def capabilities(self):
        return {"tool_calls": True, "streaming": True, "context_window": 16000}

    async def stream(self, request, cancel=None):
        self.requests.append(request)
        text = self.replies.pop(0) if self.replies else "Done."
        for event in (
            {"type": "text_delta", "text": text},
            {"type": "done", "stop": {"kind": "end_turn"}},
        ):
            yield event


def session(tmp_path, url, *keys, files=None, replies=(), provider="ollama"):
    home, notes = folder(tmp_path, files)
    config = config_for(home, url, provider)
    model = Model(*replies)
    agent = Agent(config, notes, model, ToolRegistry(notes, config), Session(home / "sessions"))
    text = io.StringIO()

    async def switch_mode(mode):
        pass

    commands = SimpleNamespace(
        agent=agent,
        config=config,
        output=Presenter(output=text),
        terminal=Keys(*keys),
        switch_mode=switch_mode,
    )
    return DocsFlow(commands), text, model


async def until(predicate, seconds=10.0):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.01)


def ready(flow):
    builder = flow.meaning.builder
    return builder is not None and builder.state in ("ready", "stopped")


def question_texts(model):
    return [
        block["text"]
        for request in model.requests
        for message in request["messages"]
        if message["role"] == "user"
        for block in message["content"]
        if block["type"] == "text"
    ]


async def test_the_first_minute_offers_meaning_and_builds_it_while_questions_can_come(tmp_path):
    imitation = Imitation(concepts={"cost": "price", "eur": "price"})
    async with ModelServer(imitation.ollama()) as server:
        flow, text, model = session(tmp_path, server.url, "enter", replies=["39 euros [1]."])
        assert await flow.prepare()
        lines = text.getvalue().splitlines()
        assert "Search by meaning can use embeddinggemma on Ollama (this computer)." in lines
        [(question, keys)] = flow.terminal.asked
        assert question.startswith("Make a private index in ~/.gearfifth/docs (about ")
        assert keys == ["Enter", "k", "n"]
        read = next(line for line in lines if line.startswith("Read 2 documents · 3 passages"))
        assert read.endswith(" · keyword search ready")
        assert lines[-1] == "Search by meaning: 0 of 3 passages (this computer) · you can ask now"
        await until(lambda: ready(flow))
        assert text.getvalue().splitlines()[-1] == (
            "Search by meaning ready: 3 passages, embeddinggemma on Ollama."
        )
        report = await flow.agent.run_task("What does it cost?")
        await flow.close()
        flow.agent.close()
    [sent] = question_texts(model)
    assert "[1] prices.csv · " in sent  # found by meaning only: no word of it is in the file
    queries = [t for t in imitation.embedded if t.startswith("task: search result | query: ")]
    assert queries == ["task: search result | query: What does it cost?"]
    assert report["embedding"] == {
        "model": "embeddinggemma on Ollama",
        "requests": 1,
        "tokens": 1,
        "unmetered": 0,
        "failed": 0,
    }
    [message] = [
        e["kind"] for e in flow.agent.session.events if e["kind"]["type"] == "user_message"
    ]
    assert message["docs"]["meaning"] == {
        "model": "embeddinggemma on Ollama",
        "requests": 1,
        "tokens": 1,
    }
    assert passages.embedding_line(report["embedding"]) == (
        "Embedding requests: 1 to embeddinggemma on Ollama (this computer). Input tokens: 1."
    )


async def test_k_keeps_keyword_search_only_and_sends_no_passage(tmp_path):
    imitation = Imitation()
    async with ModelServer(imitation.ollama()) as server:
        flow, text, _ = session(tmp_path, server.url, "k")
        assert await flow.prepare()
        assert flow.meaning.builder is None
        await flow.status()
        await flow.close()
    assert imitation.embedded == []
    assert "Search: keywords only · /docs meaning offers search by meaning" in text.getvalue()
    assert [s.path for s in server.requests if s.path == "/api/embed"] == []


async def test_a_model_that_appears_later_is_offered_once_for_the_folder(tmp_path):
    imitation = Imitation()
    async with ModelServer(imitation.ollama()) as server:
        home, notes = folder(tmp_path)
        docstore.build(notes, home).close()
        flow, text, _ = session(tmp_path, server.url, "enter")
        assert await flow.prepare()
        assert flow.terminal.asked == [
            ("Send each passage once to it, to search by meaning?", ["Enter", "k"])
        ]
        await until(lambda: ready(flow))
        await flow.close()
        again, _, _ = session(tmp_path, server.url)  # no key: a second question would fail
        assert await again.prepare()
        await until(lambda: ready(again))
        await again.status()
        await again.close()
        assert again.terminal.asked == []
    shown = again.output.output.getvalue()
    assert "Search: keywords + meaning · embeddinggemma on Ollama · 3 of 3 passages" in shown
    assert "Embedding so far: 1 request · 3 passages · " in shown


async def test_an_interrupted_build_keeps_its_batches_and_the_next_session_goes_on(tmp_path):
    files = {f"part{n}.md": f"# Part {n}\n\nSection {n} of the pump manual.\n" for n in range(70)}
    imitation = Imitation(delay=0.05)
    async with ModelServer(imitation.ollama()) as server:
        flow, _, _ = session(tmp_path, server.url, "enter", files=files)
        assert await flow.prepare()
        await until(lambda: len(imitation.embedded) >= 32)
        await flow.close()  # the session ends while the build goes on
        kept = len(imitation.embedded)
        index = docstore.open_index(Path(flow.folder), flow.home)
        key = index.meaning()["embedder"]["key"]
        done, total = index.meaning_counts(key)
        index.close()
        assert 32 <= done == kept < total == 70
        again, _, _ = session(tmp_path, server.url, files=files)
        assert await again.prepare()
        await until(lambda: ready(again))
        await again.close()
    assert len(imitation.embedded) == 70, "every passage was embedded exactly once"


async def test_the_builder_waits_while_a_question_is_answered(tmp_path):
    imitation = Imitation()
    async with ModelServer(imitation.ollama()) as server:
        home, notes = folder(tmp_path)
        index = docstore.build(notes, home)
        index.set_meaning(
            {
                "choice": "accepted",
                "embedder": (await embeddings.find(config_for(home, server.url))).to_dict(),
            }
        )
        index.close()
        flow, _, _ = session(tmp_path, server.url)
        await flow.refresh()
        stored = embeddings.Embedder.from_dict((await flow.meaning.choice())["embedder"])
        await flow.meaning.start(stored)
        async with flow.paused():
            await asyncio.sleep(0.3)
            assert imitation.embedded == []
        await until(lambda: ready(flow))
        await flow.close()
    assert len(imitation.embedded) == 3


async def test_a_changed_model_means_new_vectors_and_the_user_is_told(tmp_path):
    imitation = Imitation()
    async with ModelServer(imitation.ollama()) as server:
        flow, _, _ = session(tmp_path, server.url, "enter")
        assert await flow.prepare()
        await until(lambda: ready(flow))
        await flow.close()
        imitation.digest = "c" * 64  # the model was pulled again
        again, text, _ = session(tmp_path, server.url)
        assert await again.prepare()
        await until(lambda: ready(again))
        await again.close()
    assert (
        "The embedding model embeddinggemma on Ollama changed; its vectors are made again."
        in text.getvalue()
    )
    assert len(imitation.embedded) == 6  # three passages, twice
    index = docstore.open_index(Path(again.folder), again.home)
    try:
        assert index.meaning()["embedder"]["key"].endswith("@" + "c" * 16)
        assert index.meaning_counts(index.meaning()["embedder"]["key"]) == (3, 3)
        assert index.dimensions("ollama/embeddinggemma:latest@" + "a" * 16) is None
    finally:
        index.close()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("down", "Ollama did not answer at 127.0.0.1:"),
        ("slow", "Ollama did not answer within 0.3 s"),
        ("shape", "Ollama sent a reply in another shape (no vectors)"),
        ("size", "Ollama sent a vector of 64 numbers where the index holds 128"),
    ],
)
async def test_a_failing_server_never_breaks_a_question(tmp_path, monkeypatch, change, reason):
    monkeypatch.setattr(embeddings, "QUERY_SECONDS", 0.3)
    imitation = Imitation()
    server = ModelServer(imitation.ollama())
    await server.__aenter__()
    try:
        flow, _, model = session(
            tmp_path, server.url, "enter", replies=["24 months [2].", "Ok [2]."]
        )
        assert await flow.prepare()
        await until(lambda: ready(flow))
        await flow.close()
        if change == "down":
            await server.__aexit__()
        elif change == "slow":
            imitation.delay = 2
        else:
            imitation.failure = change
        first = await flow.agent.run_task("How long is the warranty?")
        second = await flow.agent.run_task("And the warranty for labour?")
        flow.agent.close()
    finally:
        if change != "down":
            await server.__aexit__()
    assert first["stop"] == second["stop"] == "completed"
    warnings = [
        e["kind"]["message"] for e in flow.agent.session.events if e["kind"]["type"] == "warning"
    ]
    assert len(warnings) == 1, warnings  # one plain line, not one per question
    assert warnings[0].startswith("Search by meaning was not used: " + reason)
    assert warnings[0].endswith(". Keyword search answered.")
    # Keyword search answered both questions with the warranty passage.
    assert all("Parts are covered for 24 months" in t for t in question_texts(model))
    assert first["embedding"]["failed"] == 1 and first["embedding"]["requests"] == 1


async def test_a_builder_that_cannot_reach_the_server_stops_with_one_line(tmp_path):
    imitation = Imitation(failure="status")
    async with ModelServer(imitation.ollama()) as server:
        flow, text, _ = session(tmp_path, server.url, "enter")
        assert await flow.prepare()
        await until(lambda: ready(flow))
        await flow.status()
        await flow.close()
    shown = text.getvalue()
    assert (
        "Search by meaning stopped at 0 of 3 passages: Ollama answered HTTP 500: the imitation "
        "failed on purpose. Keyword search answers; /docs meaning tries again."
    ) in shown
    assert "· 0 of 3 passages · stopped: Ollama answered HTTP 500" in shown
    # The failed request is counted, and its tokens are unknown.
    assert "Embedding so far: 1 request · 3 passages · input tokens unknown for 1 request" in shown


async def test_a_passage_too_long_for_the_model_is_sent_alone_and_cut(tmp_path):
    long = "# Long\n\n" + " ".join(f"word{n}" for n in range(150)) + "\n"
    imitation = Imitation(too_long=400)
    async with ModelServer(imitation.ollama()) as server:
        flow, _, _ = session(
            tmp_path, server.url, "enter", files={"long.md": long, "short.md": "# S\n\nx\n"}
        )
        assert await flow.prepare()
        await until(lambda: ready(flow))
        await flow.close()
    assert flow.meaning.builder is None
    index = docstore.open_index(Path(flow.folder), flow.home)
    try:
        key = index.meaning()["embedder"]["key"]
        assert index.meaning_counts(key) == (2, 2)
    finally:
        index.close()
    assert all(len(t) <= 400 for t in imitation.embedded)


# ------------------------------------------------- /docs in gearfifth, end to end


class Live:
    """gearfifth through pipes, one line at a time, reading what it prints as it goes."""

    def __init__(self, home, *arguments, cwd):
        import queue
        import threading

        self.process = subprocess.Popen(
            [sys.executable, "-m", "gearfifth", *arguments],
            cwd=cwd,
            env={**os.environ, "HOME": str(home), "TERM": "dumb"},
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.lines: list[str] = []
        self.queue = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            self.queue.put(line.rstrip("\n"))
        self.queue.put(None)

    def send(self, text):
        self.process.stdin.write(text + "\n")
        self.process.stdin.flush()

    def expect(self, text, seconds=20):
        import queue

        deadline = time.monotonic() + seconds
        while not any(text in line for line in self.lines):
            try:
                line = self.queue.get(timeout=max(0.01, deadline - time.monotonic()))
            except queue.Empty:
                raise AssertionError((text, self.lines)) from None
            if line is None:
                raise AssertionError((text, self.lines))
            self.lines.append(line)

    def finish(self):
        self.process.stdin.close()
        assert self.process.wait(timeout=20) == 0, self.lines
        self.expect("Saved. Continue with:")
        return "\n".join(self.lines)


def test_slash_docs_offers_meaning_builds_it_and_answers_with_it(tmp_path):
    imitation = Imitation(concepts={"cost": "price", "eur": "price"})
    imitation.chat = lambda _seen: (200, chat_chunks(text="A toaster is 25 euros [1]."))
    home, notes = folder(tmp_path)
    with served_in_thread(imitation.ollama()) as [server]:
        config = home / ".gearfifth" / "config.toml"
        config.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        config.write_text(f'provider="ollama"\nmodel="chat-model"\nendpoint="{server.url}/v1"\n')
        live = Live(home, "--workspace", str(notes), cwd=notes)
        live.send("/docs")
        # The question itself ends without a new line, as it waits for the key.
        live.expect("Search by meaning can use embeddinggemma on Ollama (this computer).")
        live.send("")
        live.expect("Search by meaning ready: 3 passages, embeddinggemma on Ollama.")
        live.send("What does it cost?")
        live.expect("/docs sources shows the passages")
        live.send("/details")
        live.expect("Embedding requests:")
        live.send("/docs status")
        live.expect("/docs sources · /docs refresh · /docs meaning · /docs forget")
        live.send("/quit")
        out = live.finish()
    assert "Enter yes · k keywords only · n no" in out
    assert "Search by meaning: 0 of 3 passages (this computer) · you can ask now" in out
    assert "Sources\n  [1] prices.csv · rows 2-3" in out
    assert (
        "Embedding requests: 1 to embeddinggemma on Ollama (this computer). Input tokens: 1." in out
    )
    assert "Search: keywords + meaning · embeddinggemma on Ollama · 3 of 3 passages" in out
    embeds = [seen for seen in server.requests if seen.path == "/api/embed"]
    assert [len(seen.body["input"]) for seen in embeds] == [3, 1]
    assert all(seen.body["truncate"] is False for seen in embeds)
    assert all(seen.headers.get("host", "").startswith("127.0.0.1:") for seen in server.requests)


async def test_after_a_refresh_only_the_changed_passages_are_embedded(tmp_path):
    imitation = Imitation()
    async with ModelServer(imitation.ollama()) as server:
        flow, _, _ = session(tmp_path, server.url, "enter")
        assert await flow.prepare()
        await until(lambda: ready(flow))
        assert len(imitation.embedded) == 3
        flow.meaning.wake()  # a question that changed nothing
        await asyncio.sleep(0.2)
        assert len(imitation.embedded) == 3 and flow.meaning.builder.state == "ready"
        (Path(flow.folder) / "prices.csv").write_text(PRICES + "Blender,59\n")
        await flow.refresh()
        await until(lambda: len(imitation.embedded) == 4 and ready(flow))
        await flow.close()
    assert "Blender | 59" in imitation.embedded[-1]


async def test_docs_meaning_asks_again_and_k_deletes_the_vectors(tmp_path):
    imitation = Imitation()
    async with ModelServer(imitation.ollama()) as server:
        flow, text, _ = session(tmp_path, server.url, "enter", "k", "enter")
        assert await flow.prepare()
        await until(lambda: ready(flow))
        await flow.command("meaning")  # k: keywords only
        assert flow.meaning.builder is None
        index = docstore.open_index(Path(flow.folder), flow.home)
        try:
            assert index.meaning() == {"choice": "declined"}
            assert index.dimensions(imitation_key(imitation)) is None  # the vectors went
        finally:
            index.close()
        await flow.command("meaning")  # Enter: made again
        await until(lambda: ready(flow))
        await flow.close()
    assert "Keyword search only; /docs meaning asks again." in text.getvalue()
    assert len(imitation.embedded) == 6


async def test_docs_meaning_without_a_model_says_how_to_get_one(tmp_path):
    # Its only embedding model runs on another host: not one Gear Fifth may use.
    async with ModelServer(Imitation(remote=True).ollama()) as server:
        flow, text, _ = session(tmp_path, server.url, "enter")
        assert await flow.prepare()  # no embedding model: the plain question
        assert flow.terminal.asked[0][1] == ["Enter", "n"]
        await flow.command("meaning")
        await flow.close()
    shown = text.getvalue()
    assert shown.count("For search by meaning, run an embedding model on your model server") == 2


def imitation_key(imitation):
    return f"ollama/{imitation.model}@{imitation.digest[:16]}"


def test_an_ordinary_session_loads_none_of_docs_mode(tmp_path):
    """An ordinary session loads none of docs mode's code: no index is looked for."""
    home, project = tmp_path / "home", tmp_path / "project"
    project.mkdir(parents=True)
    with served_in_thread({("POST", "/v1/chat/completions"): lambda _s: (200, [])}) as [server]:
        config = home / ".gearfifth" / "config.toml"
        config.parent.mkdir(mode=0o700, parents=True)
        config.write_text(f'provider="openai-compatible"\nmodel="m"\nendpoint="{server.url}/v1"\n')
        result = subprocess.run(
            [sys.executable, "-X", "importtime", "-m", "gearfifth", "--workspace", str(project)],
            cwd=project,
            env={**os.environ, "HOME": str(home), "TERM": "dumb"},
            input="/quit\n",
            capture_output=True,
            text=True,
            timeout=60,
        )
    assert result.returncode == 0, result.stderr[-2000:]
    loaded = {
        line.rsplit("|", 1)[-1].strip()
        for line in result.stderr.splitlines()
        if line.startswith("import time:")
    }
    assert not {name for name in loaded if name.startswith("gearfifth.docstore")}
    heavy = {"sqlite3", "gearfifth.docstore.store", "gearfifth.docstore.reader"}
    heavy |= {"gearfifth.docs_mode", "gearfifth.docs_meaning", "gearfifth.embeddings"}
    assert not loaded & heavy, loaded & heavy
