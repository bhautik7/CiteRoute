"""OpenTelemetry tracing for the API and the Celery worker.

``setup_telemetry(service_name)`` is called once per process (``app.main.create_app`` for
the API, Celery's ``worker_process_init`` for each worker process). It is idempotent and
does nothing at all unless tracing is switched on, so tests and local dev need no
collector:

* on when ``OTEL_EXPORTER_OTLP_ENDPOINT`` (or ``OTEL_EXPORTER_OTLP_TRACES_ENDPOINT``) is
  set, or ``OTEL_ENABLED=true``; ``OTEL_SDK_DISABLED=true`` always wins (off).
* export: OTLP over HTTP/protobuf, configured by the standard ``OTEL_EXPORTER_OTLP_*``
  variables (endpoint, ``OTEL_EXPORTER_OTLP_HEADERS`` for Grafana Cloud's Basic auth,
  timeout). ``OTEL_TRACES_EXPORTER=console`` prints spans instead, ``none`` records
  spans without exporting them (the test suite adds an in-memory exporter). Header
  values are never logged.
* a dead or slow collector cannot stall requests or grow memory: spans go through a
  ``BatchSpanProcessor`` (bounded queue, ``OTEL_BSP_MAX_QUEUE_SIZE``, default 2048; when
  full, new spans are dropped) whose exports run on a background thread with a short
  deadline (``OTEL_BSP_EXPORT_TIMEOUT``, default 10 s; exporter request timeout
  ``OTEL_EXPORTER_OTLP_TIMEOUT``, default 5 s).
* sampling: parent-based, trace-id ratio ``OTEL_TRACES_SAMPLER_ARG`` (default 1.0).
* resource: ``service.name`` (the argument; ``docairag-api`` / ``docairag-worker``) and
  ``deployment.environment`` (``APP_ENV``), plus any ``OTEL_RESOURCE_ATTRIBUTES``.

Auto-instrumentation (official contrib packages): FastAPI (``instrument_app``; health
probes are excluded and per-chunk ASGI send/receive spans are off, so an SSE answer is
one server span), httpx (LLM, embedding and rerank calls), SQLAlchemy, the API's Redis
client (``instrument_redis_client``: only that client, so the worker's Celery broker
polling does not produce a span per ``BRPOP``) and Celery, which injects the W3C
``traceparent`` into task headers on publish and extracts it in the worker so a task
span is a child of the request that enqueued it.

Manual spans for the RAG pipeline are created with ``tracer`` (``rag.retrieve``,
``rag.rewrite``, ``rag.rerank``, ``rag.route``, ``rag.generate``). Their attributes are
counts, sizes, tiers, model names and flags only: never question or document text, and
never keys.
"""

import logging
import os
import threading
import time
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, ConsoleSpanExporter
from opentelemetry.sdk.trace.sampling import ParentBased, Sampler, TraceIdRatioBased
from opentelemetry.trace import Span, Status, StatusCode
from opentelemetry.util.types import AttributeValue

from app import metrics
from app.config import get_settings

log = logging.getLogger(__name__)

# Spans the app creates itself; named after the instrumentation scope.
tracer = trace.get_tracer("docairag")

TRUE_VALUES = {"1", "true", "yes", "on"}
DEFAULT_SAMPLE_RATIO = 1.0
DEFAULT_EXPORTER_TIMEOUT_SECONDS = 5.0
DEFAULT_EXPORT_TIMEOUT_MILLIS = 10_000
# Regexes (searched in the full URL) for requests that are never traced.
EXCLUDED_URLS = r"/healthz(/.*)?$,/metrics$"
RAG_PREFIX = "rag."  # stage spans; their durations also feed app.metrics

_lock = threading.Lock()
_setup_done = False
_provider: TracerProvider | None = None


def mark_error(span: Span, error: BaseException | str) -> None:
    """Error status + ``error.type``; the exception's message is never recorded (it can
    carry URLs, provider text or keys)."""
    kind = error if isinstance(error, str) else type(error).__name__
    span.set_status(Status(StatusCode.ERROR, kind))
    span.set_attribute("error.type", kind)


@contextmanager
def stage_span(name: str, attributes: Mapping[str, AttributeValue] | None = None) -> Iterator[Span]:
    """A current span for one synchronous (no ``yield`` inside) pipeline stage.

    ``rag.<stage>`` spans also observe ``rag_stage_duration_seconds{stage}``, so spans
    and metrics come from one seam.

    Exceptions mark it failed via ``mark_error`` (no message, no stack trace) and
    propagate. Not for use across ``yield`` in a generator: see ``rag.generate`` in
    ``app.routers.chat`` for a span that outlives several frames.
    """
    started = time.perf_counter()
    with tracer.start_as_current_span(
        name, attributes=attributes, record_exception=False, set_status_on_exception=False
    ) as span:
        try:
            yield span
        except BaseException as exc:
            mark_error(span, exc)
            raise
        finally:
            # same seam as the span: rag.<stage> -> rag_stage_duration_seconds{stage}
            if name.startswith(RAG_PREFIX):
                metrics.observe_stage(name.removeprefix(RAG_PREFIX), time.perf_counter() - started)


def _flag(environ: Mapping[str, str], name: str) -> bool:
    return environ.get(name, "").strip().lower() in TRUE_VALUES


