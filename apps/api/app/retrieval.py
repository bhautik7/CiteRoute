"""Note: after reranking, ``Hit.score`` is the reranker's score; downstream code must not
threshold on it (scores differ per reranker and are not comparable).

Query path step: (optional rewrite) -> hybrid search (30 candidates) -> rerank (top 6).

The rewrite step is injected (``rewriter``) so retrieval does not depend on the LLM
client; it defaults to identity and is skipped when there is no history. A rewriter that
raises or returns blank text falls back to the original query.

Tracing: the rewrite and rerank steps are ``rag.rewrite`` / ``rag.rerank`` spans (children
of the caller's ``rag.retrieve``); attributes are flags and counts, never query text.
"""

import logging
from collections.abc import Callable

from app import cache, embeddings, metrics, sparse, vectorstore
from app.config import get_settings
from app.embeddings import EmbeddingError
from app.models import Message
from app.rerank import RerankerLike, get_reranker
from app.telemetry import mark_error, stage_span
from app.vectorstore import Hit

log = logging.getLogger(__name__)

Rewriter = Callable[[str, list[Message]], str]


def identity_rewriter(query: str, history: list[Message]) -> str:
    return query


class Retriever:
    def __init__(
        self,
        rewriter: Rewriter = identity_rewriter,
        reranker: RerankerLike | None = None,
        candidates: int | None = None,
        top_k: int | None = None,
    ) -> None:
        settings = get_settings()
        self._rewriter = rewriter
        self._reranker = reranker
        self._candidates = settings.retrieval_candidates if candidates is None else candidates
        self._top_k = settings.retrieval_top_k if top_k is None else top_k
        if self._candidates < 1 or self._top_k < 1:
            raise ValueError("candidates and top_k must be >= 1")

    def retrieve(self, query: str, history: list[Message], workspace: str) -> list[Hit]:
        if not workspace:
            raise ValueError("workspace is required")
        if not query.strip():
            return []
        search_query = self._rewrite(query, history)
        dense: list[float] | None
        try:
            # Redis-cached (workspace independent; a no-op without Redis, see app.cache)
            dense = cache.cached_query_embedding(embeddings.get_embedder(), search_query)
        except EmbeddingError as exc:
            log.warning("embedding failed (%s); sparse-only search", type(exc).__name__)
            metrics.record_degraded("sparse_only")
            dense = None
        hits = vectorstore.get_vector_store().search(
            dense, sparse.encode(search_query), workspace, limit=self._candidates
        )
        if not hits:
            return []
        reranker = self._reranker or get_reranker()
        with stage_span("rag.rerank") as span:
            span.set_attribute("rag.rerank.candidates", len(hits))
            span.set_attribute("rag.rerank.top_k", self._top_k)
            span.set_attribute("rag.rerank.dense", dense is not None)
            ranked = reranker.rerank(search_query, hits, top_k=self._top_k)
            span.set_attribute("rag.rerank.results", len(ranked))
            # which stage served (cohere/local/lexical); diagnostic, may race across threads
            backend = getattr(reranker, "last_used", "")
            span.set_attribute("rag.reranker", backend or type(reranker).__name__)
            return ranked

    def _rewrite(self, query: str, history: list[Message]) -> str:
        """The search query: the rewriter's standalone version, or ``query`` itself."""
        with stage_span("rag.rewrite") as span:
            span.set_attribute("rag.history.messages", len(history))
            span.set_attribute("rag.rewrite.applied", bool(history))
            if not history:
                return query
            try:
                rewritten = self._rewriter(query, history).strip()
            except Exception as exc:
                log.warning("query rewrite failed (%s); using original", type(exc).__name__)
                span.set_attribute("rag.rewrite.fallback", True)
                mark_error(span, exc)
                return query
            span.set_attribute("rag.rewrite.fallback", not rewritten)
            span.set_attribute("rag.rewrite.changed", bool(rewritten) and rewritten != query)
            span.set_attribute("rag.rewrite.chars", len(rewritten or query))
            return rewritten or query
