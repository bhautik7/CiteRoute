"""Local BM25-style sparse vectors (no network, no model download).

Text is lower-cased and split into Unicode word runs (``\\w+``). Each distinct token is
mapped to a uint32 index with CRC-32 of its UTF-8 bytes: stable across processes and
machines (unlike Python's randomised ``hash()``); collisions are rare and only merge two
terms' weights. Values are the BM25 term-frequency component

    tf * (k1 + 1) / (tf + k1 * (1 - b + b * len / AVG_LEN))

with a fixed ``AVG_LEN`` (chunks are token-bounded, so a constant is a fair estimate).
The IDF half of BM25 is computed server-side: the Qdrant sparse vector is configured
with ``Modifier.IDF``, which keeps IDF correct as documents are added and removed.
Queries go through the same ``encode``; for a single query all terms share one length,
so this only scales query weights uniformly (repeated query terms count more).
"""

import re
import zlib
from collections import Counter
from dataclasses import dataclass, field

K1 = 1.2
B = 0.75
AVG_LEN = 250.0
_WORD = re.compile(r"\w+")


@dataclass(frozen=True)
class SparseVec:
    indices: list[int] = field(default_factory=list)
    values: list[float] = field(default_factory=list)


def tokens(text: str) -> list[str]:
    return _WORD.findall(text.lower())


def token_id(token: str) -> int:
    return zlib.crc32(token.encode("utf-8"))


def encode(text: str) -> SparseVec:
    toks = tokens(text)
    if not toks:
        return SparseVec()
    norm = K1 * (1 - B + B * len(toks) / AVG_LEN)
    weights: dict[int, float] = {}
    for tok, tf in Counter(toks).items():
        tid = token_id(tok)
        weights[tid] = weights.get(tid, 0.0) + tf * (K1 + 1) / (tf + norm)
    indices = sorted(weights)
    return SparseVec(indices=indices, values=[weights[i] for i in indices])
