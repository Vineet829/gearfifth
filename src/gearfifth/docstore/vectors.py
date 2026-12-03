"""Vectors for search by meaning: kept compact in the index, searched in pure Python.

A passage's vector comes from the user's own embedding model; Gear Fifth makes it
unit length and keeps it in two forms (design G1, section 3.4):

- **bits**: one sign bit per dimension, dimensions/8 bytes. Candidates are the
  passages whose bits differ least from the question's (Hamming distance,
  through XOR and ``int.bit_count``), CANDIDATES of them.
- **int8**: each value times 127, rounded, one signed byte per dimension. The
  candidates are scored again by the dot product of the question's full vector
  with these, and the best ``limit`` are kept.

At 768 dimensions that is 96 + 768 bytes per passage. Binary search with this
rescoring kept about 96 % of the retrieval quality of full vectors in the
Hugging Face study the design cites; no NumPy and no SQLite extension is needed.

Keyword and meaning results are merged by reciprocal rank fusion: each list adds
1 / (RRF_K + rank) to a passage's score, with RRF_K = 60 (Cormack, Clarke and
Büttcher, SIGIR 2009). It needs no calibration between BM25 and cosine scores.
"""

from __future__ import annotations

import heapq
import math
from array import array

# Candidates found by Hamming distance, then scored with the full question vector.
CANDIDATES = 200
# Results of each list that go into the fusion.
FUSED_DEPTH = 50
RRF_K = 60
# Vector sizes accepted from a server; anything outside is the wrong shape.
MIN_DIMENSIONS = 8
MAX_DIMENSIONS = 8192


def unit(values) -> list[float]:
    """values as a unit-length list of floats; ValueError when they cannot be one."""
    if not isinstance(values, list) or not MIN_DIMENSIONS <= len(values) <= MAX_DIMENSIONS:
        raise ValueError("not a vector of a usable size")
    floats = []
    for value in values:
        if type(value) not in (int, float) or not math.isfinite(value):
            raise ValueError("a vector holds something other than finite numbers")
        floats.append(float(value))
    norm = math.sqrt(math.fsum(value * value for value in floats))
    if norm == 0.0:
        raise ValueError("a vector of zeros")
    return [value / norm for value in floats]


def pack(vector: list[float]) -> tuple[bytes, bytes]:
    """(bits, int8) of a unit vector: sign bits, most significant first, and bytes of
    round(127 * value)."""
    bits = bytearray((len(vector) + 7) // 8)
    for position, value in enumerate(vector):
        if value > 0:
            bits[position >> 3] |= 0x80 >> (position & 7)
    quantized = array("b", (max(-127, min(127, round(127 * value))) for value in vector))
    return bytes(bits), quantized.tobytes()


def bits_number(bits: bytes) -> int:
    """The sign bits as one Python integer, for XOR and bit_count."""
    return int.from_bytes(bits, "big")


def query_form(vector: list[float]) -> tuple[int, list[float]]:
    bits, _ = pack(vector)
    return bits_number(bits), vector


def nearest_bits(question: int, numbers: list[int], count: int = CANDIDATES) -> list[int]:
    """Positions in numbers of the ``count`` closest by Hamming distance, closest first."""
    distances = [(question ^ number).bit_count() for number in numbers]
    return heapq.nsmallest(count, range(len(distances)), key=distances.__getitem__)


def rescore(vector: list[float], int8: bytes) -> float:
    """The cosine of a unit question vector with a stored int8 vector."""
    return math.sumprod(vector, array("b", int8)) / 127.0


def fuse(*rankings: list) -> list[tuple[object, float]]:
    """Reciprocal rank fusion of ranked lists of keys: (key, score), best first.

    A key in several lists adds its scores. Ties keep the order in which the keys
    first appear, the first list first, so the result is the same on every run.
    """
    scores: dict[object, float] = {}
    order: dict[object, int] = {}
    for ranking in rankings:
        for rank, key in enumerate(ranking, 1):
            scores[key] = scores.get(key, 0.0) + 1.0 / (RRF_K + rank)
            order.setdefault(key, len(order))
    return sorted(scores.items(), key=lambda item: (-item[1], order[item[0]]))
