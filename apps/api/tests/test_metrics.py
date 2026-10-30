"""Prometheus metrics: names, labels (bounded cardinality), /metrics protection and the
instrumentation seams (HTTP, RAG stages, routing, LLM, ingestion, cache, rate limits).

Every test starts from a fresh registry (``fresh_metrics`` in conftest), so values are
absolute and the tests are order independent.
"""

import asyncio
import os
import subprocess
import sys
import textwrap
import uuid
from collections.abc import Generator
from pathlib import Path

import pytest
from conftest import FakeRedis
from fastapi.testclient import TestClient
from prometheus_client import generate_latest
from sqlalchemy import Engine
from test_chat import FakeProvider, FakeRetriever, Script, SpyRouter, _auth, _hit

from app import cache, metrics
from app.config import Settings, get_settings
from app.embeddings import FakeEmbedder
from app.llm import AllProvidersDown, LLMClient, ProviderError, Target
from app.main import app
from app.redis_client import RedisGuard
from app.routers import chat

EXPECTED_NAMES = [
    "http_requests_total",
    "http_request_duration_seconds",
    "rag_stage_duration_seconds",
    "route_decisions_total",
    "llm_tokens_total",
    "llm_cost_usd_total",
    "llm_errors_total",
    "llm_fallbacks_total",
    "ingest_duration_seconds",
    "ingest_failures_total",
    "queue_depth",
    "cache_hits_total",
    "cache_misses_total",
    "rate_limited_total",
    "llm_circuit_open",
    "rag_degraded_total",
    "chat_ttft_seconds",
]
TOKEN = "metrics-token-0123456789abcdef"


def value(name: str, **labels: str) -> float:
    found = metrics.get_metrics().registry.get_sample_value(name, labels)
    return 0.0 if found is None else found


def label_values(name: str, label: str) -> set[str]:
    """Every value ``label`` takes across the samples of metric family ``name``."""
    out: set[str] = set()
    for family in metrics.get_metrics().registry.collect():
        for sample in family.samples:
            if sample.name == name and label in sample.labels:
                out.add(sample.labels[label])
    return out


