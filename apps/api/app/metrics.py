"""Prometheus metrics for the API and the Celery worker, exposed at ``GET /metrics``.

Label design (Grafana dashboards, SLOs and alerts are built on these, so cardinality is
bounded by construction): labels only ever hold route *templates*, HTTP methods from a
fixed set, status codes, RAG stage names, tiers, configured provider/model names and
fixed reason/kind enums. Never question or document text, document/workspace/session
ids, subjects, client addresses or exception messages. Requests that match no route
(404s, scanners) share the single label ``route="unmatched"``.

Metrics (README "Metrics" has the full reference table):

* RED: ``http_requests_total{method,route,status}``,
  ``http_request_duration_seconds{method,route}`` (whole response, so a chat SSE stream is
  timed to its last byte; ``chat_ttft_seconds`` is the latency SLI). ``/metrics`` and the
  ``/healthz*`` probes are not counted.
* RAG: ``rag_stage_duration_seconds{stage}`` (rewrite, retrieve, rerank, route, generate;
  observed by the same ``app.telemetry`` stage seams that create the ``rag.*`` spans, so
  spans and metrics never drift; ``retrieve`` contains ``rewrite`` and ``rerank``),
  ``route_decisions_total{tier}``, ``chat_ttft_seconds{tier}`` (request start to first
  model token), ``rag_degraded_total{reason}`` (sources-only answers, sparse-only search,
  failed retrieval).
* LLM: ``llm_tokens_total{model,direction}`` and ``llm_cost_usd_total{model}`` (the same
  estimates as ``RouteLog``; chat answers only, not query rewrites),
  ``llm_errors_total{provider,kind}``, ``llm_fallbacks_total{tier}`` (moved past a failed
  or circuit-open target to the next one) and ``llm_circuit_open{provider}`` (read from
  the breakers at scrape time).
* Ingestion (worker): ``ingest_duration_seconds{outcome}`` per task run (retries are runs
  with ``outcome="retry"``), ``ingest_failures_total{reason}`` (documents marked failed),
  ``queue_depth{queue}`` (``LLEN`` of the Celery queue at scrape time, cached for
  ``METRICS_QUEUE_DEPTH_CACHE_SECONDS`` because Upstash bills per command; on a Redis
  error the last known value is kept, and the series is absent until one is known).
* ``cache_hits_total{cache}`` / ``cache_misses_total{cache}``,
  ``rate_limited_total{route}`` (429s from ``app.ratelimit``), and the API process's
  ``process_*`` metrics (memory, CPU, open fds).

API and worker are separate processes. In the single-container deployment (supervisord
runs uvicorn and the Celery worker) both set ``PROMETHEUS_MULTIPROC_DIR`` to the same
empty directory: every process writes its values to memory-mapped files there and the
API's ``/metrics`` merges them, so one scrape target covers both (prometheus_client's
multiprocess mode; the directory must be wiped before the processes start). Without the
variable (local dev) each process keeps its own values and the worker's are not visible.

Access (the Space is public): ``METRICS_ENABLED=false`` turns the endpoint off (404).
With ``METRICS_TOKEN`` set, ``Authorization: Bearer <token>`` is required (401
otherwise). Without a token it answers loopback clients only, and only when ``APP_ENV``
is a development/test environment; anywhere else it is a 404. ``X-Forwarded-For`` is
never consulted.
"""

import functools
import hmac
import ipaddress
import logging
import os
import threading
import time
from collections.abc import Callable, Iterable, Sequence

from fastapi import APIRouter, HTTPException, Request, Response, status
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    ProcessCollector,
    generate_latest,
    multiprocess,
)
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.registry import Collector
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.config import Settings, get_settings

log = logging.getLogger(__name__)

MULTIPROC_ENV = "PROMETHEUS_MULTIPROC_DIR"
UNMATCHED_ROUTE = "unmatched"
EXCLUDED_ROUTES = frozenset({"/metrics", "/healthz", "/healthz/deep"})
HTTP_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"})
STAGES = frozenset({"rewrite", "retrieve", "rerank", "route", "generate"})
TIERS = frozenset({"strong", "weak", "none"})
CELERY_QUEUES = ("celery",)  # Celery's default queue: a Redis list of that name
DEV_ENVS = frozenset({"dev", "development", "local", "test"})
MAX_LABEL_CHARS = 64

