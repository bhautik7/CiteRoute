from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.ingest.chunker import Chunk
from app.ingest.fetch import UnsafeURL
from app.models import Document
from app.routers import documents
from app.storage import LocalObjectStore
from app.worker import tasks

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"


def _token(client: TestClient, role: str) -> dict[str, str]:
    if role == "owner":
        resp = client.post("/auth/login", json={"password": "owner-pass"})
    else:
        resp = client.post("/auth/demo")
    return {"Authorization": f"Bearer {resp.json()['token']}"}


@pytest.fixture
def owner(client: TestClient) -> dict[str, str]:
    return _token(client, "owner")


@pytest.fixture
def demo(client: TestClient) -> dict[str, str]:
    return _token(client, "demo")


@pytest.fixture
def indexed(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, list[Chunk]]]:
    calls: list[tuple[str, list[Chunk]]] = []

    def record(document: Document, chunks: list[Chunk]) -> None:
        calls.append((str(document.id), chunks))

    monkeypatch.setattr(tasks, "index_chunks", record)
    return calls


def _upload(
    client: TestClient, headers: dict[str, str], name: str, data: bytes
) -> tuple[int, dict[str, object]]:
    resp = client.post("/documents", headers=headers, files={"file": (name, data)})
    return resp.status_code, resp.json()


def test_upload_same_bytes_twice_returns_same_document_id(
    client: TestClient, owner: dict[str, str], indexed: list[tuple[str, list[Chunk]]]
) -> None:
    data = (FIXTURES / "sample.md").read_bytes()
    code1, first = _upload(client, owner, "guide.md", data)
    code2, second = _upload(client, owner, "renamed-copy.md", data)

    assert code1 == 202
    assert code2 == 200
    assert first["id"] == second["id"]
    listing = client.get("/documents", headers=owner).json()
    assert [d["id"] for d in listing] == [first["id"]]
    # exactly one ingestion ran -> no duplicate chunks
    assert len(indexed) == 1
    assert indexed[0][0] == first["id"]
    assert client.get(f"/documents/{first['id']}", headers=owner).json()["status"] == "ready"


def test_empty_upload_marks_failed_with_reason(client: TestClient, owner: dict[str, str]) -> None:
    code, body = _upload(client, owner, "empty.txt", b"   \n\t  \n")
    assert code == 202
    doc = client.get(f"/documents/{body['id']}", headers=owner).json()
    assert doc["status"] == "failed"
    assert "no extractable text" in doc["error"]


def test_demo_cannot_upload_403(client: TestClient, demo: dict[str, str]) -> None:
    code, _ = _upload(client, demo, "a.txt", b"hello")
    assert code == 403
    assert (
        client.post("/documents/url", headers=demo, json={"url": "http://x.example"}).status_code
        == 403
    )
    assert client.delete(f"/documents/{'0' * 32}", headers=demo).status_code == 403
    assert client.post("/documents", files={"file": ("a.txt", b"x")}).status_code == 401


def test_successful_ingest_indexes_chunks_with_heading_path(
    client: TestClient,
    owner: dict[str, str],
    indexed: list[tuple[str, list[Chunk]]],
    object_store: LocalObjectStore,
) -> None:
    code, body = _upload(client, owner, "handbook.docx", (FIXTURES / "sample.docx").read_bytes())
    assert code == 202
    doc = client.get(f"/documents/{body['id']}", headers=owner).json()
    assert doc["status"] == "ready"
    assert doc["error"] is None
    assert doc["title"] == "Employee Handbook"
    chunks = indexed[0][1]
    assert any(c.heading_path == ["Benefits", "Health Insurance"] for c in chunks)
    assert [c.ord for c in chunks] == list(range(len(chunks)))


def test_upload_sanitises_filename_and_storage_key(
    client: TestClient, owner: dict[str, str], object_store: LocalObjectStore
) -> None:
    code, body = _upload(client, owner, "../../etc/pa*sswd .md", b"# Hi\n\nbody text")
    assert code == 202
    assert body["source_uri"] == "pa_sswd_.md"
    stored = [p for p in object_store.root.rglob("*") if p.is_file()]
    assert len(stored) == 1
    assert stored[0].resolve().is_relative_to(object_store.root.resolve())
    assert "passwd" not in stored[0].name


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("..\\..\\Windows\\evil.PDF", "evil.pdf"),
        ("/etc/pa\x00ss\nwd.txt", "pa_ss_wd.txt"),
        ("...hidden.md", "hidden.md"),
        ("", "upload"),
        (None, "upload"),
        ("rapport d\u2019\u00e9t\u00e9.docx", "rapport_d_t_.docx"),
        ("a" * 500 + ".txt", "a" * 200 + ".txt"),
    ],
)
def test_sanitize_filename(raw: str | None, expected: str) -> None:
    assert documents.sanitize_filename(raw) == expected


