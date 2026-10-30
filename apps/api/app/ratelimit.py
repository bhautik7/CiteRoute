"""Fixed-window rate limiting on Redis, failing open.

``RateLimiter.check(key, limit, window_s)`` counts a request in the current window
(``floor(now / window_s)``) with one pipelined ``INCR`` + ``EXPIRE`` round trip, which
matters on Upstash's per-command free tier. A fixed window can admit up to ``2 * limit``
requests around a window boundary; that is acceptable for abuse protection here and
costs a single counter per key and window (a sliding log would cost a sorted set and
more commands per check). ``Retry-After`` is computed locally from the window end, so it
needs no ``TTL`` call.

Identifiers (client IPs, subjects) are hashed into the Redis key, so no raw IP is stored.
When Redis is unset, down or its breaker is open the request is allowed (see
``app.redis_client``): an outage must not lock users out.

FastAPI dependencies: ``limit_login`` and ``limit_demo`` (per client IP) and
``limit_chat`` (per principal), raising 429 with ``Retry-After``. Being dependencies, they
run before the endpoint body, so chat is rejected before any streaming starts.
"""

import hashlib
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status

from app import metrics, redis_client
from app.config import get_settings
from app.deps import Principal, get_principal
from app.redis_client import RedisGuard, RedisLike

KEY_PREFIX = "rl:v1"


@dataclass(frozen=True)
class Decision:
    allowed: bool
    retry_after: int  # seconds until the current window ends (>= 1)


class RateLimiter:
    def __init__(self, guard: RedisGuard, clock: Callable[[], float] = time.time) -> None:
        self._guard = guard
        self._clock = clock

    def check(self, key: str, limit: int, window_s: int) -> bool:
        """Count one request against ``key``; False once ``limit`` is exceeded."""
        return self.acquire(key, limit, window_s).allowed

    def acquire(self, key: str, limit: int, window_s: int) -> Decision:
        if window_s < 1:
            raise ValueError("window_s must be >= 1")
        now = self._clock()
        bucket = int(now // window_s)
        retry_after = max(1, math.ceil((bucket + 1) * window_s - now))
        if limit <= 0:  # disabled
            return Decision(True, retry_after)
        digest = hashlib.sha256(key.encode()).hexdigest()[:32]
        rkey = f"{KEY_PREFIX}:{digest}:{window_s}:{bucket}"

        def incr(client: RedisLike) -> int:
            pipe = client.pipeline(transaction=False)
            pipe.incr(rkey)
            pipe.expire(rkey, window_s + 1)  # the bucket key dies with its window
            return int(pipe.execute()[0])

        count = self._guard.run(incr, default=0)  # 0: fail open
        return Decision(count <= limit, retry_after)


def get_rate_limiter() -> RateLimiter:
    return RateLimiter(redis_client.get_redis_guard())


def client_ip(peer: str | None, forwarded_for: str | None, hops: int) -> str:
    """The client address, trusting ``hops`` reverse proxies' X-Forwarded-For entries.

    Each proxy appends the address it received the request from, so with ``hops`` trusted
    proxies the client is the ``hops``-th entry from the right; anything further left is
    client-controlled. With ``hops == 0`` (default) the header is ignored entirely.
    """
    if hops > 0 and forwarded_for:
        entries = [e.strip() for e in forwarded_for.split(",") if e.strip()]
        if len(entries) >= hops:
            return entries[-hops]
    return peer or "unknown"


def enforce(key: str, limit: int, window_s: int, *, name: str) -> None:
    """429 once ``key`` is over ``limit``; ``name`` (login/demo/chat) labels the metric."""
    decision = get_rate_limiter().acquire(key, limit, window_s)
    if not decision.allowed:
        metrics.record_rate_limited(name)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "Too many requests",
            headers={"Retry-After": str(decision.retry_after)},
        )


def _request_ip(request: Request) -> str:
    peer = request.client.host if request.client else None
    hops = get_settings().trusted_proxy_hops
    return client_ip(peer, request.headers.get("x-forwarded-for"), hops)


def limit_login(request: Request) -> None:
    s = get_settings()
    enforce(
        f"login:{_request_ip(request)}",
        s.rate_limit_login_requests,
        s.rate_limit_login_window_seconds,
        name="login",
    )


def limit_demo(request: Request) -> None:
    s = get_settings()
    enforce(
        f"demo:{_request_ip(request)}",
        s.rate_limit_demo_requests,
        s.rate_limit_demo_window_seconds,
        name="demo",
    )


def limit_chat(principal: Annotated[Principal, Depends(get_principal)]) -> None:
    s = get_settings()
    key = f"chat:{principal.workspace}:{principal.subject}"
    enforce(key, s.rate_limit_chat_requests, s.rate_limit_chat_window_seconds, name="chat")
