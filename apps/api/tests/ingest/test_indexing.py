"""Ingestion wired to the real index hooks (FakeEmbedder + in-memory Qdrant)."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import sparse
from app.embeddings import EmbeddingUnavailable, FakeEmbedder
from app.ingest.chunker import Chunk
from app.models import Document
from app.vectorstore import VectorStore
from app.worker import tasks


def _headers(client: TestClient) -> dict[str, str]:
    token = client.post("/auth/login", json={"password": "owner-pass"}).json()["token"]
    return {"Authorization": f"Bearer {token}"}


def _upload(client: TestClient, name: str, data: bytes) -> str:
    resp = client.post("/documents", headers=_headers(client), files={"file": (name, data)})
    assert resp.status_code == 202, resp.text
    return str(resp.json()["id"])


SAMPLE = (
    b"# Leave Policy\n\nEmployees get twenty days of annual leave.\n\n"
    b"## Carry over\n\nUp to five days."
)


def test_hooks_default_to_real_index_functions() -> None:
    assert tasks.index_chunks is tasks.embed_and_index
    assert tasks.delete_chunks is tasks.delete_document_chunks


def test_ingest_task_marks_ready(
    client: TestClient, vector_store: VectorStore, fake_embedder: FakeEmbedder
) -> None:
    doc_id = _upload(client, "leave.md", SAMPLE)

    doc = client.get(f"/documents/{doc_id}", headers=_headers(client)).json()
    assert doc["status"] == "ready", doc
    assert vector_store.count(doc_id=doc_id) >= 1
    hits = vector_store.search(
        fake_embedder.embed_query("annual leave"),
        sparse.encode("annual leave"),
        workspace="owner",
    )
    assert any("annual leave" in h.text for h in hits)
    assert all(h.doc_id == doc_id for h in hits)
    assert hits[0].title == doc["title"] == "Leave Policy"
    assert any(h.heading_path == ["Leave Policy", "Carry over"] for h in hits)
    assert (
        vector_store.search(
            fake_embedder.embed_query("annual leave"),
            sparse.encode("annual leave"),
            workspace="demo",
        )
        == []
    )


def test_duplicate_delivery_does_not_duplicate_points(
    client: TestClient, engine: Engine, vector_store: VectorStore
) -> None:
    doc_id = _upload(client, "leave.md", SAMPLE)
    count = vector_store.count(doc_id=doc_id)
    assert count >= 1

    # simulate a redelivery after a crash that happened before status was committed
    with Session(engine) as s:
        doc = s.get(Document, uuid.UUID(doc_id))
        assert doc is not None
        doc.status = "processing"
        s.commit()
    tasks.run_ingestion(doc_id)
    tasks.ingest_document.delay(doc_id)  # and a plain duplicate delivery

    assert vector_store.count(doc_id=doc_id) == count


def test_retry_after_transient_embedding_error_indexes_once(
    client: TestClient,
    vector_store: VectorStore,
    fake_embedder: FakeEmbedder,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = fake_embedder.embed_documents
    calls = {"n": 0}

    def flaky(texts: list[str]) -> list[list[float]]:
        calls["n"] += 1
        if calls["n"] == 1:
            raise EmbeddingUnavailable("Gemini returned 429 after retries")
        return real(texts)

    monkeypatch.setattr(fake_embedder, "embed_documents", flaky)
    doc_id = _upload(client, "leave.md", SAMPLE)

    assert calls["n"] == 2  # Celery retried the task
    doc = client.get(f"/documents/{doc_id}", headers=_headers(client)).json()
    assert doc["status"] == "ready"
    hits = vector_store.search(
        fake_embedder.embed_query("x"), sparse.encode("annual leave"), workspace="owner"
    )
    assert len({h.chunk_id for h in hits}) == len(hits) == vector_store.count(doc_id=doc_id)


def test_zero_chunks_does_not_call_embedder(
    vector_store: VectorStore, fake_embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(texts: list[str]) -> list[list[float]]:
        raise AssertionError("embedder must not be called for zero chunks")

    doc = Document(id=uuid.uuid4(), workspace="owner", title="t")
    tasks.embed_and_index(doc, [Chunk(ord=0, text="stale chunk", heading_path=[])])
    assert vector_store.count(doc_id=str(doc.id)) == 1

    monkeypatch.setattr(fake_embedder, "embed_documents", boom)
    tasks.embed_and_index(doc, [])
    assert vector_store.count(doc_id=str(doc.id)) == 0  # stale points cleared


def test_delete_endpoint_removes_points(client: TestClient, vector_store: VectorStore) -> None:
    doc_id = _upload(client, "leave.md", SAMPLE)
    assert vector_store.count(doc_id=doc_id) >= 1
    assert client.delete(f"/documents/{doc_id}", headers=_headers(client)).status_code == 204
    assert vector_store.count(doc_id=doc_id) == 0
