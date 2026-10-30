"""Tracing and structured logs (app.telemetry, app.logging_config).

Spans are collected by the in-memory exporter installed in conftest (``span_exporter``).
"""

import asyncio
import contextvars
import io
import json
import logging
from collections.abc import Generator, Sequence
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from kombu import Connection
from opentelemetry import trace
from opentelemetry.sdk.trace import ReadableSpan, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode
from sqlalchemy import Engine
from test_chat import (
    Chat,
    FakeProvider,
    FakeRetriever,
    PassthroughReranker,
    Script,
    SpyRouter,
    _asgi_disconnect_after_tokens,
    _hit,
    _index,
    _make_llm,
    parse_sse,
)

from app import logging_config, telemetry
from app.llm import ProviderError
from app.logging_config import JsonFormatter, configure_logging, redact
from app.main import app
from app.retrieval import Retriever
from app.routers import chat
from app.worker.celery_app import celery_app
from app.worker.tasks import ingest_document

RAG_STAGES = {"rag.rewrite", "rag.retrieve", "rag.rerank", "rag.route", "rag.generate"}
QUESTION = "What does the zebra-quartz retention policy say about Paris?"
FOLLOW_UP = "And how long is the zebra-quartz window kept?"


@pytest.fixture
def traced_chat(client: TestClient, engine: Engine) -> Generator[Chat]:
    """The chat endpoint with the real Retriever (LLM rewriter + passthrough reranker)."""
    provider = FakeProvider()
    env = Chat(client, engine, provider, FakeRetriever(), SpyRouter())
    llm_client = _make_llm(provider)
    real = Retriever(rewriter=chat.LLMQueryRewriter(llm_client), reranker=PassthroughReranker())
    app.dependency_overrides[chat.get_chat_llm] = lambda: llm_client
    app.dependency_overrides[chat.get_retriever] = lambda: real
    app.dependency_overrides[chat.get_chat_router] = lambda: env.router
    yield env


def _one(spans: Sequence[ReadableSpan], name: str) -> ReadableSpan:
    found = [s for s in spans if s.name == name]
    assert len(found) == 1, f"expected one {name} span, got {[s.name for s in spans]}"
    return found[0]


def _parent_id(span: ReadableSpan) -> int | None:
    return span.parent.span_id if span.parent is not None else None


def _span_id(span: ReadableSpan) -> int:
    assert span.context is not None
    return int(span.context.span_id)


def _trace_id(span: ReadableSpan) -> int:
    assert span.context is not None
    return int(span.context.trace_id)


def _attribute_text(spans: Sequence[ReadableSpan]) -> str:
    values: list[str] = []
    for s in spans:
        values += [str(v) for v in (s.attributes or {}).values()]
        for event in s.events:
            values += [str(v) for v in (event.attributes or {}).values()]
    return "\n".join(values)


# -- RAG stage spans ------------------------------------------------------------------


def test_chat_request_emits_all_rag_stage_spans(
    traced_chat: Chat, span_exporter: InMemorySpanExporter
) -> None:
    _index("owner", "Retention", ["Paris logs are kept for 30 days", "The window is 30 days"])
    first = parse_sse(traced_chat.post(QUESTION).text)
    sid = first[-1][1]["session_id"]
    span_exporter.clear()

    # a follow-up (history present) so the rewrite step really calls the LLM
    traced_chat.provider.scripts = [Script(tokens=["zebra window retention\n"]), Script()]
    events = parse_sse(traced_chat.post(FOLLOW_UP, session_id=sid).text)
    assert events[-1][0] == "done"

    spans = span_exporter.get_finished_spans()
    stages = {name: _one(spans, name) for name in RAG_STAGES}
    server = next(s for s in spans if s.kind == SpanKind.SERVER and s.name == "POST /chat/stream")
    assert {_trace_id(s) for s in stages.values()} == {_trace_id(server)}

    # server -> retrieve -> {rewrite, rerank}; server -> route, generate
    assert _parent_id(stages["rag.retrieve"]) == _span_id(server)
    assert _parent_id(stages["rag.rewrite"]) == _span_id(stages["rag.retrieve"])
    assert _parent_id(stages["rag.rerank"]) == _span_id(stages["rag.retrieve"])
    assert _parent_id(stages["rag.route"]) == _span_id(server)
    assert _parent_id(stages["rag.generate"]) == _span_id(server)

    rewrite = stages["rag.rewrite"].attributes or {}
    assert rewrite["rag.rewrite.applied"] is True and rewrite["rag.rewrite.changed"] is True
    assert (stages["rag.retrieve"].attributes or {})["rag.hits"] == 2
    assert (stages["rag.rerank"].attributes or {})["rag.rerank.candidates"] == 2
    assert (stages["rag.route"].attributes or {})["rag.tier"] == "strong"
    gen = stages["rag.generate"]
    gen_attrs = gen.attributes or {}
    assert gen_attrs["rag.model"] == "strong-m"
    assert gen_attrs["rag.outcome"] == "complete"
    assert gen_attrs["rag.truncated"] is False
    assert gen_attrs["rag.output.chunks"] == 2
    assert gen.status.status_code == StatusCode.UNSET
    # generate ends with the model stream, inside the request's server span
    assert gen.end_time is not None and server.end_time is not None
    assert gen.end_time <= server.end_time

    # auto-instrumented database spans join the same trace
    db_spans = [s for s in spans if (s.attributes or {}).get("db.system") == "sqlite"]
    assert db_spans and {_trace_id(s) for s in db_spans} == {_trace_id(server)}

    # no user text (nor document text) in any span attribute, including auto-instrumented
    leaked = _attribute_text(spans)
    for secret in (QUESTION, FOLLOW_UP, "zebra-quartz", "zebra window", "kept for 30 days"):
        assert secret not in leaked


