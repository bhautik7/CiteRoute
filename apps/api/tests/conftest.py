import os
from collections.abc import Generator
from pathlib import Path

os.environ["APP_ENV"] = "test"
os.environ["JWT_SECRET"] = "test-secret-test-secret-test-secret"
os.environ["OWNER_PASSWORD"] = "owner-pass"
os.environ["CELERY_ALWAYS_EAGER"] = "true"
os.environ["STORAGE_BACKEND"] = "local"
# Tracing on without exporting anything (never to a collector, whatever the shell has
# set): spans are recorded into SPAN_EXPORTER, in memory, below.
os.environ["OTEL_ENABLED"] = "true"
os.environ["OTEL_TRACES_EXPORTER"] = "none"

import socket
from typing import Any

import pytest
from fastapi.testclient import TestClient
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from qdrant_client import QdrantClient
from redis import exceptions as redis_exceptions
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import db, embeddings, metrics, redis_client, storage, vectorstore
from app.db import Base, get_db
from app.embeddings import FakeEmbedder
from app.main import app
from app.redis_client import RedisGuard
from app.storage import LocalObjectStore
from app.vectorstore import VectorStore

# app.main ran setup_telemetry (OTEL_ENABLED above); collect every span in memory.
SPAN_EXPORTER = InMemorySpanExporter()
_provider = trace.get_tracer_provider()
assert isinstance(_provider, TracerProvider), "setup_telemetry did not install the SDK"
_provider.add_span_processor(SimpleSpanProcessor(SPAN_EXPORTER))


@pytest.fixture(autouse=True)
def span_exporter() -> Generator[InMemorySpanExporter]:
    """Finished spans of the current test (cleared before and after each test)."""
    SPAN_EXPORTER.clear()
    yield SPAN_EXPORTER
    SPAN_EXPORTER.clear()


@pytest.fixture(autouse=True)
def fresh_metrics() -> metrics.Metrics:
    """Every test records into an empty Prometheus registry (absolute, order-free values)."""
    return metrics.reset()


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


class FakePipeline:
    def __init__(self, redis: "FakeRedis") -> None:
        self._redis = redis
        self._ops: list[tuple[str, tuple[Any, ...]]] = []

    def incr(self, name: str) -> "FakePipeline":
        self._ops.append(("incr", (name,)))
        return self

    def expire(self, name: str, time: int) -> "FakePipeline":
        self._ops.append(("expire", (name, time)))
        return self

    def execute(self) -> list[Any]:
        self._redis.round_trip()  # one network round trip for the whole pipeline
        return [getattr(self._redis, f"_{op}")(*args) for op, args in self._ops]


class FakeRedis:
    """In-memory stand-in for the redis-py client (the subset the app uses).

    ``now`` is a settable clock for TTLs; ``down = True`` makes every call raise like an
    unreachable server; ``round_trips`` counts network round trips (a pipeline is one).
    """

    def __init__(self) -> None:
        self.now = 1_000_000.0
        self.down = False
        self.round_trips = 0
        self._data: dict[str, tuple[bytes, float | None]] = {}
        self.lists: dict[str, list[bytes]] = {}

    def round_trip(self) -> None:
        self.round_trips += 1
        if self.down:
            raise redis_exceptions.ConnectionError("connection refused")

    def _live(self, name: str) -> bytes | None:
        item = self._data.get(name)
        if item is None:
            return None
        value, expires = item
        if expires is not None and expires <= self.now:
            del self._data[name]
            return None
        return value

    def _incr(self, name: str) -> int:
        current = self._live(name)
        value = int(current or b"0") + 1
        expires = self._data[name][1] if current is not None else None
        self._data[name] = (str(value).encode(), expires)
        return value

    def _expire(self, name: str, time: int) -> bool:
        value = self._live(name)
        if value is None:
            return False
        self._data[name] = (value, self.now + time)
        return True

    def ttl(self, name: str) -> float | None:
        if self._live(name) is None:
            return None
        return self._data[name][1]

    def pipeline(self, transaction: bool = True) -> FakePipeline:
        return FakePipeline(self)

    def get(self, name: str) -> bytes | None:
        self.round_trip()
        return self._live(name)

    def set(self, name: str, value: bytes, ex: int | None = None) -> bool:
        self.round_trip()
        self._data[name] = (value, None if ex is None else self.now + ex)
        return True

    def ping(self) -> bool:
        self.round_trip()
        return True

    def llen(self, name: str) -> int:
        self.round_trip()
        return len(self.lists.get(name, []))


@pytest.fixture(autouse=True)
def fake_redis(monkeypatch: pytest.MonkeyPatch) -> FakeRedis:
    """Every test gets a fresh in-memory Redis behind the rate limiter and cache."""
    fake = FakeRedis()
    guard = RedisGuard(fake, cooldown_s=30.0)
    monkeypatch.setattr(redis_client, "get_redis_guard", lambda: guard)
    return fake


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