HTTP_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0)
STAGE_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 4.0, 8.0, 15.0, 30.0)
TTFT_BUCKETS = (0.25, 0.5, 1.0, 1.5, 2.0, 3.0, 5.0, 8.0, 12.0, 20.0, 30.0, 45.0)
INGEST_BUCKETS = (0.5, 1.0, 2.5, 5.0, 10.0, 30.0, 60.0, 120.0, 300.0, 600.0, 1200.0, 3600.0)


def _bounded(value: str) -> str:
    """Config-derived label values (models, providers) capped in length as a safety net."""
    return value[:MAX_LABEL_CHARS] or "unknown"


# -- scrape-time collectors -----------------------------------------------------------


class QueueDepthCollector(Collector):
    """``queue_depth{queue}``: ``LLEN`` of the Celery queues, at most once per ``ttl_s``.

    Uses the API's fail-soft Redis guard (short timeouts, circuit breaker), so a scrape
    never fails or hangs on Redis; failures are cached too, so a scraper cannot turn a
    Redis outage into a command per scrape.
    """

    def __init__(
        self,
        ttl_s: Callable[[], float],
        queues: Sequence[str] = CELERY_QUEUES,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ttl_s = ttl_s
        self._queues = tuple(queues)
        self._clock = clock
        self._lock = threading.Lock()
        self._depths: dict[str, int] = {}
        self._fetched_at: float | None = None

    def expire(self) -> None:
        with self._lock:
            self._fetched_at = None

    def _family(self) -> GaugeMetricFamily:
        return GaugeMetricFamily(
            "queue_depth", "Tasks waiting in the Celery broker queue.", labels=["queue"]
        )

    def describe(self) -> Iterable[Metric]:
        return [self._family()]

    def collect(self) -> Iterable[Metric]:
        family = self._family()
        for queue, depth in sorted(self._current().items()):
            family.add_metric([queue], float(depth))
        yield family

    def _current(self) -> dict[str, int]:
        from app import redis_client  # lazy: keeps app.metrics import-light for the worker

        with self._lock:
            now = self._clock()
            if self._fetched_at is not None and now - self._fetched_at < self._ttl_s():
                return dict(self._depths)
            self._fetched_at = now
            queues = self._queues

            def llen(client: redis_client.RedisLike) -> dict[str, int]:
                return {q: int(client.llen(q)) for q in queues}

            fresh = redis_client.get_redis_guard().run(llen, default=None)
            if fresh is not None:
                self._depths = fresh
            return dict(self._depths)


class CircuitCollector(Collector):
    """``llm_circuit_open{provider}``: 1 while a provider's circuit breaker is open.

    Read from the API process's LLM client at scrape time (a breaker re-closes by the
    clock, so a gauge set on transitions would go stale). Empty until that client exists.
    """

    def _family(self) -> GaugeMetricFamily:
        return GaugeMetricFamily(
            "llm_circuit_open",
            "1 while the LLM provider's circuit breaker is open (calls skip it).",
            labels=["provider"],
        )

    def describe(self) -> Iterable[Metric]:
        return [self._family()]

    def collect(self) -> Iterable[Metric]:
        from app import llm  # lazy: app.llm imports this module

        family = self._family()
        getter = llm.get_llm_client
        info = getattr(getter, "cache_info", None)
        if info is None or info().currsize > 0:  # never build the client just to scrape
            try:
                states = getter().circuit_states()
            except Exception as exc:  # a scrape must never fail
                log.warning("reading LLM circuit states failed (%s)", type(exc).__name__)
                states = {}
            for provider, is_open in sorted(states.items()):
                family.add_metric([_bounded(provider)], 1.0 if is_open else 0.0)
        yield family


# -- metric set -----------------------------------------------------------------------


class Metrics:
    """Every metric, registered in ``registry`` (a fresh one per test via ``reset``)."""

    def __init__(self, registry: CollectorRegistry) -> None:
        self.registry = registry
        r = registry
        self.http_requests = Counter(
            "http_requests_total",
            "HTTP requests by method, route template and status code.",
            ["method", "route", "status"],
            registry=r,
        )
        self.http_duration = Histogram(
            "http_request_duration_seconds",
            "HTTP request duration until the last response byte (SSE: whole stream).",
            ["method", "route"],
            buckets=HTTP_BUCKETS,
            registry=r,
        )
        self.stage_duration = Histogram(
            "rag_stage_duration_seconds",
            "Duration of a RAG pipeline stage (retrieve includes rewrite and rerank).",
            ["stage"],
            buckets=STAGE_BUCKETS,
            registry=r,
        )
        self.route_decisions = Counter(
            "route_decisions_total", "Router decisions by LLM tier.", ["tier"], registry=r
        )
        self.ttft = Histogram(
            "chat_ttft_seconds",
            "Chat request start to the first model token (includes retrieval and routing).",
            ["tier"],
            buckets=TTFT_BUCKETS,
            registry=r,
        )
        self.degraded = Counter(
            "rag_degraded_total",
            "Degraded answers: sources-only (all LLMs down) or sparse-only retrieval.",
            ["reason"],
            registry=r,
        )
        self.llm_tokens = Counter(
            "llm_tokens_total",
            "Estimated LLM tokens of chat answers by model and direction (in/out).",
            ["model", "direction"],
            registry=r,
        )
        self.llm_cost = Counter(
            "llm_cost_usd_total",
            "Estimated LLM cost of chat answers in USD at list prices (app.cost).",
            ["model"],
            registry=r,
        )
        self.llm_errors = Counter(
            "llm_errors_total",
            "Failed LLM provider attempts by provider and error kind.",
            ["provider", "kind"],
            registry=r,
        )
        self.llm_fallbacks = Counter(
            "llm_fallbacks_total",
            "Times a call moved past a failed or circuit-open target to the next one.",
            ["tier"],
            registry=r,
        )
        self.ingest_duration = Histogram(
            "ingest_duration_seconds",
            "Ingestion task run duration by outcome (ready, failed, retry, skipped).",
            ["outcome"],
            buckets=INGEST_BUCKETS,
            registry=r,
        )
        self.ingest_failures = Counter(
            "ingest_failures_total",
            "Documents marked failed by ingestion, by reason.",
            ["reason"],
            registry=r,
        )
        self.cache_hits = Counter("cache_hits_total", "Cache hits by cache.", ["cache"], registry=r)
        self.cache_misses = Counter(
            "cache_misses_total", "Cache misses by cache.", ["cache"], registry=r
        )
        self.rate_limited = Counter(
            "rate_limited_total",
            "Requests rejected with 429 by the rate limiter, by limit.",
            ["route"],
            registry=r,
        )
        self.queue_depth = QueueDepthCollector(
            lambda: get_settings().metrics_queue_depth_cache_seconds
        )
        self.circuits = CircuitCollector()
        self.scrape_collectors: tuple[Collector, ...] = (self.queue_depth, self.circuits)
        for collector in self.scrape_collectors:
            r.register(collector)
        if not os.environ.get(MULTIPROC_ENV):
            ProcessCollector(registry=r)


_metrics = Metrics(CollectorRegistry())


def get_metrics() -> Metrics:
    return _metrics


def reset() -> Metrics:
    """Start over with an empty registry (tests: values become absolute)."""
    global _metrics
    _metrics = Metrics(CollectorRegistry())
    return _metrics


# -- recording helpers (labels are normalised here) -----------------------------------


def _fail_soft[**P](fn: Callable[P, None]) -> Callable[P, None]:
    """Metrics are best effort: a failing metric (unwritable multiprocess dir, ...) is
    logged and dropped, never raised into the request or Celery task being measured."""

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            fn(*args, **kwargs)
        except Exception as exc:
            log.warning("metric %s dropped (%s)", fn.__name__, type(exc).__name__)

    return wrapper


@_fail_soft
def observe_http(method: str, route: str, status_code: int, seconds: float) -> None:
    m = get_metrics()
    verb = method.upper() if method.upper() in HTTP_METHODS else "OTHER"
    m.http_requests.labels(verb, route, str(status_code)).inc()
    m.http_duration.labels(verb, route).observe(seconds)


@_fail_soft
def observe_stage(stage: str, seconds: float) -> None:
    if stage in STAGES:
        get_metrics().stage_duration.labels(stage).observe(seconds)


def _tier(tier: str) -> str:
    return tier if tier in TIERS else "other"


@_fail_soft
def record_route_decision(tier: str) -> None:
    get_metrics().route_decisions.labels(_tier(tier)).inc()


@_fail_soft
def observe_ttft(tier: str, seconds: float) -> None:
    get_metrics().ttft.labels(_tier(tier)).observe(seconds)


@_fail_soft
def record_degraded(reason: str) -> None:
    get_metrics().degraded.labels(reason).inc()


@_fail_soft
def record_llm_usage(model: str, tokens_in: int, tokens_out: int, cost_usd: float) -> None:
    m, name = get_metrics(), _bounded(model)
    m.llm_tokens.labels(name, "in").inc(max(0, tokens_in))
    m.llm_tokens.labels(name, "out").inc(max(0, tokens_out))
    m.llm_cost.labels(name).inc(max(0.0, cost_usd))


@_fail_soft
def record_llm_error(provider: str, kind: str) -> None:
    get_metrics().llm_errors.labels(_bounded(provider), kind).inc()


@_fail_soft
def record_llm_fallback(tier: str) -> None:
    get_metrics().llm_fallbacks.labels(_tier(tier)).inc()


@_fail_soft
def observe_ingest(outcome: str, seconds: float) -> None:
    get_metrics().ingest_duration.labels(outcome).observe(seconds)


@_fail_soft
def record_ingest_failure(reason: str) -> None:
    get_metrics().ingest_failures.labels(reason).inc()


@_fail_soft
def record_cache(cache: str, hit: bool) -> None:
    m = get_metrics()
    (m.cache_hits if hit else m.cache_misses).labels(cache).inc()


@_fail_soft
def record_rate_limited(route: str) -> None:
    get_metrics().rate_limited.labels(route).inc()


# -- HTTP middleware ------------------------------------------------------------------


def route_template(scope: Scope) -> str:
    """The matched route's path template (``/documents/{document_id}``), never the raw
    path; ``unmatched`` when no route matched (404s, scanners)."""
    route = scope.get("route")
    path = getattr(route, "path_format", None) or getattr(route, "path", None)
    return path if isinstance(path, str) and path else UNMATCHED_ROUTE


class MetricsMiddleware:
    """Pure ASGI (no response buffering, so SSE streams and disconnects are untouched)."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = time.perf_counter()
        status_code = 500  # an exception before the response started becomes a 500

        async def send_with_status(message: Message) -> None:
            nonlocal status_code
            if message["type"] == "http.response.start":
                status_code = int(message["status"])
            await send(message)

        try:
            await self.app(scope, receive, send_with_status)
        finally:
            # the router stored the matched route on this same scope dict
            route = route_template(scope)
            if route not in EXCLUDED_ROUTES:
                observe_http(scope["method"], route, status_code, time.perf_counter() - started)


# -- exposition -----------------------------------------------------------------------


def multiprocess_registry(path: str, extra: Iterable[Collector] = ()) -> CollectorRegistry:
    """A scrape registry merging every process's values from ``path`` (+ ``extra``)."""
    registry = CollectorRegistry()
    multiprocess.MultiProcessCollector(registry, path=path)  # type: ignore[no-untyped-call]
    for collector in extra:
        registry.register(collector)
    return registry


def render() -> bytes:
    m = get_metrics()
    path = os.environ.get(MULTIPROC_ENV)
    if not path:
        return generate_latest(m.registry)
    registry = multiprocess_registry(path, m.scrape_collectors)
    ProcessCollector(registry=registry)  # this (API) process
    return generate_latest(registry)


def _is_loopback(host: str | None) -> bool:
    try:
        return host is not None and ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def authorize(request: Request, settings: Settings) -> None:
    """Raise unless this request may read metrics (see the module docstring)."""
    not_found = HTTPException(status.HTTP_404_NOT_FOUND, "Not Found")
    if not settings.metrics_enabled:
        raise not_found
    token = settings.metrics_token.strip()
    if token:
        scheme, _, given = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not hmac.compare_digest(
            given.strip().encode(), token.encode()
        ):
            raise HTTPException(
                status.HTTP_401_UNAUTHORIZED,
                "Metrics token required",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return
    peer = request.client.host if request.client else None
    if settings.app_env not in DEV_ENVS or not _is_loopback(peer):
        raise not_found


router = APIRouter()


@router.get("/metrics", include_in_schema=False)
def metrics_endpoint(request: Request) -> Response:
    # sync: runs in the threadpool, so a slow Redis LLEN never blocks the event loop
    authorize(request, get_settings())
    return Response(render(), media_type=CONTENT_TYPE_LATEST)
