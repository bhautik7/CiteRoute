"""A deterministic, offline dense embedder for the eval (no network, no model files).

Signed feature hashing ("hashing trick") over two feature families, then L2
normalisation:

* whole words (lower-cased ``\\w+`` runs, minus a few stop words), weight ``1 + ln(tf)``;
* character trigrams of each word padded with ``#`` (``#upl``, ``upl``, ...), at
  ``CHAR_WEIGHT`` per occurrence, so morphological variants ("upload" / "uploading")
  still overlap.

It is lexical, not semantic: it cannot match synonyms ("sign in" vs "authentication"),
so offline numbers are a floor for what the real Gemini embeddings achieve. It implements
the same ``Embedder`` interface as ``GeminiEmbedder`` and is used only by the eval.
"""

import hashlib
import math
from collections import Counter

from app.embeddings import Embedder
from app.sparse import tokens

CHAR_WEIGHT = 0.3
_STOPWORD_TEXT = (
    "a an and are as at be by can do does for from how i in is it its of on or that the "
    "this to was what when where which who why will with"
)
STOPWORDS = frozenset(_STOPWORD_TEXT.split())


def _bucket(feature: str, dim: int) -> tuple[int, float]:
    h = int.from_bytes(hashlib.blake2b(feature.encode("utf-8"), digest_size=8).digest(), "big")
    return h % dim, 1.0 if (h >> 63) & 1 else -1.0


class HashingEmbedder(Embedder):
    def __init__(self, dim: int = 512, batch_size: int = 100) -> None:
        if dim < 1:
            raise ValueError("dim must be >= 1")
        self.dim = dim
        self.batch_size = batch_size

    def _vector(self, text: str) -> list[float]:
        words = Counter(t for t in tokens(text) if t not in STOPWORDS)
        grams: Counter[str] = Counter()
        for word, tf in words.items():
            padded = f"#{word}#"
            for i in range(max(1, len(padded) - 2)):
                grams[padded[i : i + 3]] += tf
        vec = [0.0] * self.dim
        for feats, prefix, scale in ((words, "w:", 1.0), (grams, "c:", CHAR_WEIGHT)):
            for feat, tf in feats.items():
                idx, sign = _bucket(prefix + feat, self.dim)
                vec[idx] += sign * scale * (1.0 + math.log(tf))
        norm = math.sqrt(sum(x * x for x in vec))
        return [x / norm for x in vec] if norm else vec

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._vector(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        return self._vector(text)
