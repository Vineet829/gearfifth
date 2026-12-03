"""Deterministic lexical indexing over exact session source bytes.

This module does not generate summaries, expand synonyms, or infer facts. Its
only derived data is line/heading boundaries and lexical ranking statistics.
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING

from gearfifth.protocol import GearFifthError

if TYPE_CHECKING:
    from gearfifth.core.memory import Source


def terms(text: str) -> set[str]:
    return set(tokens(text))


def tokens(text: str) -> list[str]:
    return re.findall(r"[^\W_]+", text.casefold())


def checkpoint(cancel) -> None:
    if cancel is not None and cancel.is_set():
        raise GearFifthError("cancelled", "Session recall stopped")


@dataclass(frozen=True)
class Line:
    start: int
    end: int
    text: str


@dataclass(frozen=True)
class Section:
    start: int
    end: int
    heading: str | None


def lines(text: str) -> list[Line]:
    result, offset = [], 0
    for text_line in text.splitlines(keepends=True):
        end = offset + len(text_line.encode())
        result.append(Line(offset, end, text_line))
        offset = end
    return result


def sections(text: str) -> list[Section]:
    """Return Markdown sections, including an unheaded leading span if present."""
    source_lines = lines(text)
    numbered = bool(re.match(r"^[^\n]* \([0-9]+ lines\)\n", text))

    def syntax(line):
        value = line.text.rstrip("\r\n")
        return re.sub(r"^[0-9]+: ", "", value) if numbered else value

    starts = []
    in_fence = None
    for index, line in enumerate(source_lines):
        stripped = syntax(line)
        fence = re.match(r"^ {0,3}(`{3,}|~{3,})", stripped)
        if fence:
            marker = fence[1][0], len(fence[1])
            if in_fence is None:
                in_fence = marker
            elif marker[0] == in_fence[0] and marker[1] >= in_fence[1]:
                in_fence = None
            continue
        if in_fence is not None:
            continue
        if re.match(r"^ {0,3}#{1,6}\s+\S", stripped):
            starts.append((line.start, line.text.rstrip("\r\n")))
        elif (
            index
            and re.fullmatch(r" {0,3}(?:=+|-+)\s*", stripped)
            and syntax(source_lines[index - 1]).strip()
            and not re.match(r"^\s*[#`~]", syntax(source_lines[index - 1]))
        ):
            previous = source_lines[index - 1]
            starts.append((previous.start, previous.text.rstrip("\r\n")))
    total = len(text.encode())
    if not starts or starts[0][0] != 0:
        starts.insert(0, (0, None))
    return [
        Section(start, starts[index + 1][0] if index + 1 < len(starts) else total, heading)
        for index, (start, heading) in enumerate(starts)
    ]


@dataclass
class Match:
    source: Source
    source_lines: list[Line]
    anchor: int
    score: float

    def spans(self, limit: int = 1536):
        """Try neighboring complete lines before falling back to the anchor alone.

        A matched line at an old fixed chunk boundary therefore brings its next
        lines along whenever the packet can fit them. Exact paging remains the
        escape hatch for a single line that cannot fit.
        """
        last = len(self.source_lines) - 1
        seen = set()
        for before, after in ((2, 2), (1, 2), (1, 1), (0, 1), (1, 0), (0, 0)):
            left, right = max(0, self.anchor - before), min(last, self.anchor + after)
            if self.source_lines[right].end - self.source_lines[left].start > limit:
                continue
            # Fill the largest window first, without dropping its neighbors.
            if before == 2:
                while left or right < last:
                    if right < last and (
                        self.source_lines[right + 1].end - self.source_lines[left].start <= limit
                    ):
                        right += 1
                    elif left and (
                        self.source_lines[right].end - self.source_lines[left - 1].start <= limit
                    ):
                        left -= 1
                    else:
                        break
            span = self.source_lines[left].start, self.source_lines[right].end
            while True:
                if span not in seen:
                    seen.add(span)
                    yield span
                # Account for JSON escaping/metadata at the caller by trying
                # progressively smaller whole-line windows, retaining the
                # original neighboring lines before any narrower fallback.
                if before != 2:
                    break
                if left < max(0, self.anchor - before) and (
                    right <= min(last, self.anchor + after)
                    or self.anchor - left >= right - self.anchor
                ):
                    left += 1
                elif right > min(last, self.anchor + after):
                    right -= 1
                else:
                    break
                span = self.source_lines[left].start, self.source_lines[right].end


def rank(sources: Sequence[Source], query: str, cancel=None) -> list[tuple[Source, list[Match]]]:
    """Rank local chunks with BM25-style term rarity and path/heading matches."""
    requested = terms(query)
    if not sources:
        return []
    documents, source_frequency = [], {}
    for source in sources:
        checkpoint(cancel)
        source_lines = lines(source.text)
        # Chunk IDF alone is weak in short sources. Dampen terms repeated
        # across source lines so boilerplate cannot win by repetition alone.
        source_frequency[source.id] = Counter(
            word for line in source_lines for word in requested & terms(line.text)
        )
        headings = sections(source.text)
        path_terms = terms(source.path or "")
        begin, heading_index = 0, 0
        while begin < len(source_lines):
            checkpoint(cancel)
            end = begin + 1
            while end < len(source_lines) and (
                source_lines[end].end - source_lines[begin].start <= 768
            ):
                end += 1
            while heading_index + 1 < len(headings) and (
                headings[heading_index + 1].start <= source_lines[begin].start
            ):
                heading_index += 1
            heading_words = set()
            for section in headings[heading_index:]:
                if section.start >= source_lines[end - 1].end:
                    break
                heading_words.update(terms(section.heading or ""))
            frequency = Counter(tokens("".join(line.text for line in source_lines[begin:end])))
            documents.append(
                (source, source_lines, begin, end, frequency, path_terms, heading_words)
            )
            begin = end
    if not documents:
        return []
    counts = Counter()
    for _, _, _, _, frequency, path_words, heading_words in documents:
        checkpoint(cancel)
        counts.update(requested & (frequency.keys() | path_words | heading_words))
    rarity = {
        word: math.log1p((len(documents) - counts[word] + 0.5) / (counts[word] + 0.5))
        for word in requested
    }
    average = sum(sum(item[4].values()) for item in documents) / len(documents) or 1
    grouped = {}
    for source, source_lines, begin, end, frequency, path_words, heading_words in documents:
        checkpoint(cancel)
        length = sum(frequency.values())
        score = sum(
            rarity[word]
            * frequency[word]
            * 2.2
            / (frequency[word] + 1.2 * (0.25 + 0.75 * length / average))
            / math.sqrt(source_frequency[source.id][word])
            for word in requested & frequency.keys()
        )
        score += 2 * sum(rarity[word] for word in requested & path_words)
        score += 1.5 * sum(rarity[word] for word in requested & heading_words)
        if requested and not score:
            continue
        anchor = max(
            range(begin, end),
            key=lambda index: sum(
                rarity[word] for word in requested & terms(source_lines[index].text)
            ),
        )
        grouped.setdefault(source.id, (source, []))[1].append(
            Match(source, source_lines, anchor, score)
        )
    for _, matches in grouped.values():
        matches.sort(key=lambda match: (-match.score, match.anchor))
    return sorted(grouped.values(), key=lambda item: (-item[1][0].score, -item[0].seq))
