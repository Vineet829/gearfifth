"""The retrieval floor: keyword search on the evaluation corpus must not get worse.

The corpus and questions are in docstore_fixtures/corpus.py; the scorer, which
needs no model, is docstore_fixtures/evaluate.py (run it to see every rank).
The floors below are the scores measured when the set was written, before any
tuning. Raise them when search improves; never lower them to let a change pass.
"""

import pytest
from docstore_fixtures import corpus, evaluate

import gearfifth.docstore as docstore

FLOORS = {
    # kind: (recall@5, recall@20, mrr@10)
    "own": (1.0, 1.0, 1.0),
    "para": (0.777, 0.888, 0.649),
    "multi": (0.937, 1.0, 0.937),
    "all": (0.906, 0.958, 0.858),
}


@pytest.fixture(scope="module")
def index(tmp_path_factory):
    folder = tmp_path_factory.mktemp("corpus")
    home = tmp_path_factory.mktemp("home")
    corpus.write(folder)
    built = docstore.build(folder, home=home)
    yield built
    built.close()


def test_every_document_of_the_corpus_is_indexed(index):
    files = {file for _, _, gold in corpus.QUESTIONS for file, _ in gold}
    assert index.last_report.left_out == []
    assert index.documents == 19 and files <= {
        passage.file for file in files for passage in index.read(file)
    }


def test_keyword_search_keeps_its_floor(index):
    results = evaluate.run(index.search, corpus.QUESTIONS)
    scores = evaluate.summary(results)
    detail = evaluate.report(results)
    for kind, (recall5, recall20, mrr) in FLOORS.items():
        assert scores[kind]["recall@5"] >= recall5, detail
        assert scores[kind]["recall@20"] >= recall20, detail
        assert scores[kind]["mrr@10"] >= mrr, detail


def test_searching_titles_and_headings_beats_the_passage_text_alone(index):
    with_heads = evaluate.summary(evaluate.run(index.search, corpus.QUESTIONS))
    plain = evaluate.summary(
        evaluate.run(lambda question, k: index._search(question, k, plain=True), corpus.QUESTIONS)
    )
    assert with_heads["all"]["recall@20"] > plain["all"]["recall@20"]
    assert with_heads["para"]["recall@20"] > plain["para"]["recall@20"]
    assert with_heads["own"]["recall@5"] >= plain["own"]["recall@5"]


def test_questions_without_an_answer_find_nothing_misleading_at_the_top(index):
    # Keyword search ranks whatever shares a word; it cannot abstain, the model must.
    # What is checked here: these questions run, and those made only of common words
    # find nothing at all.
    for kind, question, _ in corpus.QUESTIONS:
        if kind == "none":
            assert isinstance(index.search(question), list)
    assert index.search("What is it about?") == []
    assert index.search("Who are they?") == []


async def test_every_retrieval_variant_is_scored_with_the_imitation_server(index):
    """keyword, meaning, merged and merged + rerank, scored by the same scorer.

    The imitation server's vectors are a hashed bag of words and its reranker counts
    shared words: this proves that the four variants run end to end on the real index
    and are scored alike (the plumbing, storage, fusion and reranking order), not
    their quality. Floors for the merged variants would require a real model,
    which these offline tests never call.
    """
    from docstore_fixtures import variants
    from embedding_imitation import Imitation
    from loopback_models import ModelServer

    from gearfifth import embeddings

    imitation = Imitation()
    async with ModelServer(imitation.ollama()) as ollama, ModelServer(imitation.openai()) as other:
        embedder = embeddings.Embedder(
            "ollama", ollama.url, imitation.model, "ollama/imitation", "embeddinggemma"
        )
        usage = await variants.embed_passages(index, embedder)
        result = await variants.score(
            index, embedder, embeddings.Reranker(other.url, "imitation-reranker")
        )
    table = result["table"]
    detail = "\n".join(variants.lines(table))
    assert tuple(table) == variants.VARIANTS, detail
    assert usage["inputs"] == index.passages and usage["requests"] == -(-index.passages // 32)
    assert table["keyword"] == evaluate.summary(evaluate.run(index.search, corpus.QUESTIONS))
    for summary in table.values():
        assert summary["all"]["questions"] == 48, detail
        for values in summary.values():
            assert all(0.0 <= values[name] <= 1.0 for name in ("recall@5", "recall@20", "mrr@10"))
    # Every reranked question was sent at most RERANK_DEPTH passages.
    reranked = [seen.body for seen in other.requests if seen.path == "/v1/rerank"]
    assert len(reranked) == 48 and max(len(body["documents"]) for body in reranked) <= 30
