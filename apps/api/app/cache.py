"""A small fail-soft Redis cache, used for query embeddings.

``Cache.get`` returns ``None`` (a miss) and ``Cache.set`` does nothing when Redis is
unset, down or behind an open breaker (``app.redis_client``), so callers behave exactly as
without a cache.

Query embeddings are cached under ``emb:v1:<sha256(embedder, model, dim, task, text)>``
as little-endian float32 (``dim * 4`` bytes; Qdrant stores float32 anyway, so search
results are unchanged). The key holds no workspace, and that is deliberate and safe: an
embedding is a pure function of the model and the query text, carries no document data,
and every search is still filtered by workspace in Qdrant. Hashing keeps query text out of
key names. Do not put per-user or per-workspace data (answers, hits, sessions) in this
cache without a workspace-scoped key.
"""

import hashlib
import logging
import struct

from app import metrics, redis_client
from app.config import get_settings
from app.embeddings import Embedder
from app.redis_client import RedisGuard, RedisLike

log = logging.getLogger(__name__)

EMBEDDING_PREFIX = "emb:v1"
METRICS_NAME = "query_embedding"  # cache_hits_total / cache_misses_total label


class Cache:
    def __init__(self, guard: RedisGuard) -> None:
        self._guard = guard

    def get(self, key: str) -> bytes | None:
        def op(client: RedisLike) -> bytes | None:
            value = client.get(key)
            return value if isinstance(value, bytes) else None

        return self._guard.run(op, default=None)

    def set(self, key: str, value: bytes, ttl_s: int) -> None:
        if ttl_s <= 0:
            return

        def op(client: RedisLike) -> None:
            client.set(key, value, ex=ttl_s)

        self._guard.run(op, default=None)


def get_query_cache() -> Cache:
    return Cache(redis_client.get_redis_guard())


def query_embedding_key(embedder: Embedder, text: str) -> str:
    model = str(getattr(embedder, "model", ""))
    parts = (type(embedder).__name__, model, str(embedder.dim), "query", text)
    return f"{EMBEDDING_PREFIX}:{hashlib.sha256(chr(31).join(parts).encode()).hexdigest()}"


def encode_vector(vector: list[float]) -> bytes:
    return struct.pack(f"<{len(vector)}f", *vector)


def decode_vector(raw: bytes, dim: int) -> list[float] | None:
    if len(raw) != dim * 4:
        return None
    return list(struct.unpack(f"<{dim}f", raw))


def cached_query_embedding(
    embedder: Embedder,
    text: str,
    *,
    cache: Cache | None = None,
    ttl_s: int | None = None,
) -> list[float]:
    """``embedder.embed_query(text)``, served from / stored to the cache when possible.

    Embedding errors propagate and are never cached. An embedder without an integer
    ``dim`` (duck-typed stand-ins) is called directly: cached entries could not be checked.
    """
    ttl = get_settings().query_embedding_cache_ttl_seconds if ttl_s is None else ttl_s
    if ttl <= 0 or not isinstance(getattr(embedder, "dim", None), int):
        return embedder.embed_query(text)
    store = cache or get_query_cache()
    key = query_embedding_key(embedder, text)
    raw = store.get(key)
    if raw is not None:
        vector = decode_vector(raw, embedder.dim)
        if vector is not None:
            metrics.record_cache(METRICS_NAME, hit=True)
            return vector
        log.warning("ignoring malformed cached query embedding")
    # a miss also when Redis is unset or down (the guard answers None)
    metrics.record_cache(METRICS_NAME, hit=False)
    vector = embedder.embed_query(text)
    store.set(key, encode_vector(vector), ttl)
    return vector
