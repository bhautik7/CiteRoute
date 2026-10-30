import time

import pytest
from conftest import FakeRedis
from fastapi.testclient import TestClient

from app.main import app
from app.routers import health
from app.routers.health import DeepHealth, DependencyDisabled


@pytest.fixture(autouse=True)
def _fresh_deep_health() -> None:
    health.get_deep_health.cache_clear()  # the default checker caches its last report


def test_healthz_ok(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok"}


def _ok() -> None:
    return None


def _boom() -> None:
    raise ConnectionError("could not connect to postgresql://user:hunter2@db.internal:5432")


def _slow() -> None:
    time.sleep(2)


def _disabled() -> None:
    raise DependencyDisabled


def _use(checker: DeepHealth) -> None:
    app.dependency_overrides[health.get_deep_health] = lambda: checker


def test_deep_health_all_ok_with_real_checks(client: TestClient) -> None:
    # sqlite engine, in-memory Qdrant and the fake Redis from conftest
    r = client.get("/healthz/deep")
    assert r.status_code == 200
    assert r.json() == {
        "status": "ok",
        "dependencies": {"postgres": "ok", "qdrant": "ok", "redis": "ok"},
    }


def test_deep_health_reports_down_dependency(client: TestClient) -> None:
    _use(DeepHealth({"postgres": _ok, "qdrant": _boom, "redis": _ok}, ttl_s=0))
    r = client.get("/healthz/deep")
    assert r.status_code == 200
    assert r.json() == {
        "status": "degraded",
        "dependencies": {"postgres": "ok", "qdrant": "down", "redis": "ok"},
    }
    assert "hunter2" not in r.text and "postgresql" not in r.text


def test_deep_health_postgres_down_is_down_503(client: TestClient) -> None:
    _use(DeepHealth({"postgres": _boom, "qdrant": _ok, "redis": _ok}, ttl_s=0))
    r = client.get("/healthz/deep")
    assert r.status_code == 503
    assert r.json()["status"] == "down"
    assert "hunter2" not in r.text


def test_deep_health_times_out_slow_dependency(client: TestClient) -> None:
    _use(DeepHealth({"postgres": _ok, "qdrant": _ok, "redis": _slow}, timeout_s=0.1, ttl_s=0))
    started = time.monotonic()
    r = client.get("/healthz/deep")
    assert time.monotonic() - started < 1.5
    assert r.json() == {
        "status": "degraded",
        "dependencies": {"postgres": "ok", "qdrant": "ok", "redis": "timeout"},
    }


def test_deep_health_disabled_dependency_is_not_degraded(client: TestClient) -> None:
    _use(DeepHealth({"postgres": _ok, "qdrant": _ok, "redis": _disabled}, ttl_s=0))
    assert client.get("/healthz/deep").json() == {
        "status": "ok",
        "dependencies": {"postgres": "ok", "qdrant": "ok", "redis": "disabled"},
    }


def test_deep_health_caches_result_to_spare_free_tiers(client: TestClient) -> None:
    calls: list[str] = []

    def counted() -> None:
        calls.append("x")

    _use(DeepHealth({"postgres": counted, "qdrant": _ok, "redis": _ok}, ttl_s=60))
    for _ in range(5):
        assert client.get("/healthz/deep").status_code == 200
    assert calls == ["x"]


def test_deep_health_redis_down_real_check(client: TestClient, fake_redis: FakeRedis) -> None:
    fake_redis.down = True
    r = client.get("/healthz/deep")
    assert r.json()["dependencies"]["redis"] == "down"
    assert r.json()["status"] == "degraded"
