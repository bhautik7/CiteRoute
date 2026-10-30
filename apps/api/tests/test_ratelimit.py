import logging

import pytest
from conftest import FakeRedis
from fastapi.testclient import TestClient

from app.auth import create_token
from app.config import Settings, get_settings
from app.main import app
from app.ratelimit import RateLimiter, client_ip
from app.redis_client import RedisGuard, build_client
from app.routers import chat


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _limiter(fake: FakeRedis, clock: Clock, cooldown_s: float = 30.0) -> RateLimiter:
    return RateLimiter(RedisGuard(fake, cooldown_s=cooldown_s, clock=clock), clock=clock)


# -- RateLimiter ----------------------------------------------------------------------


def test_ratelimit_blocks_after_limit(fake_redis: FakeRedis) -> None:
    clock = Clock()
    limiter = _limiter(fake_redis, clock)
    assert [limiter.check("login:1.2.3.4", 3, 60) for _ in range(4)] == [True, True, True, False]
    # other keys are independent
    assert limiter.check("login:5.6.7.8", 3, 60)
    # one round trip (INCR + EXPIRE pipeline) per check
    assert fake_redis.round_trips == 5


def test_ratelimit_resets_after_window_and_reports_retry_after(fake_redis: FakeRedis) -> None:
    clock = Clock(60 * 16_667 + 20.0)  # 20 s into a 60 s window
    limiter = _limiter(fake_redis, clock)
    assert limiter.acquire("k", 1, 60).allowed
    blocked = limiter.acquire("k", 1, 60)
    assert not blocked.allowed
    assert blocked.retry_after == 40
    clock.now += 40
    fake_redis.now = clock.now
    assert limiter.check("k", 1, 60)


def test_ratelimit_keys_expire_in_redis(fake_redis: FakeRedis) -> None:
    clock = Clock(60 * 16_667.0)
    fake_redis.now = clock.now
    _limiter(fake_redis, clock).check("k", 5, 60)
    [key] = list(fake_redis._data)
    ttl = fake_redis.ttl(key)
    assert ttl is not None and 0 < ttl - fake_redis.now <= 61


def test_ratelimit_does_not_store_raw_identifiers(fake_redis: FakeRedis) -> None:
    _limiter(fake_redis, Clock()).check("login:203.0.113.9", 5, 60)
    assert all("203.0.113.9" not in k for k in fake_redis._data)


def test_ratelimit_zero_limit_disables(fake_redis: FakeRedis) -> None:
    limiter = _limiter(fake_redis, Clock())
    assert all(limiter.check("k", 0, 60) for _ in range(5))
    assert fake_redis.round_trips == 0


def test_ratelimit_fails_open_when_redis_down(
    fake_redis: FakeRedis, caplog: pytest.LogCaptureFixture
) -> None:
    clock = Clock()
    limiter = _limiter(fake_redis, clock, cooldown_s=30.0)
    fake_redis.down = True
    with caplog.at_level(logging.WARNING):
        assert all(limiter.check("k", 1, 60) for _ in range(5))
    assert "redis unavailable" in caplog.text.lower()
    assert "connection refused" not in caplog.text  # type name only, never the message
    # circuit breaker: only the first call paid for the failed round trip
    assert fake_redis.round_trips == 1
    # after the cool-down Redis is tried again and limiting resumes
    fake_redis.down = False
    clock.now += 31
    assert limiter.check("k", 1, 60)
    assert not limiter.check("k", 1, 60)


def test_ratelimit_fails_open_when_redis_unset() -> None:
    limiter = RateLimiter(RedisGuard(None))
    assert all(limiter.check("k", 1, 60) for _ in range(3))


def test_build_client_supports_tls_and_short_timeouts() -> None:
    settings = Settings(
        redis_url="rediss://default:pw@example.upstash.io:6379",
        redis_socket_timeout_seconds=0.7,
        redis_connect_timeout_seconds=1.5,
    )
    client = build_client(settings)
    assert client is not None
    kwargs = client.connection_pool.connection_kwargs  # type: ignore[attr-defined]
    assert client.connection_pool.connection_class.__name__ == "SSLConnection"  # type: ignore[attr-defined]
    assert kwargs["socket_timeout"] == 0.7
    assert kwargs["socket_connect_timeout"] == 1.5
    assert build_client(Settings(redis_url="")) is None


# -- client IP ------------------------------------------------------------------------


