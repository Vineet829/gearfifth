"""The four retrieval variants of docs mode, scored on the evaluation set.

- **keyword**: the index's keyword search (BM25), as docs mode uses without a model;
- **meaning**: search by meaning alone (sign bits, then int8 rescoring);
- **merged**: both, merged by reciprocal rank fusion, as docs mode uses with a model;
- **merged + rerank**: the merged top RERANK_DEPTH ordered again by a reranker.

Used by the offline tests with the imitation embedding server to verify
the plumbing, storage, fusion and reranking order (not retrieval quality).
"""

from __future__ import annotations

import time

from gearfifth import embeddings

from . import corpus, evaluate

VARIANTS = ("keyword", "meaning", "merged", "merged + rerank")
# Number of merged results a reranker orders again.
RERANK_DEPTH = 30


async def embed_passages(index, embedder, *, transport=None) -> dict:
    """Give every passage of the index a vector of embedder; what it cost."""
    usage = {"requests": 0, "inputs": 0, "tokens": 0, "unmetered": 0, "seconds": 0.0}
    started = time.monotonic()
    after = 0
    while True:
        batch, last = index.pending(embedder.key, embeddings.BATCH, after)
        if not batch:
            break
        after = last
        texts = [embedder.document_text(p.context, p.text) for p in batch]
        result = await embeddings.embed(embedder, texts, transport=transport)
        usage["requests"] += 1
        usage["inputs"] += len(texts)
        if result.tokens is None:
            usage["unmetered"] += 1
        else:
            usage["tokens"] += result.tokens
        index.put_vectors(
            embedder.key,
            [(p.digest, vector) for p, vector in zip(batch, result.vectors)],
            {"requests": 1, "inputs": len(texts), "tokens": result.tokens},
        )
    usage["seconds"] = round(time.monotonic() - started, 2)
    return usage


async def score(index, embedder, reranker=None, *, transport=None) -> dict:
    """{variant: evaluate.summary(...)} for the variants that can run, and timings.

    ``reranker`` is an embeddings.Reranker, or None to leave that variant out.
    """
    questions = [question for _, question, gold in corpus.QUESTIONS if gold]
    vectors, seconds = {}, {"question vectors": 0.0, "rerank": 0.0}
    started = time.monotonic()
    for question in questions:
        result = await embeddings.embed(
            embedder, [embedder.query_text(question)], transport=transport
        )
        vectors[question] = result.vectors[0]
    seconds["question vectors"] = round(time.monotonic() - started, 2)

    def meaning(question, limit):
        found = index.meaning_search(embedder.key, vectors[question], limit)
        return index._passages(found)

    def merged(question, limit):
        return index.hybrid(question, embedder.key, vectors[question], limit)

    searches = {"keyword": index.search, "meaning": meaning, "merged": merged}
    if reranker is not None:
        ordered = {}
        started = time.monotonic()
        for question in questions:
            found = merged(question, RERANK_DEPTH)
            ranking = await embeddings.rerank(
                reranker, question, [p.text for p in found], transport=transport
            )
            ordered[question] = [found[i] for i, _ in ranking]
        seconds["rerank"] = round(time.monotonic() - started, 2)
        searches["merged + rerank"] = lambda question, limit: ordered[question][:limit]
    table = {
        name: evaluate.summary(evaluate.run(search, corpus.QUESTIONS))
        for name, search in searches.items()
    }
    return {"table": table, "seconds": seconds}


def lines(table: dict) -> list[str]:
    """The table as text: one row per variant and kind of question."""
    kinds = list(next(iter(table.values())))
    rows = [f"{'variant':16} {'kind':6} {'n':>3} {'recall@5':>9} {'recall@20':>10} {'MRR@10':>7}"]
    for name, summary in table.items():
        for kind in kinds:
            values = summary[kind]
            rows.append(
                f"{name:16} {kind:6} {values['questions']:>3} {values['recall@5']:>9.3f} "
                f"{values['recall@20']:>10.3f} {values['mrr@10']:>7.3f}"
            )
    return rows
