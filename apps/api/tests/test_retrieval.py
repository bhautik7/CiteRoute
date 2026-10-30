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