def test_upload_rejects_oversize_and_unsupported(
    client: TestClient, owner: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    code, _ = _upload(client, owner, "malware.exe", b"MZ")
    assert code == 415
    monkeypatch.setattr(documents, "max_upload_bytes", lambda: 10)
    code, _ = _upload(client, owner, "big.txt", b"x" * 11)
    assert code == 413
    assert client.get("/documents", headers=owner).json() == []


def test_demo_never_sees_owner_documents(
    client: TestClient, owner: dict[str, str], demo: dict[str, str]
) -> None:
    _, body = _upload(client, owner, "secret.txt", b"owner only secret")
    assert client.get("/documents", headers=demo).json() == []
    assert client.get(f"/documents/{body['id']}", headers=demo).status_code == 404
    assert client.get(f"/documents/{body['id']}", headers=owner).status_code == 200


def test_delete_document_removes_row_and_object(
    client: TestClient,
    owner: dict[str, str],
    object_store: LocalObjectStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    deleted: list[str] = []
    monkeypatch.setattr(tasks, "delete_chunks", lambda d: deleted.append(str(d.id)))
    _, body = _upload(client, owner, "notes.txt", b"some notes")
    assert client.delete(f"/documents/{body['id']}", headers=owner).status_code == 204
    assert client.get(f"/documents/{body['id']}", headers=owner).status_code == 404
    assert deleted == [body["id"]]
    assert [p for p in object_store.root.rglob("*") if p.is_file()] == []
    assert client.delete(f"/documents/{body['id']}", headers=owner).status_code == 404


def test_url_ingest_uses_safe_fetcher(
    client: TestClient, owner: dict[str, str], indexed: list[tuple[str, list[Chunk]]]
) -> None:
    html = (FIXTURES / "sample.html").read_bytes()
    seen: list[str] = []

    def fake_fetch(url: str, max_bytes: int) -> tuple[bytes, str]:
        seen.append(url)
        if "internal" in url:
            raise UnsafeURL("blocked private address")
        return html, "text/html"

    from app.main import app

    app.dependency_overrides[documents.get_fetcher] = lambda: fake_fetch
    resp = client.post("/documents/url", headers=owner, json={"url": "https://blog.example/post"})
    assert resp.status_code == 202
    body = resp.json()
    assert body["source_type"] == "url"
    assert body["source_uri"] == "https://blog.example/post"
    doc = client.get(f"/documents/{body['id']}", headers=owner).json()
    assert doc["status"] == "ready"
    assert doc["title"] == "Caching Strategies"

    again = client.post("/documents/url", headers=owner, json={"url": "https://mirror.example/p"})
    assert again.status_code == 200
    assert again.json()["id"] == body["id"]

    bad = client.post("/documents/url", headers=owner, json={"url": "http://internal.example/"})
    assert bad.status_code == 400
    assert "blocked" in bad.json()["detail"]
    assert len(indexed) == 1


def test_transient_error_retries_then_marks_failed(
    client: TestClient, owner: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[int] = []

    def flaky(document: Document, chunks: list[Chunk]) -> None:
        attempts.append(1)
        raise ConnectionError("vector store unavailable")

    monkeypatch.setattr(tasks, "index_chunks", flaky)
    _, body = _upload(client, owner, "x.txt", b"hello world")
    doc = client.get(f"/documents/{body['id']}", headers=owner).json()
    assert len(attempts) == tasks.MAX_RETRIES + 1
    assert doc["status"] == "failed"
    assert "vector store unavailable" in doc["error"]


def test_transient_error_then_success_marks_ready(
    client: TestClient, owner: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    attempts: list[int] = []

    def flaky_once(document: Document, chunks: list[Chunk]) -> None:
        attempts.append(1)
        if len(attempts) == 1:
            raise ConnectionError("blip")

    monkeypatch.setattr(tasks, "index_chunks", flaky_once)
    _, body = _upload(client, owner, "y.txt", b"hello again")
    doc = client.get(f"/documents/{body['id']}", headers=owner).json()
    assert len(attempts) == 2
    assert doc["status"] == "ready"
    assert doc["error"] is None


def test_retry_backoff_is_exponential_and_capped() -> None:
    assert [tasks.backoff_seconds(n) for n in range(4)] == [5, 10, 20, 40]
    assert tasks.backoff_seconds(20) == 300
