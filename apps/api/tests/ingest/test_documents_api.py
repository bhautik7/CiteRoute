import asyncio
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.orm import Session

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
    assert doc["error"] == f"Ingestion failed after {tasks.MAX_RETRIES + 1} attempts"
    assert "vector store unavailable" not in doc["error"]  # detail is logged, not stored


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


_BOUNDARY = "testboundary7f3a"


def _multipart(name: str, payload: bytes) -> bytes:
    return (
        (
            f"--{_BOUNDARY}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{name}"\r\n'
            "Content-Type: application/octet-stream\r\n\r\n"
        ).encode()
        + payload
        + f"\r\n--{_BOUNDARY}--\r\n".encode()
    )


def _no_spooling(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail if Starlette's form parser would spool the upload to a temp file."""
    import starlette.formparsers

    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("upload was spooled to disk")

    monkeypatch.setattr(starlette.formparsers, "SpooledTemporaryFile", refuse)


def _stream(data: bytes, piece: int = 4) -> Iterator[bytes]:
    for i in range(0, len(data), piece):
        yield data[i : i + piece]


def test_upload_declared_too_large_returns_413_before_reading(
    client: TestClient, owner: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(documents, "max_upload_bytes", lambda: 100)
    pulled: list[int] = []

    def body() -> Iterator[bytes]:
        for part in _stream(_multipart("a.txt", b"x" * 50), 16):
            pulled.append(len(part))
            yield part

    resp = client.post(
        "/documents",
        headers={
            **owner,
            "content-type": f"multipart/form-data; boundary={_BOUNDARY}",
            "content-length": str(10_000_000),
        },
        content=body(),
    )
    assert resp.status_code == 413
    assert sum(pulled) <= 16  # rejected on the header, the body was not consumed
    assert client.get("/documents", headers=owner).json() == []


async def _asgi_post(headers: dict[str, str], parts: list[bytes], pulled: list[int]) -> int:
    """Drive the ASGI app directly so we can see how much of the body it consumed
    (TestClient drains request bodies before calling the app)."""
    from app.main import app

    queue = list(parts)
    statuses: list[int] = []

    async def receive() -> dict[str, object]:
        if not queue:
            return {"type": "http.disconnect"}
        part = queue.pop(0)
        pulled.append(len(part))
        return {"type": "http.request", "body": part, "more_body": bool(queue)}

    async def send(message: dict[str, object]) -> None:
        if message["type"] == "http.response.start":
            statuses.append(int(str(message["status"])))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/documents",
        "raw_path": b"/documents",
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("testclient", 1234),
        "server": ("testserver", 80),
    }
    await app(scope, receive, send)  # type: ignore[arg-type]
    return statuses[0]


@pytest.mark.parametrize("declared", [None, "50"])
def test_upload_undeclared_or_lying_body_over_cap_returns_413(
    client: TestClient,
    owner: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    object_store: LocalObjectStore,
    declared: str | None,
) -> None:
    _no_spooling(monkeypatch)
    monkeypatch.setattr(documents, "max_upload_bytes", lambda: 100)
    payload = _multipart("big.txt", b"y" * 5000)
    headers = {**owner, "content-type": f"multipart/form-data; boundary={_BOUNDARY}"}
    if declared is not None:
        headers["content-length"] = declared  # lies: claims to be under the cap

    # through TestClient (no Content-Length -> chunked, or the lying header)
    resp = client.post("/documents", headers=headers, content=_stream(payload, 64))
    assert resp.status_code == 413

    # at the ASGI level: the app stops pulling the body soon after the cap
    pulled: list[int] = []
    code = asyncio.run(_asgi_post(headers, list(_stream(payload, 64)), pulled))
    assert code == 413
    assert sum(pulled) < 100 + 64 * 3  # cap + headers + one in-flight piece, not 5 KB

    assert client.get("/documents", headers=owner).json() == []
    assert [p for p in object_store.root.rglob("*") if p.is_file()] == []


def test_upload_exactly_at_cap_succeeds(
    client: TestClient, owner: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    _no_spooling(monkeypatch)
    monkeypatch.setattr(documents, "max_upload_bytes", lambda: 100)
    at_cap = b"z" * 100
    code, body = _upload(client, owner, "fits.txt", at_cap)
    assert code == 202
    assert client.get(f"/documents/{body['id']}", headers=owner).json()["status"] == "ready"

    # chunked (no Content-Length) at exactly the cap also succeeds
    resp = client.post(
        "/documents",
        headers={**owner, "content-type": f"multipart/form-data; boundary={_BOUNDARY}"},
        content=_stream(_multipart("fits2.txt", b"q" * 100), 7),
    )
    assert resp.status_code == 202

    code, _ = _upload(client, owner, "over.txt", b"z" * 101)
    assert code == 413


def test_upload_requires_a_file_field(client: TestClient, owner: dict[str, str]) -> None:
    resp = client.post("/documents", headers=owner, data={"other": "value"})
    assert resp.status_code == 422
    resp = client.post(
        "/documents", headers={**owner, "content-type": "application/json"}, content=b"{}"
    )
    assert resp.status_code in (415, 422)


def test_ingested_txt_keeps_filename_stem_as_title(
    client: TestClient, owner: dict[str, str]
) -> None:
    _, body = _upload(client, owner, "meeting-notes.txt", b"discussed the roadmap")
    doc = client.get(f"/documents/{body['id']}", headers=owner).json()
    assert doc["status"] == "ready"
    assert doc["title"] == "meeting-notes"


def test_reupload_of_failed_document_requeues_it(
    client: TestClient, owner: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def down(document: Document, chunks: list[Chunk]) -> None:
        raise ConnectionError("vector store down")

    monkeypatch.setattr(tasks, "index_chunks", down)
    code, first = _upload(client, owner, "r.txt", b"retry me later")
    assert code == 202
    assert client.get(f"/documents/{first['id']}", headers=owner).json()["status"] == "failed"

    indexed: list[str] = []
    monkeypatch.setattr(tasks, "index_chunks", lambda d, c: indexed.append(str(d.id)))
    code, second = _upload(client, owner, "r.txt", b"retry me later")
    assert code == 202
    assert second["id"] == first["id"]
    assert indexed == [first["id"]]
    doc = client.get(f"/documents/{first['id']}", headers=owner).json()
    assert doc["status"] == "ready"
    assert doc["error"] is None


def test_enqueue_failure_stores_generic_error(
    client: TestClient, owner: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def broker_down(document_id: str) -> None:
        raise ConnectionError("redis://secret-host:6379 refused")

    monkeypatch.setattr(tasks.ingest_document, "delay", broker_down)
    code, body = _upload(client, owner, "q.txt", b"queue me")
    assert code == 202
    assert body["status"] == "failed"
    assert body["error"] == "Could not queue ingestion"


def test_parser_crash_marks_failed_without_retries(
    client: TestClient, owner: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.ingest import parsers

    calls: list[int] = []

    def explode(data: bytes, filename: str) -> parsers.ParsedDoc:
        calls.append(1)
        raise IndexError("library bug")

    monkeypatch.setitem(parsers._PARSERS, ".txt", explode)
    _, body = _upload(client, owner, "crash.txt", b"anything")
    doc = client.get(f"/documents/{body['id']}", headers=owner).json()
    assert calls == [1]
    assert doc["status"] == "failed"
    assert doc["error"].startswith("Could not parse document")


def _delete_row(document_id: str) -> None:
    from sqlalchemy import delete

    from app import db

    with db.new_session() as s:
        s.execute(delete(Document).where(Document.id == uuid.UUID(document_id)))
        s.commit()


def test_document_deleted_during_indexing_has_its_chunks_removed(
    client: TestClient, owner: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    removed: list[str] = []
    monkeypatch.setattr(tasks, "delete_chunks", lambda d: removed.append(str(d.id)))

    def index_then_deleted(document: Document, chunks: list[Chunk]) -> None:
        _delete_row(str(document.id))  # concurrent DELETE lands mid-indexing

    monkeypatch.setattr(tasks, "index_chunks", index_then_deleted)
    _, body = _upload(client, owner, "gone.txt", b"short lived")
    assert removed == [body["id"]]
    assert client.get(f"/documents/{body['id']}", headers=owner).status_code == 404


def test_document_deleted_before_indexing_is_not_indexed(
    client: TestClient, owner: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    indexed: list[str] = []
    monkeypatch.setattr(tasks, "index_chunks", lambda d, c: indexed.append(str(d.id)))
    from app.ingest.chunker import chunk as real_chunk

    def chunk_then_deleted(doc: object, *args: object, **kwargs: object) -> list[Chunk]:
        result = real_chunk(doc)  # type: ignore[arg-type]
        _delete_row(current[0])
        return result

    current: list[str] = []
    real_delay = tasks.ingest_document.delay

    def remember(document_id: str) -> object:
        current.append(document_id)
        return real_delay(document_id)

    monkeypatch.setattr(tasks.ingest_document, "delay", remember)
    monkeypatch.setattr("app.worker.tasks.chunk", chunk_then_deleted)
    _upload(client, owner, "early.txt", b"deleted before indexing")
    assert indexed == []


def test_delete_keeps_object_shared_with_another_document(
    client: TestClient,
    owner: dict[str, str],
    engine: Engine,
    object_store: LocalObjectStore,
) -> None:
    _, body = _upload(client, owner, "shared.txt", b"shared bytes")
    with Session(engine) as s:
        original = s.get(Document, uuid.UUID(str(body["id"])))
        assert original is not None
        twin = Document(
            workspace="owner",
            title="twin",
            source_type="upload",
            source_uri="twin.txt",
            content_hash="f" * 64,
            storage_key=original.storage_key,
            status="ready",
        )
        s.add(twin)
        s.commit()
        twin_id = str(twin.id)

    def stored() -> list[Path]:
        return [p for p in object_store.root.rglob("*") if p.is_file()]

    assert client.delete(f"/documents/{body['id']}", headers=owner).status_code == 204
    assert len(stored()) == 1  # still referenced by the twin
    assert client.delete(f"/documents/{twin_id}", headers=owner).status_code == 204
    assert stored() == []


def test_url_reingest_with_changed_content_replaces_document(
    client: TestClient,
    owner: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    object_store: LocalObjectStore,
) -> None:
    from app.main import app

    versions = [b"<html><body><p>Version one of the page body text.</p></body></html>"]
    app.dependency_overrides[documents.get_fetcher] = lambda: (
        lambda url, n: (
            versions[-1],
            "text/html",
        )
    )
    removed: list[str] = []
    monkeypatch.setattr(tasks, "delete_chunks", lambda d: removed.append(str(d.id)))
    url = "https://blog.example/post"

    first = client.post("/documents/url", headers=owner, json={"url": url})
    assert first.status_code == 202
    same = client.post("/documents/url", headers=owner, json={"url": url})
    assert same.status_code == 200
    assert same.json()["id"] == first.json()["id"]

    versions.append(b"<html><body><p>Version two, the page was edited.</p></body></html>")
    second = client.post("/documents/url", headers=owner, json={"url": url})
    assert second.status_code == 202
    assert second.json()["id"] != first.json()["id"]
    assert removed == [first.json()["id"]]
    assert client.get(f"/documents/{first.json()['id']}", headers=owner).status_code == 404
    listing = client.get("/documents", headers=owner).json()
    assert [d["id"] for d in listing] == [second.json()["id"]]
    assert len([p for p in object_store.root.rglob("*") if p.is_file()]) == 1
