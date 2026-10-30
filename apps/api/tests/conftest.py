import os
from collections.abc import Generator
from pathlib import Path

os.environ["APP_ENV"] = "test"
os.environ["JWT_SECRET"] = "test-secret-test-secret-test-secret"
os.environ["OWNER_PASSWORD"] = "owner-pass"
os.environ["CELERY_ALWAYS_EAGER"] = "true"
os.environ["STORAGE_BACKEND"] = "local"

import socket
from typing import Any

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import db, embeddings, storage, vectorstore
from app.db import Base, get_db
from app.embeddings import FakeEmbedder
from app.main import app
from app.storage import LocalObjectStore
from app.vectorstore import VectorStore


# Hermetic tests: any attempt to open a network connection (e.g. a tokenizer vocab
# download, a real DNS lookup or HTTP request) fails loudly. Unix sockets stay allowed.
class NetworkAccessError(RuntimeError):
    pass


_real_connect = socket.socket.connect


def _guarded_connect(self: socket.socket, address: Any) -> None:
    if self.family == socket.AF_UNIX:
        _real_connect(self, address)
        return
    raise NetworkAccessError(f"network access attempted in tests: {address!r}")


def _guarded_getaddrinfo(*args: Any, **kwargs: Any) -> Any:
    raise NetworkAccessError(f"DNS lookup attempted in tests: {args[:2]!r}")


socket.socket.connect = _guarded_connect  # type: ignore[method-assign, assignment]
socket.getaddrinfo = _guarded_getaddrinfo


@pytest.fixture
def engine(monkeypatch: pytest.MonkeyPatch) -> Generator[Engine]:
    eng = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(eng)
    # The Celery task (eager in tests) opens its own sessions via db.get_engine().
    monkeypatch.setattr(db, "get_engine", lambda: eng)
    yield eng
    eng.dispose()


@pytest.fixture
def object_store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> LocalObjectStore:
    store = LocalObjectStore(tmp_path / "objects")
    monkeypatch.setattr(storage, "get_object_store", lambda: store)
    return store


TEST_EMBEDDING_DIM = 32


@pytest.fixture(autouse=True)
def fake_embedder(monkeypatch: pytest.MonkeyPatch) -> FakeEmbedder:
    fake = FakeEmbedder(dim=TEST_EMBEDDING_DIM)
    monkeypatch.setattr(embeddings, "get_embedder", lambda: fake)
    return fake


@pytest.fixture(autouse=True)
def vector_store(monkeypatch: pytest.MonkeyPatch) -> VectorStore:
    """Every test gets a fresh in-memory Qdrant behind the real index hooks."""
    store = VectorStore(QdrantClient(":memory:"), collection="chunks", dim=TEST_EMBEDDING_DIM)
    monkeypatch.setattr(vectorstore, "get_vector_store", lambda: store)
    return store


@pytest.fixture
def client(engine: Engine, object_store: LocalObjectStore) -> Generator[TestClient]:
    factory = sessionmaker(bind=engine, expire_on_commit=False)

    def override_db() -> Generator[Session]:
        with factory() as session:
            yield session

    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()
