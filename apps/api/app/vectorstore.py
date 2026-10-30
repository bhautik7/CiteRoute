"""Qdrant hybrid store: one collection, named ``dense`` + ``sparse`` vectors per chunk.

* Point ids are ``uuid5(doc_id:ord)``, so re-indexing a document overwrites its points;
  after the upsert any older points of that document that were not rewritten are
  deleted, so retries and duplicate deliveries leave neither duplicates nor stale chunks.
* Payload: ``workspace``, ``doc_id``, ``ord``, ``text``, ``heading_path``, ``title``;
  ``workspace`` and ``doc_id`` have keyword payload indexes.
* ``search`` always filters on ``workspace`` (required) and fuses a dense and a sparse
  prefetch with Qdrant's server-side Reciprocal Rank Fusion (query API).
* The sparse vector uses ``Modifier.IDF`` (see ``app.sparse``).

Qdrant errors are not caught here: they propagate so the ingestion task retries.
"""

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache, partial
from typing import Any, TypeVar

from qdrant_client import QdrantClient, models
from qdrant_client.http.exceptions import UnexpectedResponse

from app.config import get_settings
from app.ingest.chunker import Chunk
from app.sparse import SparseVec

DENSE = "dense"
SPARSE = "sparse"
UPSERT_BATCH = 128
_POINT_NS = uuid.UUID("6f1c7a52-2c0e-4a8e-9a57-0d4f3b1e8c21")
T = TypeVar("T")


class VectorStoreError(RuntimeError):
    """Misconfiguration such as a collection/embedding dimension mismatch."""


@dataclass
class Hit:
    chunk_id: str
    doc_id: str
    text: str
    heading_path: list[str]
    score: float
    title: str = ""
    ord: int = 0


def point_id(doc_id: str, ord: int) -> str:
    return str(uuid.uuid5(_POINT_NS, f"{doc_id}:{ord}"))


def _match(key: str, value: str) -> models.FieldCondition:
    return models.FieldCondition(key=key, match=models.MatchValue(value=value))


def _collection_missing(exc: Exception) -> bool:
    if isinstance(exc, UnexpectedResponse):
        return exc.status_code == 404
    # local (:memory:) mode raises ValueError("Collection ... not found")
    return isinstance(exc, ValueError) and "not found" in str(exc).lower()


