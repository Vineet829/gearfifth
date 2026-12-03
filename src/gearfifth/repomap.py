"""Personalized PageRank repository map with bounded model-facing signatures.

The ranking uses weighted identifier references, lexical documentation
matching, focus teleportation, then a deterministic order.
Four bytes per token is an output-budget estimate, not provider tokenization.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections import Counter, defaultdict
from functools import lru_cache, partial
from itertools import chain

from .repomap_scan import CheckCancel, checked, documentation, identifiers, source_lines
from .repomap_scan import Definition as Definition
from .repomap_scan import definitions as definitions
from .repomap_scan import enclosing as enclosing
from .repomap_scan import supported as supported

STOP = set(
    "the and for with where what when which how does are was were from this that into why who can not all any its has have been there then than also only just should would could will our your you".split()
)
ASCII_WORDS = re.compile(r"[A-Z]+(?=[A-Z][a-z]|[^A-Za-z]|$)|[A-Z]?[a-z]+|[A-Z]+|[^A-Za-z_$]+")
SHORT_TOKEN_LIMIT = 1024


def words(name: str, *, check_cancel: CheckCancel | None = None) -> list[str]:
    if name.isascii() and len(name) <= SHORT_TOKEN_LIMIT:
        return [word.lower() for word in ASCII_WORDS.findall(name)]
    found = []
    pieces = re.split(r"[_$]", name)
    if len(name) > SHORT_TOKEN_LIMIT:
        pieces = checked(pieces, check_cancel)
    for piece in pieces:
        if not piece:
            continue
        start = 0
        indices = range(1, len(piece))
        if len(piece) > SHORT_TOKEN_LIMIT:
            indices = checked(indices, check_cancel)
        for index in indices:
            before, here = piece[index - 1], piece[index]
            next_lower = index + 1 < len(piece) and piece[index + 1].islower()
            if (
                before.islower()
                and here.isupper()
                or before.isupper()
                and here.isupper()
                and next_lower
                or before.isalpha() != here.isalpha()
            ):
                found.append(piece[start:index].lower())
                start = index
        found.append(piece[start:].lower())
    return found


def stem(word: str) -> str:
    for suffix in ("ation", "ion", "ing", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[: -len(suffix)]
    if (
        word.endswith("es")
        and len(word) - 2 >= 3
        and word[:-2].endswith(("s", "x", "z", "ch", "sh"))
    ):
        return word[:-2]
    if word.endswith("s") and not word.endswith("ss") and len(word) >= 4:
        return word[:-1]
    return word


def same_word(first: str, second: str) -> bool:
    return (
        first == second
        or min(len(first), len(second)) >= 5
        and (first.startswith(second) or second.startswith(first))
    )


def stems(text: str, *, check_cancel: CheckCancel | None = None) -> set[str]:
    return _stem_tokens(text, partial(words, check_cancel=check_cancel), stem, check_cancel)


def _stem_tokens(text, split, normalize, check_cancel=None):
    names = identifiers(text)
    # Normal signatures are short and the enclosing definition loop checkpoints.
    # Only unusually large names or comments need checks within their own text.
    if len(text) > SHORT_TOKEN_LIMIT:
        names = checked(names, check_cancel)
    return {
        normalize(word)
        for name in names
        for word in split(name)
        if len(word) >= 3 and word not in STOP
    }


class _Lexicon:
    """Bounded token caches owned by one rank call, never shared across maps."""

    def __init__(self):
        self._words = lru_cache(maxsize=4096)(lambda name: tuple(words(name)))
        self._stem = lru_cache(maxsize=4096)(stem)

    def stems(self, text: str, *, check_cancel: CheckCancel | None = None) -> set[str]:
        if len(text) > SHORT_TOKEN_LIMIT:
            return stems(text, check_cancel=check_cancel)
        return _stem_tokens(text, self._words, self._stem)


def _focus(files, items, *, lexicon: _Lexicon, check_cancel: CheckCancel | None = None):
    focus_files, names, focus_words = set(), set(), set()
    for item in checked(items, check_cancel):
        item = item.strip().lstrip("./")
        if not item:
            continue
        matched = {
            index
            for index, (path, _) in enumerate(files)
            if path.lstrip("./") == item
            or path.endswith("/" + item)
            or item.endswith("/")
            and path.lstrip("./").startswith(item)
        }
        if matched:
            focus_files.update(matched)
            continue
        idents = list(identifiers(item))
        if len(idents) == 1 and len(idents[0]) == len(item):
            names.add(idents[0])
        focus_words.update(lexicon.stems(item, check_cancel=check_cancel))
    return focus_files, names, focus_words


def first_test_line(
    path: str, text: str, *, check_cancel: CheckCancel | None = None
) -> int | float:
    path = path.lstrip("./")
    pieces = path.split("/")
    name = pieces[-1]
    basename = name.split(".", 1)[0]
    if (
        any(folder in {"tests", "test", "__tests__", "spec", "testdata"} for folder in pieces[:-1])
        or basename.endswith(("_test", "_spec", "Test", "Tests"))
        or basename.startswith("test_")
        or ".test." in name
        or ".spec." in name
    ):
        return 1
    lines = source_lines(text)
    for index, line in enumerate(checked(lines, check_cancel)):
        trimmed = line.lstrip()
        if not trimmed.startswith("#[cfg(test)]"):
            continue
        rest = trimmed[len("#[cfg(test)]") :]
        following = next(
            (
                item.strip()
                for item in checked(
                    chain(
                        (rest,), (lines[next_index] for next_index in range(index + 1, len(lines)))
                    ),
                    check_cancel,
                )
                if item.strip() and not item.strip().startswith("#[")
            ),
            "",
        )
        following = re.sub(r"^pub\s*(?:\([^)]*\))?\s*", "", following)
        if following.startswith("mod ") and "{" in following:
            return index + 1
    return math.inf


def _word_matches(
    files, defined, focus_words, *, lexicon: _Lexicon, check_cancel: CheckCancel | None = None
):
    scores = [[0.0] * len(entries) for entries in defined]
    if not focus_words:
        return scores
    sources = []
    for (path, text), entries in checked(zip(files, defined), check_cancel):
        docs = documentation(path, text, entries, check_cancel=check_cancel)
        sources.append(
            (
                lexicon.stems(path, check_cancel=check_cancel),
                [
                    (
                        lexicon.stems(entry.name, check_cancel=check_cancel),
                        lexicon.stems(entry.signature + " " + doc, check_cancel=check_cancel),
                    )
                    for entry, doc in checked(zip(entries, docs), check_cancel)
                ],
            )
        )
    total = sum(map(len, defined))

    def has(items, word):
        return any(same_word(item, word) for item in items)

    for word in checked(sorted(focus_words), check_cancel):
        hits = []
        for file, (path_words, entries) in enumerate(sources):
            in_path = has(path_words, word)
            for index, (name, doc) in enumerate(checked(entries, check_cancel)):
                weight = (
                    1.0 if has(name, word) else 0.5 if has(doc, word) else 0.25 if in_path else 0
                )
                if weight:
                    hits.append((file, index, weight))
        if hits:
            rarity = math.log(1 + total / len(hits))
            for file, index, weight in checked(hits, check_cancel):
                scores[file][index] += rarity * weight
    return scores


def pagerank(count, edges, outgoing, teleport, *, check_cancel: CheckCancel | None = None):
    ranks = teleport[:]
    for _ in checked(range(200), check_cancel):
        dangling = sum(ranks[index] for index in range(count) if outgoing[index] == 0)
        updated = [(0.15 + 0.85 * dangling) * share for share in teleport]
        for source, destination, _, weight in checked(edges, check_cancel):
            updated[destination] += 0.85 * ranks[source] * weight / outgoing[source]
        change = sum(abs(a - b) for a, b in zip(updated, ranks))
        ranks = updated
        if change < 1e-12:
            break
    return ranks


def rank(
    files: list, focus=(), *, check_cancel: CheckCancel | None = None
) -> list[tuple[int, Definition]]:
    files = [(item["path"], item["text"]) if isinstance(item, dict) else item for item in files]
    if not files:
        return []
    focus = [focus] if isinstance(focus, str) else focus
    lexicon = _Lexicon()
    focused, names, focus_words = _focus(files, focus, lexicon=lexicon, check_cancel=check_cancel)
    defined = [
        definitions(path, text, check_cancel=check_cancel)
        for path, text in checked(files, check_cancel)
    ]
    owners = defaultdict(set)
    for index, entries in enumerate(defined):
        for entry in checked(entries, check_cancel):
            owners[entry.name].add(index)
    uses = [
        Counter(word for word in checked(identifiers(text), check_cancel) if word in owners)
        for _, text in checked(files, check_cancel)
    ]
    mentioned = Counter(name for counts in uses for name in checked(counts, check_cancel))
    edges, outgoing = [], [0.0] * len(files)
    for source, counts in enumerate(uses):
        for name, times in checked(sorted(counts.items()), check_cancel):
            targets = owners[name]
            if len(targets) > 32:
                continue
            specificity = 1.0
            if len(name.encode()) >= 8 and (
                re.search(r"[a-z][A-Z]", name) or "_" in name.strip("_")
            ):
                specificity *= 10
            if len(name.encode()) < 3 or name.startswith("_"):
                specificity *= 0.1
            if len(targets) > 5:
                specificity *= 0.1
            weight = (
                math.sqrt(times)
                * math.log(1 + len(files) / mentioned[name])
                * specificity
                * (10 if name in names else 1)
                / len(targets)
            )
            for destination in sorted(targets - {source}):
                edges.append((source, destination, name, weight))
                outgoing[source] += weight
    matches = _word_matches(files, defined, focus_words, lexicon=lexicon, check_cancel=check_cancel)
    weights = [0.0] * len(files)
    matched = [sum(values) for values in matches]
    total = sum(matched)
    if total > 0:
        weights = [score / total for score in matched]
    if focused:
        for index in focused:
            weights[index] += 1 / len(focused)
    for name in sorted(names):
        if name in owners:
            for index in owners[name]:
                weights[index] += 1 / len(owners[name])
    total = sum(weights)
    teleport = [value / total for value in weights] if total else [1 / len(files)] * len(files)
    ranks = pagerank(len(files), edges, outgoing, teleport, check_cancel=check_cancel)
    received = defaultdict(float)
    for source, destination, name, weight in checked(edges, check_cancel):
        received[destination, name] += ranks[source] * weight / outgoing[source]
    test_start = [
        first_test_line(path, text, check_cancel=check_cancel)
        for path, text in checked(files, check_cancel)
    ]
    candidates = [
        (file, index, definition)
        for file, entries in enumerate(defined)
        for index, definition in enumerate(checked(entries, check_cancel))
    ]

    def key(candidate):
        file, index, definition = candidate
        if check_cancel is not None and index % 128 == 0:
            check_cancel()
        code = definition.line < test_start[file]
        return (
            -(definition.name in names),
            -(file in focused and (code or test_start[file] == 1)),
            -code,
            -matches[file][index],
            -received[file, definition.name],
            -ranks[file],
            files[file][0],
            definition.line,
        )

    return [
        (file, definition)
        for file, _, definition in checked(sorted(candidates, key=key), check_cancel)
    ]


def shown_path(path: str) -> str:
    """A path as one line: a name holding any character that a model or a terminal may take
    as a line break (C0 and C1 controls such as NEL, the line and paragraph separators) is
    quoted and escaped with ASCII-only escapes, so it cannot read as further map lines."""
    if any(unicodedata.category(char) in {"Cc", "Zl", "Zp"} for char in path):
        return json.dumps(path, ensure_ascii=True)
    return path


def _render(files, entries, *, check_cancel: CheckCancel | None = None):
    groups = {}
    for index, definition in checked(entries, check_cancel):
        groups.setdefault(index, []).append(definition)
    return "".join(
        shown_path(files[index][0])
        + ":\n"
        + "".join(
            f"  {entry.line}: {entry.signature}\n"
            for entry in checked(sorted(definitions, key=lambda item: item.line), check_cancel)
        )
        for index, definitions in groups.items()
    )


def render(
    files: list,
    focus=(),
    max_tokens: int = 1024,
    *,
    check_cancel: CheckCancel | None = None,
) -> str:
    """Return a bounded map; an optional callback aborts CPU work by raising.

    Cancellation is cooperative between batches, not a deadline for individual
    regular-expression matches, built-in sorting or bounded string operations.
    """
    if check_cancel is not None:
        check_cancel()
    files = [(item["path"], item["text"]) if isinstance(item, dict) else item for item in files]
    ordered = rank(files, focus, check_cancel=check_cancel)
    low, high = 0, len(ordered)
    while low < high:
        middle = (low + high + 1) // 2
        if (
            len(_render(files, ordered[:middle], check_cancel=check_cancel).encode())
            <= max_tokens * 4
        ):
            low = middle
        else:
            high = middle - 1
    output = _render(files, ordered[:low], check_cancel=check_cancel)
    if check_cancel is not None:
        check_cancel()
    return output
