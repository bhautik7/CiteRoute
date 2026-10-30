import struct
import uuid

import pytest
from conftest import FakeRedis

from app import cache, embeddings, sparse, vectorstore
from app.cache import Cache, cached_query_embedding, query_embedding_key
from app.config import get_settings
from app.embeddings import EmbeddingError, FakeEmbedder
from app.ingest.chunker import Chunk
from app.redis_client import RedisGuard
from app.retrieval import Retriever
from app.vectorstore import Hit


class CountingEmbedder(FakeEmbedder):
    def __init__(self, dim: int = 32) -> None:
        super().__init__(dim=dim)
        self.query_calls: list[str] = []

    def embed_query(self, text: str) -> list[float]:
        self.query_calls.append(text)
        return super().embed_query(text)


class FailingEmbedder(FakeEmbedder):
    def embed_query(self, text: str) -> list[float]:
        raise EmbeddingError("quota")


class NoRerank:
    def rerank(self, query: str, hits: list[Hit], top_k: int = 6) -> list[Hit]:
        return hits[:top_k]


def test_cache_roundtrip_and_ttl(fake_redis: FakeRedis) -> None:
    c = Cache(RedisGuard(fake_redis))
    assert c.get("missing") is None
    c.set("k", b"\x00\x01value", ttl_s=60)
    assert c.get("k") == b"\x00\x01value"
    fake_redis.now += 59
    assert c.get("k") == b"\x00\x01value"
    fake_redis.now += 2
    assert c.get("k") is None


def test_cache_miss_on_redis_error(fake_redis: FakeRedis) -> None:
    c = Cache(RedisGuard(fake_redis))
    c.set("k", b"v", ttl_s=60)
    fake_redis.down = True
    assert c.get("k") is None
    c.set("k2", b"v", ttl_s=60)  # swallowed
    # breaker open: later calls do not even try Redis
    before = fake_redis.round_trips
    assert c.get("k") is None
    assert fake_redis.round_trips == before


def test_cache_disabled_without_redis_or_ttl(fake_redis: FakeRedis) -> None:
    off = Cache(RedisGuard(None))
    off.set("k", b"v", ttl_s=60)
    assert off.get("k") is None
    on = Cache(RedisGuard(fake_redis))
    on.set("k", b"v", ttl_s=0)
    assert fake_redis._data == {}  # ttl 0: nothing written
    assert on.get("k") is None


def test_query_embedding_key_depends_on_model_dim_and_text() -> None:
    a = FakeEmbedder(dim=32)
    k = query_embedding_key(a, "hello")
    assert k == query_embedding_key(FakeEmbedder(dim=32), "hello")
    assert k != query_embedding_key(a, "hello!")
    assert k != query_embedding_key(FakeEmbedder(dim=16), "hello")
    assert "hello" not in k  # hashed: no query text in Redis key names
    g1 = embeddings.GeminiEmbedder("key", "gemini-embedding-001", 32)
    g2 = embeddings.GeminiEmbedder("key", "text-embedding-004", 32)
    assert query_embedding_key(g1, "hello") != query_embedding_key(g2, "hello")


def test_cached_query_embedding_stores_float32_and_reuses(fake_redis: FakeRedis) -> None:
    emb = CountingEmbedder()
    c = Cache(RedisGuard(fake_redis))
    first = cached_query_embedding(emb, "what is rag", cache=c, ttl_s=60)
    second = cached_query_embedding(emb, "what is rag", cache=c, ttl_s=60)
    assert emb.query_calls == ["what is rag"]
    assert len(second) == 32
    expected = list(struct.unpack("<32f", struct.pack("<32f", *first)))
    assert second == expected
    [raw] = [v for v, _ in fake_redis._data.values()]
    assert len(raw) == 32 * 4  # compact float32


def test_cached_query_embedding_ignores_corrupt_entry(fake_redis: FakeRedis) -> None:
    emb = CountingEmbedder()
    c = Cache(RedisGuard(fake_redis))
    c.set(query_embedding_key(emb, "q"), b"garbage", ttl_s=60)
    assert cached_query_embedding(emb, "q", cache=c, ttl_s=60) == emb.embed_query("q")
    assert emb.query_calls == ["q", "q"]


def test_cached_query_embedding_does_not_cache_errors(fake_redis: FakeRedis) -> None:
    c = Cache(RedisGuard(fake_redis))
    with pytest.raises(EmbeddingError):
        cached_query_embedding(FailingEmbedder(), "q", cache=c, ttl_s=60)
    assert fake_redis._data == {}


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


def test_retrieval_uses_cache(monkeypatch: pytest.MonkeyPatch, fake_redis: FakeRedis) -> None:
    emb = CountingEmbedder()
    monkeypatch.setattr(embeddings, "get_embedder", lambda: emb)
    _index("owner", ["alpha revenue report", "beta hiring plan"])
    retriever = Retriever(reranker=NoRerank())
    first = retriever.retrieve("revenue report", [], "owner")
    second = retriever.retrieve("revenue report", [], "demo")  # embeddings are workspace-free
    third = retriever.retrieve("revenue report", [], "owner")
    assert emb.query_calls == ["revenue report"]
    assert [h.chunk_id for h in first] == [h.chunk_id for h in third]
    assert second == []  # the cached vector is still filtered by workspace in Qdrant


def test_retrieval_unchanged_when_redis_absent(monkeypatch: pytest.MonkeyPatch) -> None:
    emb = CountingEmbedder()
    monkeypatch.setattr(embeddings, "get_embedder", lambda: emb)
    monkeypatch.setattr(cache, "get_query_cache", lambda: Cache(RedisGuard(None)))
    _index("owner", ["alpha revenue report"])
    retriever = Retriever(reranker=NoRerank())
    assert retriever.retrieve("revenue", [], "owner")
    assert retriever.retrieve("revenue", [], "owner")
    assert emb.query_calls == ["revenue", "revenue"]


def test_retrieval_works_when_redis_down(
    monkeypatch: pytest.MonkeyPatch, fake_redis: FakeRedis
) -> None:
    emb = CountingEmbedder()
    monkeypatch.setattr(embeddings, "get_embedder", lambda: emb)
    _index("owner", ["alpha revenue report"])
    fake_redis.down = True
    assert Retriever(reranker=NoRerank()).retrieve("revenue", [], "owner")


def test_query_cache_ttl_from_settings() -> None:
    assert get_settings().query_embedding_cache_ttl_seconds > 0
