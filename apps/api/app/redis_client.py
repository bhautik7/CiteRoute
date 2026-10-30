"""Shared API-side Redis access for the rate limiter and the query-embedding cache.

Redis is an optimisation here, never a dependency of a request: ``RedisGuard.run`` turns
any Redis failure into the caller's default (fail open / cache miss), logs one warning
(exception type only: messages can carry host names) and opens a circuit breaker for
``cooldown_s`` seconds during which Redis is not contacted at all. An outage therefore
costs at most one short socket timeout per cool-down, not one per request.

The client uses short socket/connect timeouts and a single immediate retry, so a pooled
connection the server closed while idle (Upstash does this) is replaced transparently.
``rediss://`` URLs (TLS, as Upstash requires) work through ``redis.Redis.from_url``.
"""

import logging
import threading
import time
from collections.abc import Callable
from functools import lru_cache
from typing import Any, Protocol, TypeVar, cast

import redis
from redis.backoff import NoBackoff
from redis.retry import Retry

from app import telemetry
from app.config import Settings, get_settings

log = logging.getLogger(__name__)
T = TypeVar("T")


class RedisLike(Protocol):
    """The subset of the redis-py client used by the API."""

    def pipeline(self, transaction: bool = True) -> Any: ...

    def get(self, name: str) -> Any: ...

    def set(self, name: str, value: bytes, ex: int | None = None) -> Any: ...

    def ping(self) -> Any: ...

    def llen(self, name: str) -> Any: ...


def build_client(settings: Settings) -> RedisLike | None:
    """A lazily-connecting client for ``REDIS_URL``; ``None`` when it is unset."""
    if not settings.redis_url.strip():
        return None
    client = redis.Redis.from_url(
        settings.redis_url,
        socket_timeout=settings.redis_socket_timeout_seconds,
        socket_connect_timeout=settings.redis_connect_timeout_seconds,
        retry=Retry(NoBackoff(), 1),
    )
    telemetry.instrument_redis_client(client)  # this client only (not Celery's broker)
    return cast(RedisLike, client)


class RedisGuard:
    """A Redis client (or ``None``: disabled) behind a fail-soft circuit breaker."""

    def __init__(
        self,
        client: RedisLike | None,
        cooldown_s: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self._cooldown_s = cooldown_s
        self._clock = clock
        self._open_until = 0.0
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self.client is not None

    @property
    def available(self) -> bool:
        return self.client is not None and self._clock() >= self._open_until

    def run(self, op: Callable[[RedisLike], T], default: T) -> T:
        """``op(client)``, or ``default`` when disabled, the breaker is open or it fails."""
        client = self.client
        if client is None or not self.available:
            return default
        try:
            return op(client)
        except Exception as exc:  # any failure: Redis must never break a request
            self._trip(exc)
            return default

    def ping(self) -> None:
        """Raise unless Redis answers (health checks; bypasses the breaker, resets it)."""
        if self.client is None:
            raise RuntimeError("Redis is not configured")
        self.client.ping()
        with self._lock:
            self._open_until = 0.0

    def _trip(self, exc: Exception) -> None:
        with self._lock:
            already_open = self._clock() < self._open_until
            self._open_until = self._clock() + self._cooldown_s
        if not already_open:
            log.warning(
                "redis unavailable (%s); failing open for %.0fs",
                type(exc).__name__,
                self._cooldown_s,
            )


@lru_cache(maxsize=1)
def get_redis_guard() -> RedisGuard:
    settings = get_settings()
    return RedisGuard(build_client(settings), cooldown_s=settings.redis_breaker_cooldown_seconds)
