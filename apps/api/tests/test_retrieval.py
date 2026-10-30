import uuid

from app import embeddings, sparse, vectorstore
from app.ingest.chunker import Chunk
from app.models import Message
from app.retrieval import Retriever
from app.vectorstore import Hit


class SpyReranker:
    def __init__(self) -> None:
        self.calls: list[tuple[str, int, int]] = []

    def rerank(self, query: str, hits: list[Hit], top_k: int = 6) -> list[Hit]:
        self.calls.append((query, len(hits), top_k))
        return hits[:top_k]


def _index(workspace: str, texts: list[str]) -> None:
    emb = embeddings.get_embedder()
    chunks = [Chunk(ord=i, text=t, heading_path=[]) for i, t in enumerate(texts)]
    vectorstore.get_vector_store().upsert(
        workspace,
        str(uuid.uuid4()),
        chunks,
        emb.embed_documents(texts),
        [sparse.encode(t) for t in texts],
        title="T",
    )


def _history() -> list[Message]:
    return [Message(role="user", content="earlier question")]


def test_retrieve_returns_at_most_6() -> None:
    _index("owner", [f"report number {i} about revenue" for i in range(40)])
    spy = SpyReranker()
    hits = Retriever(reranker=spy).retrieve("revenue report", [], "owner")
    assert len(hits) == 6
    assert spy.calls == [("revenue report", 30, 6)]


def test_retrieve_no_hits_returns_empty_list() -> None:
    spy = SpyReranker()
    assert Retriever(reranker=spy).retrieve("anything", [], "owner") == []
    assert spy.calls == []


def test_retrieve_respects_workspace() -> None:
    _index("owner", ["alpha secret plan"])
    _index("demo", ["alpha public plan"])
    hits = Retriever(reranker=SpyReranker()).retrieve("alpha plan", [], "demo")
    assert [h.text for h in hits] == ["alpha public plan"]


def test_empty_query_skips_embedder_and_qdrant(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    def boom(*a: object, **k: object) -> None:
        raise AssertionError("must not be called")

    monkeypatch.setattr(embeddings, "get_embedder", boom)
    monkeypatch.setattr(vectorstore, "get_vector_store", boom)
    r = Retriever(reranker=SpyReranker())
    assert r.retrieve("", [], "owner") == []
    assert r.retrieve("   \n", _history(), "owner") == []


def test_rewriter_skipped_on_empty_history() -> None:
    _index("owner", ["alpha plan"])
    calls: list[str] = []

    def rewriter(q: str, h: list[Message]) -> str:
        calls.append(q)
        return q

    Retriever(rewriter=rewriter, reranker=SpyReranker()).retrieve("alpha", [], "owner")
    assert calls == []


def test_rewriter_used_with_history() -> None:
    _index("owner", ["alpha plan"])
    spy = SpyReranker()
    seen: list[tuple[str, int]] = []

    def rewriter(q: str, h: list[Message]) -> str:
        seen.append((q, len(h)))
        return "alpha plan rewritten"

    Retriever(rewriter=rewriter, reranker=spy).retrieve("and that?", _history(), "owner")
    assert seen == [("and that?", 1)]
    assert spy.calls[0][0] == "alpha plan rewritten"


def test_rewriter_failure_or_blank_falls_back_to_original_query() -> None:
    _index("owner", ["alpha plan"])
    spy = SpyReranker()

    def rewriter(q: str, h: list[Message]) -> str:
        raise RuntimeError("llm down")

    Retriever(rewriter=rewriter, reranker=spy).retrieve("alpha", _history(), "owner")
    assert spy.calls[0][0] == "alpha"


def test_embedder_failure_falls_back_to_sparse_only(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    _index("owner", ["zebra crossing rules"])
    _index("demo", ["zebra crossing demo"])

    class Boom:
        def embed_query(self, text: str) -> list[float]:
            raise embeddings.EmbeddingUnavailable("down")

    monkeypatch.setattr(embeddings, "get_embedder", lambda: Boom())
    hits = Retriever(reranker=SpyReranker()).retrieve("zebra", [], "owner")
    assert [h.text for h in hits] == ["zebra crossing rules"]


def test_sparse_only_search_filters_workspace_and_empty_tokens() -> None:
    _index("owner", ["zebra one"])
    _index("demo", ["zebra two"])
    store = vectorstore.get_vector_store()
    hits = store.search(None, sparse.encode("zebra"), "demo")
    assert [h.text for h in hits] == ["zebra two"]
    assert store.search(None, sparse.encode("!!!"), "demo") == []


def test_embedder_failure_and_no_tokens_returns_empty(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    class Boom:
        def embed_query(self, text: str) -> list[float]:
            raise embeddings.EmbeddingError("bad")

    monkeypatch.setattr(embeddings, "get_embedder", lambda: Boom())
    assert Retriever(reranker=SpyReranker()).retrieve("!!!", [], "owner") == []


def test_invalid_candidates_or_top_k_rejected() -> None:
    import pytest

    for kwargs in ({"candidates": 0}, {"top_k": 0}, {"top_k": -1}):
        with pytest.raises(ValueError):
            Retriever(reranker=SpyReranker(), **kwargs)  # type: ignore[arg-type]
