"""Health endpoints.

* ``GET /healthz`` - liveness: the process answers. Touches no dependency, so it is what
  keep-alive pings and platform probes should call.
* ``GET /healthz/deep`` - readiness detail: Postgres, Qdrant and Redis are checked
  concurrently, each bounded by ``DEEP_HEALTH_TIMEOUT_SECONDS``. Each dependency reports
  ``ok``, ``down``, ``timeout`` or ``disabled`` (not configured); never connection
  strings or exception text. Overall ``down`` (HTTP 503) when Postgres is unreachable
  (nothing works without it), ``degraded`` when Qdrant or Redis is (chat retrieval or
  ingestion / rate limiting and caching are affected), else ``ok``. A report is reused
  for ``DEEP_HEALTH_CACHE_SECONDS`` and only one refresh runs at a time, so polling it
  cannot hammer the free tiers (at most one round of checks per window).
"""

import asyncio
import logging
import time
from collections.abc import Callable, Mapping
from functools import lru_cache
from typing import Annotated, Any

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text

from app import db, redis_client, vectorstore
from app.config import get_settings

log = logging.getLogger(__name__)
router = APIRouter()

Check = Callable[[], None]
CRITICAL = frozenset({"postgres"})


class DependencyDisabled(Exception):
    """Raised by a check whose dependency is not configured."""


def check_postgres() -> None:
    with db.get_engine().connect() as conn:
        conn.execute(text("SELECT 1"))


def check_qdrant() -> None:
    vectorstore.get_vector_store().client.get_collections()


def check_redis() -> None:
    guard = redis_client.get_redis_guard()
    if not guard.enabled:
        raise DependencyDisabled
    guard.ping()


class DeepHealth:
    def __init__(
        self,
        checks: Mapping[str, Check],
        timeout_s: float = 2.0,
        ttl_s: float = 15.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._checks = dict(checks)
        self._timeout_s = timeout_s
        self._ttl_s = ttl_s
        self._clock = clock
        self._report: tuple[float, dict[str, Any]] | None = None
        self._lock = asyncio.Lock()

    async def report(self) -> dict[str, Any]:
        async with self._lock:
            if self._report is not None and self._clock() - self._report[0] < self._ttl_s:
                return self._report[1]
            names = list(self._checks)
            results = await asyncio.gather(*(self._run(n, self._checks[n]) for n in names))
            deps = dict(zip(names, results, strict=True))
            failed = {n for n, r in deps.items() if r in ("down", "timeout")}
            overall = "down" if failed & CRITICAL else "degraded" if failed else "ok"
            report: dict[str, Any] = {"status": overall, "dependencies": deps}
            self._report = (self._clock(), report)
            return report

    async def _run(self, name: str, check: Check) -> str:
        try:
            # the thread may outlive the timeout; the response does not wait for it
            await asyncio.wait_for(asyncio.to_thread(check), self._timeout_s)
        except DependencyDisabled:
            return "disabled"
        except TimeoutError:
            log.warning("health check %s timed out", name)
            return "timeout"
        except Exception as exc:
            log.warning("health check %s failed (%s)", name, type(exc).__name__)
            return "down"
        return "ok"


@lru_cache(maxsize=1)
def get_deep_health() -> DeepHealth:
    s = get_settings()
    return DeepHealth(
        {"postgres": check_postgres, "qdrant": check_qdrant, "redis": check_redis},
        timeout_s=s.deep_health_timeout_seconds,
        ttl_s=s.deep_health_cache_seconds,
    )


@router.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/healthz/deep")
async def healthz_deep(checker: Annotated[DeepHealth, Depends(get_deep_health)]) -> JSONResponse:
    report = await checker.report()
    code = 503 if report["status"] == "down" else 200
    return JSONResponse(report, status_code=code, headers={"Cache-Control": "no-store"})