def telemetry_enabled(environ: Mapping[str, str] | None = None) -> bool:
    """Whether the environment asks for tracing (see the module docstring)."""
    env = os.environ if environ is None else environ
    if _flag(env, "OTEL_SDK_DISABLED"):
        return False
    if _flag(env, "OTEL_ENABLED"):
        return True
    return any(
        env.get(name, "").strip()
        for name in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
    )


def is_enabled() -> bool:
    """True once ``setup_telemetry`` installed a tracer provider in this process."""
    return _provider is not None


def sample_ratio(environ: Mapping[str, str] | None = None) -> float:
    env = os.environ if environ is None else environ
    raw = env.get("OTEL_TRACES_SAMPLER_ARG", "").strip()
    if not raw:
        return DEFAULT_SAMPLE_RATIO
    try:
        ratio = float(raw)
    except ValueError:
        log.warning("OTEL_TRACES_SAMPLER_ARG is not a number; sampling every trace")
        return DEFAULT_SAMPLE_RATIO
    return min(1.0, max(0.0, ratio))


def build_sampler(environ: Mapping[str, str] | None = None) -> Sampler:
    """Parent-based: follow the caller's decision, else sample by trace-id ratio."""
    return ParentBased(TraceIdRatioBased(sample_ratio(environ)))


def build_resource(service_name: str) -> Resource:
    env = get_settings().app_env
    # Resource.create also merges OTEL_RESOURCE_ATTRIBUTES; explicit attributes win.
    return Resource.create(
        {
            "service.name": service_name,
            "deployment.environment": env,
            "deployment.environment.name": env,
        }
    )


def _env_float(environ: Mapping[str, str], name: str, default: float) -> float:
    try:
        return float(environ[name])
    except (KeyError, ValueError):
        return default


def build_span_processor(environ: Mapping[str, str] | None = None) -> SpanProcessor | None:
    """The exporting processor for ``OTEL_TRACES_EXPORTER`` (``None`` for ``none``)."""
    env = os.environ if environ is None else environ
    kind = env.get("OTEL_TRACES_EXPORTER", "otlp").strip().lower() or "otlp"
    if kind == "none":
        return None
    if kind == "console":
        return BatchSpanProcessor(ConsoleSpanExporter())
    if kind != "otlp":
        log.warning("unsupported OTEL_TRACES_EXPORTER %r; using otlp", kind)
    # Imported lazily: only processes that export pay for the exporter's imports.
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    # Endpoint, headers (e.g. Grafana Cloud's "Authorization=Basic ...") and compression
    # come from the standard OTEL_EXPORTER_OTLP_* variables, read by the exporter itself.
    timeout = _env_float(env, "OTEL_EXPORTER_OTLP_TRACES_TIMEOUT", 0.0) or _env_float(
        env, "OTEL_EXPORTER_OTLP_TIMEOUT", DEFAULT_EXPORTER_TIMEOUT_SECONDS
    )
    exporter = OTLPSpanExporter(timeout=timeout)
    export_timeout = _env_float(env, "OTEL_BSP_EXPORT_TIMEOUT", DEFAULT_EXPORT_TIMEOUT_MILLIS)
    # Queue size, batch size and delay: OTEL_BSP_* or the SDK defaults (queue 2048).
    return BatchSpanProcessor(exporter, export_timeout_millis=export_timeout)


def _instrument_libraries(provider: TracerProvider) -> None:
    """Process-wide auto-instrumentation (FastAPI and Redis are per instance, below)."""
    from opentelemetry.instrumentation.celery import CeleryInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    HTTPXClientInstrumentor().instrument(tracer_provider=provider)
    # The contrib package declares sqlalchemy < 2.1, but its engine-event hooks work on
    # 2.1 (tests/test_telemetry.py checks for database spans); without the skip it logs
    # an error and instruments nothing.
    SQLAlchemyInstrumentor().instrument(tracer_provider=provider, skip_dep_check=True)
    CeleryInstrumentor().instrument(tracer_provider=provider)  # type: ignore[no-untyped-call]


def setup_telemetry(service_name: str) -> None:
    """Install tracing for this process once; a no-op unless tracing is enabled."""
    global _setup_done, _provider
    with _lock:
        if _setup_done:
            return
        _setup_done = True
        if not telemetry_enabled():
            return
        provider = TracerProvider(resource=build_resource(service_name), sampler=build_sampler())
        processor = build_span_processor()
        if processor is not None:
            provider.add_span_processor(processor)
        trace.set_tracer_provider(provider)
        _provider = provider
        _instrument_libraries(provider)
        from app.logging_config import install_trace_context

        install_trace_context()
        log.info(
            "OpenTelemetry tracing enabled (service=%s, sample ratio=%s)",
            service_name,
            sample_ratio(),
        )


def instrument_app(app: Any) -> None:
    """Trace a FastAPI app's requests (skipping health probes); no-op when disabled."""
    if _provider is None:
        return
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=_provider,
        excluded_urls=EXCLUDED_URLS,
        # one span per ASGI message would mean one span per streamed SSE token
        exclude_spans=["receive", "send"],
    )


def instrument_redis_client(client: Any) -> None:
    """Trace one redis-py client's commands; no-op when disabled."""
    if _provider is None:
        return
    from opentelemetry.instrumentation.redis import RedisInstrumentor

    RedisInstrumentor.instrument_client(client, tracer_provider=_provider)
