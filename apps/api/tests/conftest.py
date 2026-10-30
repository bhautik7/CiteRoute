import os
from collections.abc import Generator
from pathlib import Path

os.environ["APP_ENV"] = "test"
os.environ["JWT_SECRET"] = "test-secret-test-secret-test-secret"
os.environ["OWNER_PASSWORD"] = "owner-pass"
os.environ["CELERY_ALWAYS_EAGER"] = "true"
os.environ["STORAGE_BACKEND"] = "local"

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app import db, storage
from app.db import Base, get_db
from app.main import app
from app.storage import LocalObjectStore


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