def test_llm_http_spans_nest_under_generate(
    traced_chat: Chat, span_exporter: InMemorySpanExporter
) -> None:
    """Work started by the provider stream runs with rag.generate as the current span."""
    _index("owner", "Atlas", ["Paris is the capital of France"])
    seen: list[str] = []

    class SpyingProvider(FakeProvider):
        def stream(self, model: str, messages: list[dict[str, str]]) -> Any:
            inner = super().stream(model, messages)

            async def run() -> Any:
                async for item in inner:
                    span = trace.get_current_span()
                    seen.append(getattr(span, "name", ""))
                    yield item

            return run()

    provider = SpyingProvider()
    llm_client = _make_llm(provider)
    app.dependency_overrides[chat.get_chat_llm] = lambda: llm_client
    app.dependency_overrides[chat.get_retriever] = lambda: Retriever(reranker=PassthroughReranker())
    parse_sse(traced_chat.post(QUESTION).text)
    assert seen and set(seen) == {"rag.generate"}


def test_generate_span_ends_with_error_status_on_stream_failure(
    traced_chat: Chat, span_exporter: InMemorySpanExporter
) -> None:
    _index("owner", "Atlas", ["Paris is the capital of France"])
    traced_chat.provider.scripts = [
        Script(tokens=["Paris "], fail_after=ProviderError("gemini HTTP 500 sk-abc"))
    ]
    events = parse_sse(traced_chat.post(QUESTION).text)
    assert events[-1] == ("error", {"code": "llm_stream_interrupted"})

    gen = _one(span_exporter.get_finished_spans(), "rag.generate")
    assert gen.end_time is not None  # finished (exported only once ended)
    assert gen.status.status_code == StatusCode.ERROR
    attrs = gen.attributes or {}
    assert attrs["rag.outcome"] == "llm_stream_interrupted"
    assert attrs["error.type"] == "LLMStreamError"
    assert "sk-abc" not in _attribute_text(span_exporter.get_finished_spans())
    assert not gen.events  # no exception event: its message could carry provider text


@pytest.mark.parametrize("spec_version", ["2.3", "2.4"])
def test_generate_span_ends_when_client_disconnects(
    traced_chat: Chat,
    span_exporter: InMemorySpanExporter,
    monkeypatch: pytest.MonkeyPatch,
    spec_version: str,
) -> None:
    _index("owner", "Atlas", ["Paris is the capital of France"])
    monkeypatch.setattr(chat, "HEARTBEAT_SECONDS", 0.01)
    traced_chat.provider.scripts = [Script(tokens=["Paris ", "is"], hang_after=True)]

    def probe() -> list[ReadableSpan]:
        return [s for s in span_exporter.get_finished_spans() if s.name == "rag.generate"]

    ended = asyncio.run(_asgi_disconnect_after_tokens(spec_version, probe))
    assert len(ended) == 1  # ended (and exported) before the event loop shut down
    attrs = ended[0].attributes or {}
    assert attrs["rag.outcome"] == "client_disconnected"
    assert attrs["rag.output.chunks"] == 2
    assert ended[0].status.status_code == StatusCode.UNSET


def test_generate_span_marks_all_providers_down(
    traced_chat: Chat, span_exporter: InMemorySpanExporter
) -> None:
    _index("owner", "Atlas", ["Paris is the capital of France"])
    traced_chat.provider.scripts = [Script(fail=ProviderError("down", status=503))]
    events = parse_sse(traced_chat.post(QUESTION).text)
    assert events[0][1] == {"tier": "none", "model": "retrieval-only"}

    gen = _one(span_exporter.get_finished_spans(), "rag.generate")
    assert gen.status.status_code == StatusCode.ERROR
    assert (gen.attributes or {})["rag.outcome"] == "all_providers_down"


