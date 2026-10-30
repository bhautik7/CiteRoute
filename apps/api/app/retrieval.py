"""Query path step: (optional rewrite) -> hybrid search (30 candidates) -> rerank (top 6).

The rewrite step is injected (``rewriter``) so retrieval does not depend on the LLM
client; it defaults to identity and is skipped when there is no history. A rewriter that
raises or returns blank text falls back to the original query.
"""

import logging
from collections.abc import Callable

from app import embeddings, sparse, vectorstore
from app.config import get_settings
from app.models import Message
from app.rerank import RerankerLike, get_reranker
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
        self._candidates = candidates or settings.retrieval_candidates
        self._top_k = top_k or settings.retrieval_top_k

    def retrieve(self, query: str, history: list[Message], workspace: str) -> list[Hit]:
        if not workspace:
            raise ValueError("workspace is required")
        if not query.strip():
            return []
        search_query = query
        if history:
            try:
                search_query = self._rewriter(query, history).strip() or query
            except Exception as exc:
                log.warning("query rewrite failed (%s); using original", type(exc).__name__)
        dense = embeddings.get_embedder().embed_query(search_query)
        hits = vectorstore.get_vector_store().search(
            dense, sparse.encode(search_query), workspace, limit=self._candidates
        )
        if not hits:
            return []
        reranker = self._reranker or get_reranker()
        return reranker.rerank(search_query, hits, top_k=self._top_k)
