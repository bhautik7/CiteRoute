import httpx
import pytest

from app.rerank import Reranker, lexical_scorer
from app.vectorstore import Hit

KEY = "cohere-secret-key-123"


def _hit(i: int, text: str) -> Hit:
    return Hit(chunk_id=f"c{i}", doc_id="d", text=text, heading_path=[], score=0.0, ord=i)


HITS = [_hit(0, "apples"), _hit(1, "bananas"), _hit(2, "cherries")]


def _no_local(query: str, texts: list[str]) -> list[float]:
    raise RuntimeError("local model unavailable")


def _cohere_ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "results": [
                {"index": 2, "relevance_score": 0.9},
                {"index": 0, "relevance_score": 0.5},
                {"index": 1, "relevance_score": 0.1},
            ]
        },
    )


def _reranker(handler=None, **kwargs):  # type: ignore[no-untyped-def]
    client = httpx.Client(transport=httpx.MockTransport(handler)) if handler else None
    kwargs.setdefault("api_key", "")
    return Reranker(client=client, sleep=lambda s: None, **kwargs)


def test_rerank_orders_by_relevance_fake_scorer() -> None:
    scores = {"apples": 0.2, "bananas": 0.9, "cherries": 0.5}
    r = _reranker(local_scorer=lambda q, texts: [scores[t] for t in texts])
    out = r.rerank("q", HITS, top_k=2)
    assert [h.text for h in out] == ["bananas", "cherries"]
    assert [h.score for h in out] == [0.9, 0.5]  # reranker score replaces Hit.score
    assert r.last_used == "local"


def test_rerank_uses_cohere_and_hides_key_from_url() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _cohere_ok(request)

    r = _reranker(handler, api_key=KEY, local_scorer=_no_local)
    out = r.rerank("q", HITS, top_k=2)
    assert [h.chunk_id for h in out] == ["c2", "c0"]
    assert r.last_used == "cohere"
    assert seen[0].headers["authorization"] == f"Bearer {KEY}"
    assert KEY not in str(seen[0].url)


def test_rerank_falls_back_when_cohere_errors() -> None:
    r = _reranker(
        lambda req: httpx.Response(500),
        api_key=KEY,
        local_scorer=lambda q, texts: [float(len(t)) for t in texts],
    )
    out = r.rerank("q", HITS)
    assert r.last_used == "local"
    assert out[0].text == "cherries"


def test_cohere_retries_once_on_429() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(429) if len(calls) == 1 else _cohere_ok(request)

    r = _reranker(handler, api_key=KEY, local_scorer=_no_local)
    r.rerank("q", HITS)
    assert len(calls) == 2
    assert r.last_used == "cohere"


def test_cohere_retries_at_most_once() -> None:
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(503)

    r = _reranker(handler, api_key=KEY, local_scorer=lambda q, t: [1.0] * len(t))
    r.rerank("q", HITS)
    assert len(calls) == 2


def test_cohere_timeout_falls_back() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("slow", request=request)

    r = _reranker(handler, api_key=KEY, local_scorer=lambda q, t: [1.0] * len(t))
    assert len(r.rerank("q", HITS)) == 3
    assert r.last_used == "local"


def test_missing_key_skips_cohere() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("cohere must not be called without a key")

    r = _reranker(handler, api_key="", local_scorer=lambda q, t: [1.0] * len(t))
    r.rerank("q", HITS)
    assert r.last_used == "local"


def test_cohere_key_never_in_exception_text(caplog: pytest.LogCaptureFixture) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"boom {request.headers['authorization']}", request=request)

    r = _reranker(handler, api_key=KEY, local_scorer=lambda q, t: [1.0] * len(t))
    with caplog.at_level("DEBUG"):
        r.rerank("q", HITS)
    assert KEY not in caplog.text
    with pytest.raises(Exception) as info:
        r._cohere("q", HITS, 3)
    assert KEY not in str(info.value)


def test_fall_through_ends_in_lexical() -> None:
    hits = [_hit(0, "bananas are yellow"), _hit(1, "the quarterly revenue report")]
    r = _reranker(lambda req: httpx.Response(500), api_key=KEY, local_scorer=_no_local)
    out = r.rerank("quarterly revenue", hits)
    assert r.last_used == "lexical"
    assert out[0].chunk_id == "c1"


