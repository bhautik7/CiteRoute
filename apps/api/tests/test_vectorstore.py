import uuid

import pytest
from qdrant_client import QdrantClient

from app import sparse
from app.embeddings import FakeEmbedder
from app.ingest.chunker import Chunk
from app.vectorstore import VectorStore, VectorStoreError, point_id

DIM = 16
embedder = FakeEmbedder(dim=DIM)


@pytest.fixture
def store() -> VectorStore:
    s = VectorStore(QdrantClient(":memory:"), collection="test_chunks", dim=DIM)
    s.ensure_collection()
    return s


def _chunks(*texts: str) -> list[Chunk]:
    return [Chunk(ord=i, text=t, heading_path=["Policies", f"S{i}"]) for i, t in enumerate(texts)]


def _index(
    store: VectorStore, workspace: str, doc_id: str, chunks: list[Chunk], title: str = "Doc"
) -> None:
    texts = [c.text for c in chunks]
    store.upsert(
        workspace,
        doc_id,
        chunks,
        embedder.embed_documents(texts),
        [sparse.encode(t) for t in texts],
        title=title,
    )


def _search(store: VectorStore, query: str, workspace: str, limit: int = 30) -> list[str]:
    hits = store.search(
        embedder.embed_query(query), sparse.encode(query), workspace=workspace, limit=limit
    )
    return [h.text for h in hits]


def test_upsert_then_search_returns_chunk(store: VectorStore) -> None:
    doc_id = str(uuid.uuid4())
    chunks = _chunks(
        "Employees get twenty days of annual leave.",
        "The office opens at nine.",
        "Expenses are reimbursed monthly.",
    )
    _index(store, "owner", doc_id, chunks, title="Handbook")

    hits = store.search(
        embedder.embed_query("Employees get twenty days of annual leave."),
        sparse.encode("annual leave"),
        workspace="owner",
    )
    assert hits, "expected at least one hit"
    top = hits[0]
    assert top.text == chunks[0].text
    assert top.doc_id == doc_id
    assert top.heading_path == ["Policies", "S0"]
    assert top.title == "Handbook"
    assert top.ord == 0
    assert top.chunk_id == point_id(doc_id, 0)
    assert top.score > 0
    assert [h.score for h in hits] == sorted((h.score for h in hits), reverse=True)


def test_sparse_leg_finds_exact_keyword(store: VectorStore) -> None:
    doc_id = str(uuid.uuid4())
    _index(store, "owner", doc_id, _chunks("alpha beta", "the ZX-81 serial code", "gamma delta"))
    # dense vector for an unrelated query: the keyword must still surface via sparse
    hits = store.search(
        embedder.embed_query("something unrelated"),
        sparse.encode("ZX-81"),
        workspace="owner",
        limit=1,
    )
    assert [h.text for h in hits] == ["the ZX-81 serial code"]


def test_search_filters_by_workspace(store: VectorStore) -> None:
    secret = "The owner's private salary table."
    _index(store, "owner", str(uuid.uuid4()), _chunks(secret))
    _index(store, "demo", str(uuid.uuid4()), _chunks("Public demo sample text."))

    demo_hits = _search(store, secret, workspace="demo")
    assert secret not in demo_hits
    assert demo_hits == ["Public demo sample text."]
    assert _search(store, secret, workspace="owner") == [secret]
    assert _search(store, secret, workspace="nobody") == []


def test_delete_document_removes_chunks(store: VectorStore) -> None:
    keep, drop = str(uuid.uuid4()), str(uuid.uuid4())
    _index(store, "owner", keep, _chunks("keep me"))
    _index(store, "owner", drop, _chunks("drop me", "drop me too"))

    store.delete_document(drop)

    assert store.count(doc_id=drop) == 0
    assert store.count(doc_id=keep) == 1
    assert _search(store, "drop me", workspace="owner") == ["keep me"]
    store.delete_document(drop)  # idempotent


def test_upsert_same_doc_twice_no_duplicates(store: VectorStore) -> None:
    doc_id = str(uuid.uuid4())
    chunks = _chunks("one", "two", "three")
    _index(store, "owner", doc_id, chunks)
    _index(store, "owner", doc_id, chunks)  # duplicate delivery / retry
    assert store.count(doc_id=doc_id) == 3

    # re-index with fewer chunks: stale ords must disappear
    _index(store, "owner", doc_id, _chunks("one v2", "two v2"))
    assert store.count(doc_id=doc_id) == 2
    assert sorted(_search(store, "one v2 two v2 three", workspace="owner")) == [
        "one v2",
        "two v2",
    ]


def test_point_ids_are_deterministic() -> None:
    doc_id = str(uuid.uuid4())
    assert point_id(doc_id, 3) == point_id(doc_id, 3)
    assert point_id(doc_id, 3) != point_id(doc_id, 4)
    uuid.UUID(point_id(doc_id, 0))  # valid uuid string


def test_upsert_rejects_mismatched_lengths(store: VectorStore) -> None:
    chunks = _chunks("a", "b")
    with pytest.raises(ValueError, match="same length"):
        store.upsert("owner", str(uuid.uuid4()), chunks, [[0.1] * DIM], [sparse.encode("a")] * 2)


def test_upsert_rejects_wrong_dense_dimension(store: VectorStore) -> None:
    with pytest.raises(VectorStoreError, match="dimension"):
        store.upsert("owner", str(uuid.uuid4()), _chunks("a"), [[0.1] * 3], [sparse.encode("a")])


def test_ensure_collection_fails_on_dimension_mismatch() -> None:
    client = QdrantClient(":memory:")
    VectorStore(client, collection="c", dim=DIM).ensure_collection()
    VectorStore(client, collection="c", dim=DIM).ensure_collection()  # existing + matching: ok
    with pytest.raises(VectorStoreError, match="dimension"):
        VectorStore(client, collection="c", dim=DIM * 2).ensure_collection()


def test_search_requires_workspace(store: VectorStore) -> None:
    with pytest.raises(ValueError, match="workspace"):
        store.search(embedder.embed_query("x"), sparse.encode("x"), workspace="")


def test_operations_recreate_collection_deleted_mid_run(store: VectorStore) -> None:
    doc_id = str(uuid.uuid4())
    _index(store, "owner", doc_id, _chunks("before"))
    store.client.delete_collection(store.collection)
    assert _search(store, "before", workspace="owner") == []  # recreated, empty

    store.client.delete_collection(store.collection)
    _index(store, "owner", doc_id, _chunks("after"))
    assert _search(store, "after", workspace="owner") == ["after"]

    store.client.delete_collection(store.collection)
    store.delete_document(doc_id)
    assert store.count(doc_id=doc_id) == 0


def test_upsert_without_prune_then_prune(store: VectorStore) -> None:
    doc_id = str(uuid.uuid4())
    _index(store, "owner", doc_id, _chunks("a", "b", "c"))
    chunks = _chunks("a2")
    store.upsert(
        "owner",
        doc_id,
        chunks,
        embedder.embed_documents(["a2"]),
        [sparse.encode("a2")],
        prune=False,
    )
    assert store.count(doc_id=doc_id) == 3
    store.prune_document(doc_id, keep_ords=[0])
    assert store.count(doc_id=doc_id) == 1