class VectorStore:
    def __init__(self, client: QdrantClient, collection: str, dim: int) -> None:
        self.client = client
        self.collection = collection
        self.dim = dim
        self._ready = False

    # -- collection -------------------------------------------------------------------

    def ensure_collection(self) -> None:
        """Create the collection if missing; verify its vector config if it exists."""
        if not self.client.collection_exists(self.collection):
            try:
                self.client.create_collection(
                    self.collection,
                    vectors_config={
                        DENSE: models.VectorParams(size=self.dim, distance=models.Distance.COSINE)
                    },
                    sparse_vectors_config={
                        SPARSE: models.SparseVectorParams(modifier=models.Modifier.IDF)
                    },
                )
            except (UnexpectedResponse, ValueError):
                # another worker created it concurrently; verified below
                if not self.client.collection_exists(self.collection):
                    raise
        self._verify()
        for key in ("workspace", "doc_id"):
            self.client.create_payload_index(
                self.collection, field_name=key, field_schema=models.PayloadSchemaType.KEYWORD
            )
        self._ready = True

    def _verify(self) -> None:
        params = self.client.get_collection(self.collection).config.params
        vectors = params.vectors
        dense = vectors.get(DENSE) if isinstance(vectors, dict) else None
        if dense is None:
            raise VectorStoreError(
                f"Qdrant collection {self.collection!r} has no named {DENSE!r} vector; "
                "point QDRANT_COLLECTION at a new collection"
            )
        if dense.size != self.dim:
            raise VectorStoreError(
                f"Qdrant collection {self.collection!r} has dense dimension {dense.size} but "
                f"EMBEDDING_DIM is {self.dim}; use a new QDRANT_COLLECTION or fix EMBEDDING_DIM"
            )
        if not params.sparse_vectors or SPARSE not in params.sparse_vectors:
            raise VectorStoreError(
                f"Qdrant collection {self.collection!r} has no {SPARSE!r} sparse vector"
            )

    def _ensure(self) -> None:
        if not self._ready:
            self.ensure_collection()

    def _call(self, op: Callable[[], T]) -> T:
        """Run ``op``; if the collection vanished (e.g. dropped by hand), recreate it once
        and retry."""
        self._ensure()
        try:
            return op()
        except (UnexpectedResponse, ValueError) as exc:
            if not _collection_missing(exc):
                raise
            self._ready = False
            self.ensure_collection()
            return op()

    # -- writes -----------------------------------------------------------------------

    def upsert(
        self,
        workspace: str,
        doc_id: str,
        chunks: list[Chunk],
        dense: list[list[float]],
        sparse: list[SparseVec],
        *,
        title: str = "",
        prune: bool = True,
    ) -> None:
        """Write ``chunks`` (point ids are deterministic, so this overwrites). With
        ``prune`` (default) the document's other points are then removed; pass
        ``prune=False`` when upserting a document batch by batch and call
        ``prune_document`` once at the end."""
        if not workspace:
            raise ValueError("workspace is required")
        if not len(chunks) == len(dense) == len(sparse):
            raise ValueError("chunks, dense and sparse must have the same length")
        for vec in dense:
            if len(vec) != self.dim:
                raise VectorStoreError(
                    f"dense vector dimension {len(vec)} does not match collection dimension "
                    f"{self.dim}"
                )
        points = [
            models.PointStruct(
                id=point_id(doc_id, c.ord),
                vector={
                    DENSE: d,
                    SPARSE: models.SparseVector(indices=s.indices, values=s.values),
                },
                payload={
                    "workspace": workspace,
                    "doc_id": doc_id,
                    "ord": c.ord,
                    "text": c.text,
                    "heading_path": list(c.heading_path),
                    "title": title,
                },
            )
            for c, d, s in zip(chunks, dense, sparse, strict=True)
        ]
        for start in range(0, len(points), UPSERT_BATCH):
            batch = points[start : start + UPSERT_BATCH]
            self._call(partial(self.client.upsert, self.collection, batch, wait=True))
        if prune:
            self.prune_document(doc_id, keep_ords=[c.ord for c in chunks])

    def prune_document(self, doc_id: str, keep_ords: list[int]) -> None:
        """Delete the document's points except those for ``keep_ords`` (drops chunks
        left over from an earlier, longer version of the document)."""
        keep: list[models.ExtendedPointId] = [point_id(doc_id, o) for o in keep_ords]
        stale = models.Filter(
            must=[_match("doc_id", doc_id)],
            must_not=[models.HasIdCondition(has_id=keep)] if keep else None,
        )
        self._call(
            lambda: self.client.delete(
                self.collection, models.FilterSelector(filter=stale), wait=True
            )
        )

    def delete_document(self, doc_id: str) -> None:
        selector = models.FilterSelector(filter=models.Filter(must=[_match("doc_id", doc_id)]))
        self._call(lambda: self.client.delete(self.collection, selector, wait=True))

    # -- reads ------------------------------------------------------------------------

    def count(self, *, doc_id: str | None = None, workspace: str | None = None) -> int:
        must = [_match(k, v) for k, v in (("doc_id", doc_id), ("workspace", workspace)) if v]
        flt = models.Filter(must=list(must)) if must else None
        return self._call(
            lambda: self.client.count(self.collection, count_filter=flt, exact=True).count
        )

    def search(
        self, dense: list[float] | None, sparse: SparseVec, workspace: str, limit: int = 30
    ) -> list[Hit]:
        if not workspace:
            raise ValueError("workspace is required for search")
        flt = models.Filter(must=[_match("workspace", workspace)])
        candidates = max(limit * 2, 50)
        prefetch: list[models.Prefetch] = []
        if dense is not None:
            prefetch.append(models.Prefetch(query=dense, using=DENSE, filter=flt, limit=candidates))
        if sparse.indices:
            prefetch.append(
                models.Prefetch(
                    query=models.SparseVector(indices=sparse.indices, values=sparse.values),
                    using=SPARSE,
                    filter=flt,
                    limit=candidates,
                )
            )
        if not prefetch:
            return []  # sparse-only search with no query terms
        result = self._call(
            lambda: self.client.query_points(
                self.collection,
                prefetch=prefetch,
                query=models.FusionQuery(fusion=models.Fusion.RRF),
                query_filter=flt,
                limit=limit,
                with_payload=True,
            )
        )
        return [_hit(p) for p in result.points]


def _hit(point: models.ScoredPoint) -> Hit:
    payload: dict[str, Any] = point.payload or {}
    return Hit(
        chunk_id=str(point.id),
        doc_id=str(payload.get("doc_id", "")),
        text=str(payload.get("text", "")),
        heading_path=[str(h) for h in payload.get("heading_path", [])],
        score=float(point.score),
        title=str(payload.get("title", "")),
        ord=int(payload.get("ord", 0)),
    )


@lru_cache(maxsize=1)
def get_vector_store() -> VectorStore:
    s = get_settings()
    client = QdrantClient(
        url=s.qdrant_url, api_key=s.qdrant_api_key or None, timeout=s.qdrant_timeout_seconds
    )
    return VectorStore(client, collection=s.qdrant_collection, dim=s.embedding_dim)