def test_absolute_last_resort_returns_original_order(monkeypatch: pytest.MonkeyPatch) -> None:
    def bad(query: str, texts: list[str]) -> list[float]:
        raise RuntimeError("nope")

    monkeypatch.setattr("app.rerank.lexical_scorer", bad)
    r = _reranker(local_scorer=_no_local)
    out = r.rerank("q", HITS, top_k=2)
    assert [h.chunk_id for h in out] == ["c0", "c1"]
    assert r.last_used == "original"


def test_lexical_scorer_prefers_overlap() -> None:
    s = lexical_scorer("red apple pie", ["red apple pie recipe", "blue car"])
    assert s[0] > s[1]


def test_rerank_empty_hits_makes_no_calls() -> None:
    r = _reranker(lambda req: pytest.fail("called"), api_key=KEY, local_scorer=_no_local)
    assert r.rerank("q", []) == []


class _Clock:
    def __init__(self) -> None:
        self.t = 1000.0

    def __call__(self) -> float:
        return self.t


def test_cohere_client_is_reused() -> None:
    r = Reranker(api_key=KEY, local_scorer=_no_local, sleep=lambda s: None)
    r._client = httpx.Client(transport=httpx.MockTransport(_cohere_ok))
    first = r._client
    r.rerank("q", HITS)
    r.rerank("q", HITS)
    assert r._client is first


def test_default_client_created_once(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[httpx.Client] = []
    real = httpx.Client

    def factory(*a: object, **k: object) -> httpx.Client:
        c = real(transport=httpx.MockTransport(_cohere_ok))
        made.append(c)
        return c

    monkeypatch.setattr(httpx, "Client", factory)
    r = Reranker(api_key=KEY, local_scorer=_no_local, sleep=lambda s: None)
    r.rerank("q", HITS)
    r.rerank("q", HITS)
    assert len(made) == 1


def test_local_stage_cooldown_after_failure() -> None:
    clock = _Clock()
    calls: list[int] = []

    def local(q: str, texts: list[str]) -> list[float]:
        calls.append(1)
        raise ImportError("no fastembed")

    r = Reranker(api_key="", local_scorer=local, clock=clock)
    r.rerank("q", HITS)
    r.rerank("q", HITS)
    assert len(calls) == 1
    assert r.last_used == "lexical"
    clock.t += 301
    r.rerank("q", HITS)
    assert len(calls) == 2


def test_cohere_circuit_breaker_and_recovery() -> None:
    clock = _Clock()
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(500)

    r = Reranker(
        api_key=KEY,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        local_scorer=lambda q, t: [1.0] * len(t),
        sleep=lambda s: None,
        clock=clock,
    )
    r.rerank("q", HITS)
    n = len(calls)
    r.rerank("q", HITS)
    assert len(calls) == n  # breaker open: transport not hit
    clock.t += 61
    r.rerank("q", HITS)
    assert len(calls) > n


def test_cohere_auth_failure_disables_until_restart() -> None:
    clock = _Clock()
    calls: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(1)
        return httpx.Response(401)

    r = Reranker(
        api_key=KEY,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        local_scorer=lambda q, t: [1.0] * len(t),
        clock=clock,
    )
    r.rerank("q", HITS)
    clock.t += 100000
    r.rerank("q", HITS)
    assert len(calls) == 1


def test_fastembed_scorer_lazy_single_load(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import types

    from app.rerank import FastembedScorer

    loads: list[str] = []

    class FakeEncoder:
        def __init__(self, model_name: str) -> None:
            loads.append(model_name)

        def rerank(self, query: str, texts: list[str]) -> list[object]:
            return [1, 2][: len(texts)]

    mod = types.ModuleType("fastembed.rerank.cross_encoder")
    mod.TextCrossEncoder = FakeEncoder  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", types.ModuleType("fastembed"))
    monkeypatch.setitem(sys.modules, "fastembed.rerank", types.ModuleType("fastembed.rerank"))
    monkeypatch.setitem(sys.modules, "fastembed.rerank.cross_encoder", mod)
    scorer = FastembedScorer("m")
    assert loads == []
    out = scorer("q", ["a", "b"])
    scorer("q", ["a", "b"])
    assert loads == ["m"]
    assert out == [1.0, 2.0] and all(isinstance(x, float) for x in out)
