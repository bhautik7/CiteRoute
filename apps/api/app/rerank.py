"""Reranking: Cohere (REST) -> local cross-encoder -> lexical scorer -> original order.

Every stage is best-effort: a reranker failure must never fail a request. Order of
attempts (each only if the previous one is unavailable or raised):

1. Cohere ``/v2/rerank`` over httpx (needs ``COHERE_API_KEY``; 10 s timeout; at most one
   retry on 429/5xx or a timeout). The key goes in the ``Authorization`` header only and
   is never logged or put in exception text.
2. A local ONNX cross-encoder via ``fastembed`` (no torch). Imported and loaded lazily on
   first fallback use; if the package or model weights are unavailable (e.g. offline) it
   is skipped.
3. A deterministic BM25-style lexical-overlap scorer (pure Python).
4. As an absolute last resort, the input order truncated to ``top_k``.

The returned ``Hit.score`` is the reranker's own score. Scores from different rerankers
(and from the retrieval fusion stage) are NOT comparable; use them only for ordering
within one result list.
"""

import importlib
import logging
import math
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from functools import lru_cache
from typing import Any, Protocol

import httpx

from app.config import get_settings
from app.sparse import K1, B, tokens
from app.vectorstore import Hit

log = logging.getLogger(__name__)

Scorer = Callable[[str, list[str]], list[float]]
RETRYABLE_STATUS = {429, 500, 502, 503, 504}
COHERE_COOLDOWN_SECONDS = 60.0
LOCAL_COOLDOWN_SECONDS = 300.0


class RerankerLike(Protocol):
    def rerank(self, query: str, hits: list[Hit], top_k: int = 6) -> list[Hit]: ...


class CohereError(RuntimeError):
    """Cohere rerank failed. Messages never include the API key."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


def lexical_scorer(query: str, texts: list[str]) -> list[float]:
    """BM25 over the candidate set (IDF from the candidates themselves)."""
    q_terms = set(tokens(query))
    docs = [Counter(tokens(t)) for t in texts]
    if not q_terms or not docs:
        return [0.0] * len(texts)
    n = len(docs)
    avg_len = (sum(sum(d.values()) for d in docs) / n) or 1.0
    scores: list[float] = []
    for d in docs:
        length = sum(d.values())
        score = 0.0
        for term in q_terms:
            tf = d.get(term, 0)
            if not tf:
                continue
            df = sum(1 for other in docs if term in other)
            idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
            score += idf * tf * (K1 + 1) / (tf + K1 * (1 - B + B * length / avg_len))
        scores.append(score)
    return scores


class FastembedScorer:
    """Lazy wrapper around fastembed's ONNX cross-encoder. Raises if unavailable."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        self._model: Any = None

    def __call__(self, query: str, texts: list[str]) -> list[float]:
        if self._model is None:
            # importlib: fastembed is an optional extra, so mypy may not see it
            module = importlib.import_module("fastembed.rerank.cross_encoder")
            self._model = module.TextCrossEncoder(model_name=self.model_name)
        return [float(s) for s in self._model.rerank(query, texts)]


class Reranker:
    def __init__(
        self,
        api_key: str,
        model: str = "rerank-v3.5",
        url: str = "https://api.cohere.com/v2/rerank",
        timeout: float = 10.0,
        local_scorer: Scorer | None = None,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._api_key = api_key
        self._model = model
        self._url = url
        self._timeout = timeout
        self._local = local_scorer
        self._client = client
        self._sleep = sleep
        self._clock = clock
        self._cohere_skip_until = 0.0
        self._cohere_disabled = False  # 401/403: bad key, skip until restart
        self._local_skip_until = 0.0
        # Diagnostic only (which stage served the latest call); not request-safe when the
        # reranker is shared across threads.
        self.last_used = ""

    # -- public ---------------------------------------------------------------------

    def rerank(self, query: str, hits: list[Hit], top_k: int = 6) -> list[Hit]:
        if not hits:
            return []
        stages: list[tuple[str, Callable[[], list[Hit]]]] = []
        now = self._clock()
        if self._api_key and not self._cohere_disabled and now >= self._cohere_skip_until:
            stages.append(("cohere", lambda: self._cohere(query, hits, top_k)))
        local = self._local
        if local is not None and now >= self._local_skip_until:
            stages.append(("local", lambda: self._score_with(local, query, hits, top_k)))
        stages.append(("lexical", lambda: self._score_with(lexical_scorer, query, hits, top_k)))
        for name, run in stages:
            try:
                out = run()
            except Exception as exc:
                # type only: messages could embed request details
                if name == "cohere":
                    self._cohere_skip_until = now + COHERE_COOLDOWN_SECONDS
                    if isinstance(exc, CohereError) and exc.status in (401, 403):
                        self._cohere_disabled = True
                elif name == "local":
                    self._local_skip_until = now + LOCAL_COOLDOWN_SECONDS
                log.warning("reranker %s failed (%s); falling back", name, type(exc).__name__)
                continue
            self.last_used = name
            log.info("reranked %d hits with %s", len(hits), name)
            return out
        self.last_used = "original"
        log.error("all rerankers failed; returning original order")
        return hits[:top_k]

    # -- stages ---------------------------------------------------------------------

    def _score_with(self, scorer: Scorer, query: str, hits: list[Hit], top_k: int) -> list[Hit]:
        scores = scorer(query, [h.text for h in hits])
        if len(scores) != len(hits):
            raise RuntimeError("scorer returned wrong number of scores")
        order = sorted(range(len(hits)), key=lambda i: scores[i], reverse=True)
        return [replace(hits[i], score=float(scores[i])) for i in order[:top_k]]

    def _cohere(self, query: str, hits: list[Hit], top_k: int) -> list[Hit]:
        payload = {
            "model": self._model,
            "query": query,
            "documents": [h.text for h in hits],
            "top_n": min(top_k, len(hits)),
        }
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        if self._client is None:
            self._client = httpx.Client()
        client = self._client
        resp: httpx.Response | None = None
        for attempt in range(2):
            try:
                resp = client.post(self._url, json=payload, headers=headers, timeout=self._timeout)
            except httpx.TransportError as exc:
                if attempt == 0:
                    self._sleep(0.5)
                    continue
                raise CohereError(f"Cohere request failed: {type(exc).__name__}") from None
            if resp.status_code in RETRYABLE_STATUS and attempt == 0:
                self._sleep(0.5)
                continue
            break
        assert resp is not None
        if resp.status_code != 200:
            raise CohereError(f"Cohere rerank returned HTTP {resp.status_code}", resp.status_code)
        try:
            results = resp.json()["results"]
            out = [
                replace(hits[int(r["index"])], score=float(r["relevance_score"])) for r in results
            ]
        except (KeyError, ValueError, IndexError, TypeError):
            raise CohereError("Cohere rerank returned an unexpected response") from None
        if not out:
            raise CohereError("Cohere rerank returned no results")
        return sorted(out, key=lambda h: h.score, reverse=True)[:top_k]


@lru_cache(maxsize=1)
def get_reranker() -> Reranker:
    s = get_settings()
    return Reranker(
        api_key=s.cohere_api_key,
        model=s.cohere_rerank_model,
        url=s.cohere_rerank_url,
        timeout=s.rerank_timeout_seconds,
        local_scorer=FastembedScorer(s.local_rerank_model),
    )