def test_x_forwarded_for_ignored_by_default(client: TestClient) -> None:
    settings = get_settings()
    assert settings.trusted_proxy_hops == 0
    headers = {"X-Forwarded-For": "198.51.100.1"}
    assert client_ip("10.0.0.1", headers["X-Forwarded-For"], hops=0) == "10.0.0.1"
    _set_limit("rate_limit_login_requests", 2)
    for i in range(2):
        spoofed = {"X-Forwarded-For": f"198.51.100.{i}"}
        assert (
            client.post("/auth/login", json={"password": "x"}, headers=spoofed).status_code == 401
        )
    r = client.post("/auth/login", json={"password": "x"}, headers={"X-Forwarded-For": "1.1.1.1"})
    assert r.status_code == 429


def test_x_forwarded_for_used_with_trusted_proxy_hops() -> None:
    # client -> P1 -> P2 -> app: P2 appended P1's address; hops counts trusted proxies
    assert client_ip("10.0.0.2", "203.0.113.5, 10.0.0.1", hops=2) == "203.0.113.5"
    assert client_ip("10.0.0.2", "203.0.113.5, 10.0.0.1", hops=1) == "10.0.0.1"
    # a spoofed left-most entry is never chosen
    assert client_ip("10.0.0.2", "6.6.6.6, 203.0.113.5", hops=1) == "203.0.113.5"
    # fewer entries than trusted hops, or no header: fall back to the peer
    assert client_ip("10.0.0.2", "203.0.113.5", hops=2) == "10.0.0.2"
    assert client_ip("10.0.0.2", None, hops=1) == "10.0.0.2"
    assert client_ip(None, None, hops=0) == "unknown"


# -- endpoints ------------------------------------------------------------------------


def _set_limit(name: str, value: int) -> None:
    setattr(get_settings(), name, value)


@pytest.fixture(autouse=True)
def _restore_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    s = get_settings()
    for name in (
        "rate_limit_login_requests",
        "rate_limit_demo_requests",
        "rate_limit_chat_requests",
        "trusted_proxy_hops",
    ):
        monkeypatch.setattr(s, name, getattr(s, name))


def test_login_returns_429_with_retry_after(client: TestClient) -> None:
    _set_limit("rate_limit_login_requests", 3)
    codes = [client.post("/auth/login", json={"password": "x"}).status_code for _ in range(3)]
    assert codes == [401, 401, 401]
    r = client.post("/auth/login", json={"password": "owner-pass"})
    assert r.status_code == 429
    assert int(r.headers["Retry-After"]) >= 1
    assert r.json() == {"detail": "Too many requests"}


def test_demo_token_issuing_rate_limited(client: TestClient) -> None:
    _set_limit("rate_limit_demo_requests", 2)
    assert [client.post("/auth/demo").status_code for _ in range(3)] == [200, 200, 429]


def test_trusted_proxy_hops_limits_per_forwarded_client(client: TestClient) -> None:
    _set_limit("rate_limit_demo_requests", 1)
    _set_limit("trusted_proxy_hops", 1)
    a, b = {"X-Forwarded-For": "203.0.113.1"}, {"X-Forwarded-For": "203.0.113.2"}
    assert client.post("/auth/demo", headers=a).status_code == 200
    assert client.post("/auth/demo", headers=b).status_code == 200
    assert client.post("/auth/demo", headers=a).status_code == 429


class _NeverRetriever:
    def retrieve(self, *args: object) -> list[object]:
        raise AssertionError("rate-limited chat must not reach retrieval")


def test_chat_returns_429_before_streaming(client: TestClient) -> None:
    _set_limit("rate_limit_chat_requests", 1)
    token = create_token("demo")
    headers = {"Authorization": f"Bearer {token}"}
    calls: list[str] = []

    class Spy:
        def retrieve(self, query: str, history: object, workspace: str) -> list[object]:
            calls.append(query)
            return []

    app.dependency_overrides[chat.get_retriever] = lambda: Spy()
    first = client.post("/chat/stream", json={"message": "hi"}, headers=headers)
    assert first.status_code == 200
    app.dependency_overrides[chat.get_retriever] = lambda: _NeverRetriever()
    r = client.post("/chat/stream", json={"message": "again"}, headers=headers)
    assert r.status_code == 429
    assert r.headers["content-type"].startswith("application/json")
    assert int(r.headers["Retry-After"]) >= 1
    # another visitor (subject) has their own budget
    other = {"Authorization": f"Bearer {create_token('demo')}"}
    app.dependency_overrides[chat.get_retriever] = lambda: Spy()
    assert client.post("/chat/stream", json={"message": "hi"}, headers=other).status_code == 200
    assert calls == ["hi", "hi"]


def test_endpoints_fail_open_when_redis_down(client: TestClient, fake_redis: FakeRedis) -> None:
    _set_limit("rate_limit_demo_requests", 1)
    fake_redis.down = True
    assert [client.post("/auth/demo").status_code for _ in range(3)] == [200, 200, 200]
