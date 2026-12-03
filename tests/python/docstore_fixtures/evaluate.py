"""A retrieval scorer that needs no model: recall at k and the rank of the first right passage.

A passage is right for a gold item when it comes from the gold file and
contains the gold text (compared without case and with spaces collapsed).

Run it by hand to see every question's ranks:

    .venv/bin/python tests/python/docstore_fixtures/evaluate.py
"""

from __future__ import annotations

from dataclasses import dataclass

DEPTH = 20  # results looked at for each question


def _normal(text: str) -> str:
    return " ".join(text.casefold().split())


@dataclass(frozen=True)
class Result:
    kind: str
    question: str
    ranks: tuple[int | None, ...]  # for each gold item, the rank of its first right passage

    def recall(self, k: int) -> float:
        return sum(1 for rank in self.ranks if rank is not None and rank <= k) / len(self.ranks)

    @property
    def first(self) -> int | None:
        found = [rank for rank in self.ranks if rank is not None]
        return min(found) if found else None


def run(search, questions) -> list[Result]:
    """Score search(question, limit) on the answerable questions."""
    results = []
    for kind, question, gold in questions:
        if not gold:
            continue
        found = search(question, DEPTH)
        ranks = []
        for file, text in gold:
            wanted = _normal(text)
            ranks.append(
                next(
                    (
                        rank
                        for rank, passage in enumerate(found, 1)
                        if passage.file == file and wanted in _normal(passage.text)
                    ),
                    None,
                )
            )
        results.append(Result(kind, question, tuple(ranks)))
    return results


def summary(results: list[Result]) -> dict[str, dict[str, float]]:
    """recall@5, recall@20 and MRR@10 for each kind of question and for all of them."""
    table = {}
    for kind in (*sorted({result.kind for result in results}), "all"):
        chosen = [result for result in results if kind in ("all", result.kind)]
        table[kind] = {
            "questions": len(chosen),
            "recall@5": round(sum(result.recall(5) for result in chosen) / len(chosen), 3),
            "recall@20": round(sum(result.recall(20) for result in chosen) / len(chosen), 3),
            "mrr@10": round(
                sum(1 / result.first for result in chosen if result.first and result.first <= 10)
                / len(chosen),
                3,
            ),
        }
    return table


def report(results: list[Result]) -> str:
    lines = [f"{'kind':6} {'first':>5}  ranks         question"]
    for result in results:
        ranks = ",".join("-" if rank is None else str(rank) for rank in result.ranks)
        first = "-" if result.first is None else str(result.first)
        lines.append(f"{result.kind:6} {first:>5}  {ranks:12}  {result.question}")
    lines.append("")
    for kind, values in summary(results).items():
        lines.append(
            f"{kind:6} n={values['questions']:<3} recall@5={values['recall@5']:.3f} "
            f"recall@20={values['recall@20']:.3f} mrr@10={values['mrr@10']:.3f}"
        )
    return "\n".join(lines)


if __name__ == "__main__":
    import sys
    import tempfile
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import gearfifth.docstore as docstore
    from docstore_fixtures import corpus

    with tempfile.TemporaryDirectory() as scratch:
        folder, home = Path(scratch) / "corpus", Path(scratch) / "home"
        folder.mkdir()
        home.mkdir()
        corpus.write(folder)
        index = docstore.build(folder, home=home)
        try:
            for name, plain in (
                ("title and headings searched", False),
                ("passage text only", True),
            ):
                print(f"== {name}")
                print(report(run(lambda q, k: index._search(q, k, plain=plain), corpus.QUESTIONS)))
                print()
        finally:
            index.close()