@pytest.fixture
def token(monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setattr(get_settings(), "metrics_token", TOKEN)
    return TOKEN


def scrape(client: TestClient, bearer: str | None = TOKEN) -> str:
    headers = {"Authorization": f"Bearer {bearer}"} if bearer else {}
    resp = client.get("/metrics", headers=headers)
    assert resp.status_code == 200, resp.text
    assert resp.headers["content-type"].startswith("text/plain")
    return str(resp.text)


# -- /metrics -------------------------------------------------------------------------


def test_metrics_endpoint_exposes_expected_names(client: TestClient, token: str) -> None:
    body = scrape(client)
    for name in EXPECTED_NAMES:
        assert f"# HELP {name} " in body, name
    assert 'queue_depth{queue="celery"} 0.0' in body


def test_metrics_requires_token_when_configured(client: TestClient, token: str) -> None:
    assert client.get("/metrics").status_code == 401
    wrong = client.get("/metrics", headers={"Authorization": "Bearer nope"})
    assert wrong.status_code == 401
    assert wrong.headers["www-authenticate"] == "Bearer"
    assert client.get("/metrics", headers={"Authorization": f"Basic {TOKEN}"}).status_code == 401
    scrape(client)


def test_metrics_without_token_is_loopback_only_and_never_in_production(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "metrics_token", "")
    # TestClient's default peer is "testclient": not loopback
    with TestClient(app) as remote:
        assert remote.get("/metrics").status_code == 404
    with TestClient(app, client=("127.0.0.1", 40000)) as local:
        assert local.get("/metrics").status_code == 200
        monkeypatch.setattr(settings, "app_env", "production")
        assert local.get("/metrics").status_code == 404


def test_metrics_can_be_disabled(
    client: TestClient, token: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "metrics_enabled", False)
    resp = client.get("/metrics", headers={"Authorization": f"Bearer {TOKEN}"})
    assert resp.status_code == 404


def test_short_metrics_token_is_rejected_outside_tests() -> None:
    weak = Settings(
        app_env="production", jwt_secret="x" * 40, owner_password="pw-real", metrics_token="short"
    )
    with pytest.raises(RuntimeError, match="METRICS_TOKEN"):
        weak.validate_secrets()


# -- HTTP RED metrics -----------------------------------------------------------------


def test_http_path_label_uses_route_template(client: TestClient) -> None:
    login = client.post("/auth/login", json={"password": "owner-pass"})
    headers = {"Authorization": f"Bearer {login.json()['token']}"}
    for _ in range(2):
        resp = client.get(f"/documents/{uuid.uuid4()}", headers=headers)
        assert resp.status_code == 404
    template = {"method": "GET", "route": "/documents/{document_id}", "status": "404"}
    assert value("http_requests_total", **template) == 2
    assert value("http_requests_total", method="POST", route="/auth/login", status="200") == 1
    assert (
        value("http_request_duration_seconds_count", method="GET", route="/documents/{document_id}")
        == 2
    )
    assert not any(
        "-" in r and r.count("-") >= 4 for r in label_values("http_requests_total", "route")
    )


def test_unknown_paths_collapse_into_one_label(client: TestClient) -> None:
    for i in range(5):
        assert client.get(f"/no/such/path/{i}").status_code == 404
    assert client.request("BREW", "/documents").status_code == 405
    assert value("http_requests_total", method="GET", route="unmatched", status="404") == 5
    assert value("http_requests_total", method="OTHER", route="/documents", status="405") == 1
    assert label_values("http_requests_total", "route") == {"unmatched", "/documents"}
    assert label_values("http_requests_total", "method") == {"GET", "OTHER"}


def test_health_and_metrics_endpoints_are_not_counted(client: TestClient, token: str) -> None:
    client.get("/healthz")
    scrape(client)
    routes = label_values("http_requests_total", "route")
    assert "/healthz" not in routes and "/metrics" not in routes


# -- chat / RAG -----------------------------------------------------------------------


def _llm(
    provider: FakeProvider, models: tuple[str, str] = ("gemini-2.5-flash", "weak-m")
) -> LLMClient:
    async def no_sleep(_: float) -> None:
        return None

    settings = Settings(llm_max_retries=0, llm_first_token_timeout_seconds=5.0)
    chains = {"strong": [Target("fake", models[0])], "weak": [Target("fake", models[1])]}
    return LLMClient({"fake": provider}, settings=settings, chains=chains, sleep=no_sleep)


@pytest.fixture
def chat_client(client: TestClient) -> Generator[tuple[TestClient, FakeProvider]]:
    provider = FakeProvider()
    llm_client = _llm(provider)
    retriever = FakeRetriever({"owner": [_hit(1), _hit(2)]})
    app.dependency_overrides[chat.get_chat_llm] = lambda: llm_client
    app.dependency_overrides[chat.get_retriever] = lambda: retriever
    app.dependency_overrides[chat.get_chat_router] = lambda: SpyRouter("strong")
    yield client, provider


def _ask(client: TestClient, message: str = "What is the capital of France?") -> str:
    resp = client.post("/chat/stream", json={"message": message}, headers=_auth("owner"))
    assert resp.status_code == 200
    return str(resp.text)


def test_chat_increments_route_decisions(chat_client: tuple[TestClient, FakeProvider]) -> None:
    client, _ = chat_client
    _ask(client)
    _ask(client)
    assert value("route_decisions_total", tier="strong") == 2
    assert value("route_decisions_total", tier="weak") == 0


def test_chat_records_stage_durations_ttft_and_llm_usage(
    chat_client: tuple[TestClient, FakeProvider],
) -> None:
    client, _ = chat_client
    _ask(client)
    for stage in ("retrieve", "route", "generate"):
        assert value("rag_stage_duration_seconds_count", stage=stage) == 1, stage
    assert value("chat_ttft_seconds_count", tier="strong") == 1
    tokens_in = value("llm_tokens_total", model="gemini-2.5-flash", direction="in")
    tokens_out = value("llm_tokens_total", model="gemini-2.5-flash", direction="out")
    assert tokens_in > 0 and tokens_out > 0
    expected = (tokens_in * 0.30 + tokens_out * 2.50) / 1_000_000
    assert value("llm_cost_usd_total", model="gemini-2.5-flash") == pytest.approx(expected)
    route = {"method": "POST", "route": "/chat/stream", "status": "200"}
    assert value("http_requests_total", **route) == 1


def test_all_providers_down_counts_degraded_answer(
    chat_client: tuple[TestClient, FakeProvider],
) -> None:
    client, provider = chat_client
    provider.scripts = [Script(fail=ProviderError("boom", status=503))]
    assert "retrieval-only" in _ask(client)
    assert value("rag_degraded_total", reason="all_providers_down") == 1
    assert value("llm_errors_total", provider="fake", kind="server_error") == 1
    assert value("llm_tokens_total", model="retrieval-only", direction="in") == 0


def test_llm_errors_and_fallbacks_are_counted_per_provider() -> None:
    primary = FakeProvider(name="a", scripts=[Script(fail=ProviderError("x", status=429))])
    backup = FakeProvider(name="b")
    client = LLMClient(
        {"a": primary, "b": backup},
        settings=Settings(llm_max_retries=0),
        chains={"strong": [Target("a", "m1"), Target("b", "m2")], "weak": []},
    )

    async def run() -> str:
        return "".join([t async for t in client.stream("strong", [])])

    assert asyncio.run(run())
    assert value("llm_errors_total", provider="a", kind="rate_limited") == 1
    assert value("llm_fallbacks_total", tier="strong") == 1
    assert value("llm_errors_total", provider="b", kind="rate_limited") == 0

    lonely = LLMClient(
        {"a": FakeProvider(name="a", scripts=[Script(fail=TimeoutError())])},
        settings=Settings(llm_max_retries=0),
        chains={"weak": [Target("a", "m1")], "strong": []},
    )

    async def fail() -> None:
        async for _ in lonely.stream("weak", []):
            pass

    with pytest.raises(AllProvidersDown):
        asyncio.run(fail())
    assert value("llm_errors_total", provider="a", kind="timeout") == 1


def test_circuit_open_gauge_reports_provider_breakers(monkeypatch: pytest.MonkeyPatch) -> None:
    flaky = FakeProvider(name="a", scripts=[Script(fail=ProviderError("x", status=401))])
    client = LLMClient(
        {"a": flaky, "b": FakeProvider(name="b")},
        settings=Settings(llm_max_retries=0),
        chains={"weak": [Target("a", "m1"), Target("b", "m2")], "strong": []},
    )
    monkeypatch.setattr("app.llm.get_llm_client", lambda: client)

    async def run() -> None:
        async for _ in client.stream("weak", []):
            pass

    asyncio.run(run())
    assert value("llm_circuit_open", provider="a") == 1
    assert value("llm_circuit_open", provider="b") == 0


# -- ingestion ------------------------------------------------------------------------


def _owner(client: TestClient) -> dict[str, str]:
    login = client.post("/auth/login", json={"password": "owner-pass"})
    return {"Authorization": f"Bearer {login.json()['token']}"}


def test_failed_ingest_increments_failures(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.ingest import parsers

    def explode(data: bytes, filename: str) -> parsers.ParsedDoc:
        raise IndexError("library bug")

    monkeypatch.setitem(parsers._PARSERS, ".txt", explode)
    owner = _owner(client)
    resp = client.post("/documents", headers=owner, files={"file": ("crash.txt", b"anything")})
    assert resp.status_code == 202
    assert value("ingest_failures_total", reason="parse_error") == 1
    assert value("ingest_duration_seconds_count", outcome="failed") == 1
    assert value("ingest_duration_seconds_count", outcome="ready") == 0


def test_successful_ingest_records_duration(client: TestClient) -> None:
    owner = _owner(client)
    resp = client.post("/documents", headers=owner, files={"file": ("ok.txt", b"hello world")})
    assert resp.status_code == 202
    assert value("ingest_duration_seconds_count", outcome="ready") == 1
    assert label_values("ingest_failures_total", "reason") == set()


# -- cache, rate limits, queue depth --------------------------------------------------


def test_cache_hit_and_miss_counters_move(fake_redis: FakeRedis) -> None:
    store = cache.Cache(RedisGuard(fake_redis))
    embedder = FakeEmbedder(dim=8)
    cache.cached_query_embedding(embedder, "hello", cache=store, ttl_s=60)
    cache.cached_query_embedding(embedder, "hello", cache=store, ttl_s=60)
    cache.cached_query_embedding(embedder, "hello", cache=store, ttl_s=60)
    assert value("cache_misses_total", cache="query_embedding") == 1
    assert value("cache_hits_total", cache="query_embedding") == 2


def test_rate_limit_rejections_are_counted_by_route(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(get_settings(), "rate_limit_login_requests", 1)
    client.post("/auth/login", json={"password": "wrong"})
    assert client.post("/auth/login", json={"password": "wrong"}).status_code == 429
    assert value("rate_limited_total", route="login") == 1


def test_queue_depth_is_cached_and_fail_soft(fake_redis: FakeRedis) -> None:
    fake_redis.lists["celery"] = [b"a", b"b", b"c"]
    assert value("queue_depth", queue="celery") == 3
    calls = fake_redis.round_trips
    fake_redis.lists["celery"].append(b"d")
    assert value("queue_depth", queue="celery") == 3  # cached: no new LLEN
    assert fake_redis.round_trips == calls

    metrics.get_metrics().queue_depth.expire()
    fake_redis.down = True
    # Redis down: the last known value is kept, and the scrape itself never fails
    assert value("queue_depth", queue="celery") == 3


def test_queue_depth_is_omitted_until_known(fake_redis: FakeRedis) -> None:
    fake_redis.down = True
    assert (
        metrics.get_metrics().registry.get_sample_value("queue_depth", {"queue": "celery"}) is None
    )


# -- multiprocess (API + Celery worker in one container) ------------------------------


WORKER_SNIPPET = textwrap.dedent(
    """
    from app import metrics
    metrics.record_ingest_failure("parse_error")
    metrics.observe_ingest("failed", 2.0)
    """
)


def test_multiprocess_mode_exposes_worker_metrics_through_api(tmp_path: Path) -> None:
    """With PROMETHEUS_MULTIPROC_DIR set, another process's values (the worker's) are in
    the API's scrape output."""
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(tmp_path)}
    api_dir = Path(__file__).resolve().parent.parent
    subprocess.run([sys.executable, "-c", WORKER_SNIPPET], env=env, cwd=api_dir, check=True)
    output = generate_latest(metrics.multiprocess_registry(str(tmp_path))).decode()
    assert 'ingest_failures_total{reason="parse_error"} 1.0' in output
    assert 'ingest_duration_seconds_count{outcome="failed"} 1.0' in output


def test_metric_helpers_never_raise(monkeypatch: pytest.MonkeyPatch) -> None:
    """A failing metric (e.g. an unwritable multiprocess dir) must not fail the request or
    Celery task being measured."""

    def boom() -> None:
        raise FileNotFoundError("/tmp/prometheus/histogram_1.db")

    monkeypatch.setattr(metrics, "get_metrics", boom)
    metrics.observe_ingest("ok", 1.0)
    metrics.record_ingest_failure("parse_error")
    metrics.observe_stage("retrieve", 0.1)
    metrics.record_cache("embedding", True)
    metrics.record_rate_limited("chat")