def test_no_hits_skips_route_and_generate_spans(
    traced_chat: Chat, span_exporter: InMemorySpanExporter
) -> None:
    parse_sse(traced_chat.post(QUESTION).text)
    names = {s.name for s in span_exporter.get_finished_spans()}
    assert "rag.retrieve" in names
    assert not names & {"rag.route", "rag.generate"}


def test_retrieval_failure_marks_retrieve_span(
    traced_chat: Chat, span_exporter: InMemorySpanExporter
) -> None:
    app.dependency_overrides[chat.get_retriever] = lambda: FakeRetriever(
        {"owner": [_hit(1)]}, fail=True
    )
    parse_sse(traced_chat.post(QUESTION).text)
    span = _one(span_exporter.get_finished_spans(), "rag.retrieve")
    assert span.status.status_code == StatusCode.ERROR
    assert "secret-host" not in _attribute_text([span]) and not span.events


def test_health_probes_are_not_traced(
    client: TestClient, span_exporter: InMemorySpanExporter
) -> None:
    assert client.get("/healthz").status_code == 200
    assert not [s for s in span_exporter.get_finished_spans() if s.kind == SpanKind.SERVER]


# -- Celery propagation ---------------------------------------------------------------


def test_celery_task_span_is_child_of_request_trace(
    monkeypatch: pytest.MonkeyPatch, span_exporter: InMemorySpanExporter
) -> None:
    """Publish through a real (in-memory) broker, then run the task the way a worker
    does, in a fresh context: the only link to the request is the message headers."""
    from celery.worker.request import Request

    monkeypatch.setitem(celery_app.conf, "task_always_eager", False)
    tracer = trace.get_tracer("test")
    with Connection("memory://") as conn:
        queue = conn.SimpleQueue("celery")
        with tracer.start_as_current_span("POST /documents", kind=SpanKind.SERVER) as request:
            ingest_document.apply_async(args=("not-a-uuid",), producer=conn.Producer())
        message = queue.get(timeout=1)
        assert "traceparent" in message.headers

        worker_request = Request(message, app=celery_app, task=ingest_document, hostname="w1")
        contextvars.Context().run(worker_request.execute)  # nothing inherited
        queue.close()

    spans = span_exporter.get_finished_spans()
    publish = _one(spans, "apply_async/ingest_document")
    run = _one(spans, "run/ingest_document")
    request_ctx = request.get_span_context()
    assert _trace_id(publish) == _trace_id(run) == request_ctx.trace_id
    assert _parent_id(publish) == request_ctx.span_id
    assert _parent_id(run) == _span_id(publish)
    assert run.kind == SpanKind.CONSUMER


# -- setup_telemetry ------------------------------------------------------------------


