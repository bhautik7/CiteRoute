"""Ingestion wired to the real index hooks (FakeEmbedder + in-memory Qdrant)."""

import uuid

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

from app import sparse
from app.embeddings import EmbeddingError, EmbeddingUnavailable, FakeEmbedder
from app.ingest.chunker import Chunk
from app.models import Document
from app.vectorstore import VectorStore, VectorStoreError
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


def _chunk_list(n: int, prefix: str = "chunk") -> list[Chunk]:
    return [Chunk(ord=i, text=f"{prefix} number {i}", heading_path=[]) for i in range(n)]


def test_vanished_document_has_orphan_points_removed(
    engine: Engine, vector_store: VectorStore
) -> None:
    doc = Document(id=uuid.uuid4(), workspace="owner", title="t")
    tasks.embed_and_index(doc, _chunk_list(2))  # points left by a run that lost a DELETE race
    assert vector_store.count(doc_id=str(doc.id)) == 2

    tasks.run_ingestion(str(doc.id))  # row no longer exists

    assert vector_store.count(doc_id=str(doc.id)) == 0


def test_failure_on_second_batch_keeps_first_and_retry_is_clean(
    vector_store: VectorStore, fake_embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    doc = Document(id=uuid.uuid4(), workspace="owner", title="t")
    doc_id = str(doc.id)
    monkeypatch.setattr(fake_embedder, "batch_size", 2)
    tasks.embed_and_index(doc, _chunk_list(6, "old"))  # earlier, longer version
    assert vector_store.count(doc_id=doc_id) == 6

    real = fake_embedder.embed_documents
    calls: list[int] = []

    def fail_second(texts: list[str]) -> list[list[float]]:
        calls.append(len(texts))
        if len(calls) == 2:
            raise EmbeddingUnavailable("429")
        return real(texts)

    monkeypatch.setattr(fake_embedder, "embed_documents", fail_second)
    new = _chunk_list(5, "new")
    with pytest.raises(EmbeddingUnavailable):
        tasks.embed_and_index(doc, new)
    assert calls == [2, 2]
    stored = {
        h.text
        for h in vector_store.search(
            fake_embedder.embed_query("x"), sparse.encode("new old number"), workspace="owner"
        )
    }
    assert {"new number 0", "new number 1"} <= stored  # batch 1 already upserted

    tasks.embed_and_index(doc, new)  # Celery retry
    hits = vector_store.search(
        fake_embedder.embed_query("x"), sparse.encode("new old number"), workspace="owner"
    )
    assert sorted(h.text for h in hits) == [c.text for c in new]  # no dupes, no stale
    assert vector_store.count(doc_id=doc_id) == 5


def _doc_row(engine: Engine, doc_id: str) -> Document | None:
    with Session(engine) as s:
        return s.get(Document, uuid.UUID(doc_id))


@pytest.mark.parametrize(
    ("target", "exc", "message"),
    [
        ("embed", EmbeddingError("API key AIza-secret not valid"), tasks.EMBEDDING_REJECTED),
        ("upsert", VectorStoreError("dimension 16 vs 32 at http://qd"), tasks.STORE_MISCONFIGURED),
    ],
)
def test_permanent_errors_fail_immediately_with_sanitised_reason(
    client: TestClient,
    engine: Engine,
    vector_store: VectorStore,
    fake_embedder: FakeEmbedder,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    exc: Exception,
    message: str,
) -> None:
    calls = {"n": 0}

    def boom(*args: object, **kwargs: object) -> None:
        calls["n"] += 1
        raise exc

    if target == "embed":
        monkeypatch.setattr(fake_embedder, "embed_documents", boom)
    else:
        monkeypatch.setattr(vector_store, "upsert", boom)
    doc_id = _upload(client, "leave.md", SAMPLE)

    assert calls["n"] == 1  # no Celery retry
    row = _doc_row(engine, doc_id)
    assert row is not None
    assert row.status == "failed"
    assert row.error == message
    assert "secret" not in message and "http" not in message


def test_embedding_unavailable_is_still_retried(
    client: TestClient, engine: Engine, fake_embedder: FakeEmbedder, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = {"n": 0}

    def down(texts: list[str]) -> list[list[float]]:
        calls["n"] += 1
        raise EmbeddingUnavailable("quota")

    monkeypatch.setattr(fake_embedder, "embed_documents", down)
    doc_id = _upload(client, "leave.md", SAMPLE)
    assert calls["n"] == tasks.MAX_RETRIES + 1
    row = _doc_row(engine, doc_id)
    assert row is not None and row.status == "failed"


def test_delete_during_parse_skips_cleanly(
    client: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.ingest.parsers import parse as real_parse

    indexed: list[str] = []
    parses = {"n": 0}
    monkeypatch.setattr(tasks, "index_chunks", lambda d, c: indexed.append(str(d.id)))

    def parse_then_deleted(data: bytes, name: str, **kwargs: str) -> object:
        parses["n"] += 1
        parsed = real_parse(data, name, **kwargs)
        with Session(engine) as s:
            s.query(Document).delete()
            s.commit()
        return parsed

    monkeypatch.setattr(tasks, "parse", parse_then_deleted)
    retried: list[object] = []
    monkeypatch.setattr(tasks.ingest_document, "retry", lambda **kw: retried.append(kw))
    client.post("/documents", headers=_headers(client), files={"file": ("leave.md", SAMPLE)})

    assert parses["n"] == 1
    assert retried == []
    assert indexed == []