@pytest.fixture
def fresh_telemetry(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Pretend setup_telemetry never ran; record what it would install."""
    for name in (
        "OTEL_ENABLED",
        "OTEL_SDK_DISABLED",
        "OTEL_TRACES_EXPORTER",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_TRACES_SAMPLER_ARG",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(telemetry, "_setup_done", False)
    monkeypatch.setattr(telemetry, "_provider", None)
    installed: list[Any] = []
    monkeypatch.setattr(trace, "set_tracer_provider", installed.append)
    monkeypatch.setattr(telemetry, "_instrument_libraries", lambda p: installed.append(("lib", p)))
    return installed


def test_setup_telemetry_is_noop_without_endpoint(fresh_telemetry: list[Any]) -> None:
    telemetry.setup_telemetry("docairag-api")
    assert fresh_telemetry == []
    assert not telemetry.is_enabled()
    plain = FastAPI()
    telemetry.instrument_app(plain)  # no-op too
    assert not getattr(plain, "_is_instrumented_by_opentelemetry", False)


def test_setup_telemetry_is_idempotent_and_configures_otlp(
    fresh_telemetry: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector.invalid:4318")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "Authorization=Basic%20c2VjcmV0LXRva2Vu")
    monkeypatch.setenv("OTEL_TRACES_SAMPLER_ARG", "0.25")
    with caplog.at_level(logging.DEBUG):
        telemetry.setup_telemetry("docairag-worker")
        telemetry.setup_telemetry("docairag-worker")
    providers = [p for p in fresh_telemetry if isinstance(p, TracerProvider)]
    assert len(providers) == 1 and len(fresh_telemetry) == 2  # provider + libraries, once
    provider = providers[0]
    try:
        attrs = provider.resource.attributes
        assert attrs["service.name"] == "docairag-worker"
        assert attrs["deployment.environment"] == "test"
        assert "0.25" in provider.sampler.get_description()
        assert "ParentBased" in provider.sampler.get_description()
        processors = provider._active_span_processor._span_processors
        assert [type(p) for p in processors] == [BatchSpanProcessor]
        assert "c2VjcmV0" not in caplog.text
    finally:
        provider.shutdown()  # empty queue: nothing is sent


def test_sdk_disabled_wins() -> None:
    assert not telemetry.telemetry_enabled({"OTEL_ENABLED": "true", "OTEL_SDK_DISABLED": "true"})
    assert telemetry.telemetry_enabled({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318"})
    assert not telemetry.telemetry_enabled({})


def test_sample_ratio_parsing() -> None:
    assert telemetry.sample_ratio({}) == 1.0
    assert telemetry.sample_ratio({"OTEL_TRACES_SAMPLER_ARG": "0.1"}) == 0.1
    assert telemetry.sample_ratio({"OTEL_TRACES_SAMPLER_ARG": "7"}) == 1.0
    assert telemetry.sample_ratio({"OTEL_TRACES_SAMPLER_ARG": "lots"}) == 1.0


# -- JSON logs ------------------------------------------------------------------------


def _json_logger(name: str) -> tuple[logging.Logger, io.StringIO, logging.Handler]:
    stream = io.StringIO()
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter("docairag-api"))
    logger = logging.getLogger(name)
    logger.addHandler(handler)
    return logger, stream, handler


def test_log_records_include_trace_id(caplog: pytest.LogCaptureFixture) -> None:
    logger, stream, handler = _json_logger("app.tests.telemetry")
    tracer = trace.get_tracer("test")
    try:
        with caplog.at_level(logging.INFO, logger="app.tests.telemetry"):
            with tracer.start_as_current_span("unit") as span:
                logger.info("inside %s", "a span")
            logger.warning("outside")
    finally:
        logger.removeHandler(handler)

    ctx = span.get_span_context()
    inside, outside = (json.loads(line) for line in stream.getvalue().splitlines())
    assert inside["trace_id"] == format(ctx.trace_id, "032x")
    assert inside["span_id"] == format(ctx.span_id, "016x")
    assert set(inside) == {"ts", "level", "logger", "message", "service", "trace_id", "span_id"}
    assert (inside["level"], inside["logger"], inside["message"], inside["service"]) == (
        "INFO",
        "app.tests.telemetry",
        "inside a span",
        "docairag-api",
    )
    assert inside["ts"].endswith("+00:00")
    assert "trace_id" not in outside and outside["level"] == "WARNING"
    # caplog still sees the records, with the ids as attributes
    assert [r.getMessage() for r in caplog.records] == ["inside a span", "outside"]
    assert getattr(caplog.records[0], "trace_id", None) == format(ctx.trace_id, "032x")
    assert getattr(caplog.records[1], "trace_id", "unset") is None


def test_json_log_redacts_secrets_and_formats_exceptions() -> None:
    logger, stream, handler = _json_logger("app.tests.redact")
    try:
        try:
            raise RuntimeError("upstream said api_key=AIzaSyA1234567890abcdef")
        except RuntimeError:
            logger.exception("call failed: Authorization: Bearer abc.def.ghijkl token=s3cr3t")
    finally:
        logger.removeHandler(handler)
    line = stream.getvalue()
    entry = json.loads(line)
    assert "abc.def" not in line and "s3cr3t" not in line and "AIzaSy" not in line
    assert "RuntimeError" in entry["exc"]
    assert redact("password=hunter2&x=1") == "password=[REDACTED]&x=1"
    assert redact("llm stream interrupted after 3 tokens") == (
        "llm stream interrupted after 3 tokens"
    )


def test_configure_logging_routes_uvicorn_through_one_json_handler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = logging.getLogger()
    access = logging.getLogger("uvicorn.access")
    monkeypatch.setattr(logging_config, "_handler", None)
    monkeypatch.setattr(root, "level", root.level)
    monkeypatch.setattr(access, "handlers", [logging.StreamHandler(io.StringIO())])
    monkeypatch.setattr(access, "propagate", False)
    before = list(root.handlers)
    try:
        configure_logging("docairag-api", level="INFO")
        configure_logging("docairag-api", level="INFO")  # idempotent
        added = [h for h in root.handlers if h not in before]
        assert len(added) == 1 and isinstance(added[0].formatter, JsonFormatter)
        assert access.handlers == [] and access.propagate is True  # written once, as JSON
        assert logging.getLogger("httpx").level == logging.WARNING
    finally:
        for h in root.handlers[:]:
            if h not in before:
                root.removeHandler(h)
