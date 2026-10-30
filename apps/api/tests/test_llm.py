import asyncio
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from app import cost
from app.config import Settings
from app.llm import (
    AllProvidersDown,
    Attempt,
    GeminiProvider,
    GroqProvider,
    LLMClient,
    LLMStream,
    LLMStreamError,
    ProviderError,
    Target,
    build_chains,
)

FIXTURES = Path(__file__).parent / "fixtures" / "llm"
MESSAGES = [
    {"role": "system", "content": "Answer from the context."},
    {"role": "user", "content": "What is the refund policy?"},
]
GEMINI_KEY = "gemini-secret-key-abc123"
GROQ_KEY = "groq-secret-key-xyz789"

FLASH = "gemini-2.5-flash"
FLASH_LITE = "gemini-2.5-flash-lite"
L70 = "llama-3.3-70b-versatile"
L8 = "llama-3.1-8b-instant"


# -- fakes --------------------------------------------------------------------------


@dataclass
class Ok:
    tokens: list[str]


@dataclass
class Fail:
    exc: Exception


@dataclass
class Hang:
    pass


@dataclass
class Partial:
    tokens: list[str]
    exc: Exception


Behaviour = Ok | Fail | Hang | Partial


@dataclass
class FakeProvider:
    name: str
    script: dict[str, list[Behaviour]] = field(default_factory=dict)
    default: Behaviour = field(default_factory=lambda: Ok(["ok"]))
    available: bool = True
    calls: list[str] = field(default_factory=list)

    def stream(self, model: str, messages: list[dict[str, str]]) -> AsyncIterator[str]:
        self.calls.append(model)
        queue = self.script.get(model, [])
        behaviour = queue.pop(0) if queue else self.default
        return self._run(behaviour)

    async def _run(self, b: Behaviour) -> AsyncIterator[str]:
        if isinstance(b, Fail):
            raise b.exc
        if isinstance(b, Hang):
            await asyncio.sleep(10)
        if isinstance(b, Ok | Partial):
            for t in b.tokens:
                await asyncio.sleep(0)
                yield t
        if isinstance(b, Partial):
            raise b.exc


def _settings(**overrides: Any) -> Settings:
    base: dict[str, Any] = {
        "gemini_strong_model": FLASH,
        "gemini_weak_model": FLASH_LITE,
        "groq_strong_model": L70,
        "groq_weak_model": L8,
        "llm_max_retries": 1,
        "llm_first_token_timeout_seconds": 0.05,
        "llm_stream_idle_timeout_seconds": 1.0,
        "llm_breaker_failure_threshold": 2,
        "llm_breaker_cooldown_seconds": 30.0,
        "llm_breaker_auth_cooldown_seconds": 600.0,
        "llm_max_retry_after_seconds": 5.0,
        "chaos_llm_fail_rate": 0.0,
    }
    base.update(overrides)
    return Settings(**base)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def _client(
    gemini: FakeProvider,
    groq: FakeProvider,
    settings: Settings | None = None,
    sleeps: list[float] | None = None,
    clock: Clock | None = None,
    rng: Any = None,
) -> LLMClient:
    recorded = sleeps if sleeps is not None else []

    async def fake_sleep(s: float) -> None:
        recorded.append(s)

    kwargs: dict[str, Any] = {}
    if rng is not None:
        kwargs["rng"] = rng
    return LLMClient(
        {"gemini": gemini, "groq": groq},
        settings=settings or _settings(),
        sleep=fake_sleep,
        clock=clock or Clock(),
        **kwargs,
    )


async def _drain(stream: AsyncIterator[str]) -> list[str]:
    return [t async for t in stream]


def collect(stream: AsyncIterator[str]) -> list[str]:
    return asyncio.run(_drain(stream))


def rate_limited(retry_after: float | None = None) -> ProviderError:
    return ProviderError("HTTP 429", status=429, retry_after=retry_after)


# -- chains -------------------------------------------------------------------------


def test_strong_chain_order_exact() -> None:
    chains = build_chains(_settings())
    assert chains["strong"] == [
        Target("gemini", FLASH),
        Target("groq", L70),
        Target("groq", L8),
        Target("gemini", FLASH_LITE),
    ]


def test_weak_chain_order_exact() -> None:
    assert build_chains(_settings())["weak"] == [Target("groq", L8), Target("gemini", FLASH_LITE)]


def test_strong_chain_tries_targets_in_order() -> None:
    order: list[str] = []

    class Recording(FakeProvider):
        def stream(self, model: str, messages: list[dict[str, str]]) -> AsyncIterator[str]:
            order.append(model)
            return super().stream(model, messages)

    bad = Fail(ProviderError("HTTP 400", status=400))
    gemini = Recording("gemini", default=bad)
    groq = Recording("groq", default=bad)
    with pytest.raises(AllProvidersDown):
        collect(_client(gemini, groq).stream("strong", MESSAGES))
    assert order == [FLASH, L70, L8, FLASH_LITE]


def test_weak_chain_tries_targets_in_order() -> None:
    gemini = FakeProvider("gemini", default=Ok(["lite"]))
    groq = FakeProvider("groq", default=Fail(ProviderError("HTTP 400", status=400)))
    stream = _client(gemini, groq).stream("weak", MESSAGES)
    assert collect(stream) == ["lite"]
    assert groq.calls == [L8] and gemini.calls == [FLASH_LITE]
    assert stream.served_by == Target("gemini", FLASH_LITE)
    assert stream.attempts == [
        Attempt("groq", L8, "HTTP 400"),
        Attempt("gemini", FLASH_LITE, "served"),
    ]


def test_unknown_tier_rejected() -> None:
    with pytest.raises(ValueError):
        _client(FakeProvider("gemini"), FakeProvider("groq")).stream("medium", MESSAGES)


# -- fallback -----------------------------------------------------------------------


def test_llm_falls_back_on_timeout() -> None:
    gemini = FakeProvider("gemini", script={FLASH: [Hang(), Hang()]})
    groq = FakeProvider("groq", default=Ok(["from", " groq"]))
    stream = _client(gemini, groq).stream("strong", MESSAGES)
    assert collect(stream) == ["from", " groq"]
    assert gemini.calls == [FLASH, FLASH]  # one retry, then fall back
    assert stream.served_by == Target("groq", L70)
    assert [a.outcome for a in stream.attempts][:2] == ["timeout", "timeout"]


def test_llm_falls_back_on_429() -> None:
    gemini = FakeProvider("gemini", script={FLASH: [Fail(rate_limited()), Fail(rate_limited())]})
    groq = FakeProvider("groq", default=Ok(["hi"]))
    sleeps: list[float] = []
    stream = _client(gemini, groq, sleeps=sleeps).stream("strong", MESSAGES)
    assert collect(stream) == ["hi"]
    assert gemini.calls == [FLASH, FLASH]
    assert len(sleeps) == 1  # backoff between the two Gemini attempts only
    assert stream.served_by == Target("groq", L70)


def test_llm_retries_then_succeeds_on_same_target() -> None:
    gemini = FakeProvider("gemini", script={FLASH: [Fail(rate_limited()), Ok(["a", "b"])]})
    groq = FakeProvider("groq")
    stream = _client(gemini, groq).stream("strong", MESSAGES)
    assert collect(stream) == ["a", "b"]
    assert groq.calls == []
    assert stream.served_by == Target("gemini", FLASH)
    assert [a.outcome for a in stream.attempts] == ["HTTP 429", "served"]


def test_llm_non_retryable_error_falls_back_without_retry() -> None:
    gemini = FakeProvider("gemini", script={FLASH: [Fail(ProviderError("HTTP 400", status=400))]})
    groq = FakeProvider("groq", default=Ok(["x"]))
    sleeps: list[float] = []
    assert collect(_client(gemini, groq, sleeps=sleeps).stream("strong", MESSAGES)) == ["x"]
    assert gemini.calls == [FLASH] and sleeps == []


def test_llm_all_down_raises_all_providers_down() -> None:
    gemini = FakeProvider("gemini", default=Fail(rate_limited()))
    groq = FakeProvider("groq", default=Fail(ProviderError("HTTP 503", status=503)))
    with pytest.raises(AllProvidersDown) as info:
        collect(_client(gemini, groq).stream("strong", MESSAGES))
    tried = [(a.provider, a.model) for a in info.value.attempts]
    assert ("gemini", FLASH) in tried and ("gemini", FLASH_LITE) in tried
    assert ("groq", L70) in tried and ("groq", L8) in tried


def test_unavailable_provider_is_skipped() -> None:
    gemini = FakeProvider("gemini", available=False)
    groq = FakeProvider("groq", default=Ok(["g"]))
    stream = _client(gemini, groq).stream("strong", MESSAGES)
    assert collect(stream) == ["g"]
    assert gemini.calls == []
    assert stream.attempts[0].outcome == "not configured"


def test_empty_stream_falls_back() -> None:
    gemini = FakeProvider("gemini", script={FLASH: [Ok([])]})
    groq = FakeProvider("groq", default=Ok(["y"]))
    assert collect(_client(gemini, groq).stream("strong", MESSAGES)) == ["y"]


def test_no_fallback_after_tokens_yielded() -> None:
    boom = ProviderError("HTTP 503", status=503)
    gemini = FakeProvider("gemini", script={FLASH: [Partial(["Refunds", " are"], boom)]})
    groq = FakeProvider("groq", default=Ok(["DUPLICATE"]))
    stream = _client(gemini, groq).stream("strong", MESSAGES)
    got: list[str] = []

    async def run() -> None:
        async for t in stream:
            got.append(t)

    with pytest.raises(LLMStreamError):
        asyncio.run(run())
    assert got == ["Refunds", " are"]
    assert groq.calls == [] and gemini.calls == [FLASH]
    assert stream.served_by == Target("gemini", FLASH)


def test_mid_stream_idle_timeout_raises_without_fallback() -> None:
    class Stalls(FakeProvider):
        async def _run(self, b: Behaviour) -> AsyncIterator[str]:
            yield "first"
            await asyncio.sleep(10)
            yield "never"

    gemini = Stalls("gemini")
    groq = FakeProvider("groq")
    settings = _settings(llm_stream_idle_timeout_seconds=0.05)
    got: list[str] = []

    async def run() -> None:
        async for t in _client(gemini, groq, settings=settings).stream("strong", MESSAGES):
            got.append(t)

    with pytest.raises(LLMStreamError):
        asyncio.run(run())
    assert got == ["first"] and groq.calls == []


# -- retry-after --------------------------------------------------------------------


def test_retry_after_negative_is_clamped_to_zero() -> None:
    gemini = FakeProvider("gemini", script={FLASH: [Fail(rate_limited(-30.0)), Ok(["ok"])]})
    sleeps: list[float] = []
    collect(_client(gemini, FakeProvider("groq"), sleeps=sleeps).stream("strong", MESSAGES))
    assert sleeps == [0.0]


def test_retry_after_large_is_clamped_to_max() -> None:
    gemini = FakeProvider("gemini", script={FLASH: [Fail(rate_limited(3600.0)), Ok(["ok"])]})
    sleeps: list[float] = []
    settings = _settings(llm_max_retry_after_seconds=2.5)
    client = _client(gemini, FakeProvider("groq"), settings=settings, sleeps=sleeps)
    collect(client.stream("strong", MESSAGES))
    assert sleeps == [2.5]


# -- circuit breaker ----------------------------------------------------------------


def test_circuit_breaker_skips_open_provider_and_recovers_after_cooldown() -> None:
    clock = Clock()
    settings = _settings(llm_max_retries=0, llm_breaker_failure_threshold=1)
    gemini = FakeProvider("gemini", script={FLASH: [Fail(ProviderError("HTTP 503", status=503))]})
    groq = FakeProvider("groq", default=Ok(["g"]))
    client = _client(gemini, groq, settings=settings, clock=clock)

    collect(client.stream("strong", MESSAGES))
    assert gemini.calls == [FLASH]

    clock.now += 10  # still cooling down: gemini skipped
    second = client.stream("strong", MESSAGES)
    assert collect(second) == ["g"]
    assert gemini.calls == [FLASH]
    assert second.attempts[0].outcome == "circuit open"

    clock.now += 25  # past the 30 s cool-down: gemini tried again
    third = client.stream("strong", MESSAGES)
    assert collect(third) == ["ok"]
    assert gemini.calls == [FLASH, FLASH]
    assert third.served_by == Target("gemini", FLASH)


def test_circuit_breaker_needs_repeated_failures() -> None:
    clock = Clock()
    settings = _settings(llm_max_retries=0, llm_breaker_failure_threshold=2)
    err = Fail(ProviderError("HTTP 503", status=503))
    gemini = FakeProvider("gemini", script={FLASH: [err, err]})
    client = _client(gemini, FakeProvider("groq"), settings=settings, clock=clock)
    collect(client.stream("strong", MESSAGES))
    collect(client.stream("strong", MESSAGES))  # 1 failure so far: not open yet
    assert gemini.calls == [FLASH, FLASH]
    collect(client.stream("strong", MESSAGES))  # 2 failures: open
    assert gemini.calls == [FLASH, FLASH]


def test_circuit_breaker_auth_failure_longer_cooldown() -> None:
    clock = Clock()
    settings = _settings(llm_max_retries=0, llm_breaker_failure_threshold=5)
    gemini = FakeProvider("gemini", script={FLASH: [Fail(ProviderError("HTTP 401", status=401))]})
    client = _client(gemini, FakeProvider("groq"), settings=settings, clock=clock)
    collect(client.stream("strong", MESSAGES))
    clock.now += 300  # past the normal cool-down, inside the auth cool-down
    collect(client.stream("strong", MESSAGES))
    assert gemini.calls == [FLASH]
    clock.now += 301
    collect(client.stream("strong", MESSAGES))
    assert gemini.calls == [FLASH, FLASH]


# -- chaos --------------------------------------------------------------------------


def test_chaos_rate_one_fails_every_call() -> None:
    gemini, groq = FakeProvider("gemini"), FakeProvider("groq")
    client = _client(gemini, groq, settings=_settings(chaos_llm_fail_rate=1.0))
    with pytest.raises(AllProvidersDown) as info:
        collect(client.stream("weak", MESSAGES))
    assert gemini.calls == [] and groq.calls == []  # injected before the real call
    assert all("chaos" in a.outcome for a in info.value.attempts)


def test_chaos_rate_partial_uses_rng() -> None:
    rolls = iter([0.1, 0.9])  # first attempt injected (0.1 < 0.5), retry passes
    gemini, groq = FakeProvider("gemini"), FakeProvider("groq", default=Ok(["r"]))
    client = _client(
        gemini, groq, settings=_settings(chaos_llm_fail_rate=0.5), rng=lambda: next(rolls)
    )
    stream = client.stream("weak", MESSAGES)
    assert collect(stream) == ["r"]
    assert groq.calls == [L8]
    assert stream.attempts[0].outcome.startswith("chaos")


def test_llm_chaos_rate_forces_failures_and_fallback() -> None:
    """Chaos failures behave like provider outages (retry, fallback, breaker) but are
    labelled ``kind="chaos"`` in llm_errors_total so real-provider alerts stay clean."""
    from app import metrics

    def errors(provider: str, kind: str) -> float:
        reg = metrics.get_metrics().registry
        return reg.get_sample_value("llm_errors_total", {"provider": provider, "kind": kind}) or 0

    def fallbacks() -> float:
        reg = metrics.get_metrics().registry
        return reg.get_sample_value("llm_fallbacks_total", {"tier": "weak"}) or 0

    # rate 0.5 with scripted rolls: both groq attempts (try + retry) injected, gemini passes
    rolls = iter([0.1, 0.2, 0.9])
    gemini, groq = FakeProvider("gemini", default=Ok(["fb"])), FakeProvider("groq")
    clock = Clock()
    settings = _settings(chaos_llm_fail_rate=0.5, llm_breaker_failure_threshold=1)
    client = _client(gemini, groq, settings=settings, clock=clock, rng=lambda: next(rolls))
    before_chaos, before_fb = errors("groq", "chaos"), fallbacks()
    before_server = errors("groq", "server_error")

    stream = client.stream("weak", MESSAGES)
    assert collect(stream) == ["fb"]
    assert groq.calls == []  # injected before the provider is reached
    assert stream.served_by == Target("gemini", FLASH_LITE)
    assert [a.outcome.startswith("chaos") for a in stream.attempts] == [True, True, False]
    assert errors("groq", "chaos") - before_chaos == 2
    assert errors("groq", "server_error") == before_server  # not mislabelled as real 5xx
    assert fallbacks() - before_fb == 1
    assert client.circuit_states()["groq"] is True  # counts toward the breaker

    # rate 1.0 is deterministic: every attempt fails without consulting the rng
    def never() -> float:
        raise AssertionError("rng must not decide when the rate is 1")

    always = _client(
        FakeProvider("gemini"),
        FakeProvider("groq"),
        settings=_settings(chaos_llm_fail_rate=1.0),
        rng=never,
    )
    with pytest.raises(AllProvidersDown):
        collect(always.stream("weak", MESSAGES))


def test_chaos_rate_zero_never_injects() -> None:
    def rng() -> float:
        raise AssertionError("rng must not be consulted when the rate is 0")

    gemini, groq = FakeProvider("gemini"), FakeProvider("groq", default=Ok(["r"]))
    assert collect(_client(gemini, groq, rng=rng).stream("weak", MESSAGES)) == ["r"]


# -- real providers over MockTransport ----------------------------------------------


def _sse_response(name: str) -> httpx.Response:
    return httpx.Response(
        200,
        content=(FIXTURES / name).read_bytes(),
        headers={"content-type": "text/event-stream"},
    )


async def _provider_tokens(provider: Any, model: str) -> list[str]:
    # providers also yield Finish markers; the client consumes those, callers never see them
    return [t async for t in provider.stream(model, MESSAGES) if isinstance(t, str)]


def test_gemini_sse_parsing_from_fixture() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _sse_response("gemini_stream.sse")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = GeminiProvider(api_key=GEMINI_KEY, client=client)
    tokens = asyncio.run(_provider_tokens(provider, FLASH))
    assert "".join(tokens) == "Refunds are allowed within 30 days [1]."
    req = seen[0]
    assert req.url.path.endswith(f"/models/{FLASH}:streamGenerateContent")
    assert req.url.params["alt"] == "sse"
    assert GEMINI_KEY not in str(req.url)
    assert req.headers["x-goog-api-key"] == GEMINI_KEY
    body = json.loads(req.content)
    assert body["systemInstruction"]["parts"][0]["text"] == "Answer from the context."
    assert body["contents"] == [{"role": "user", "parts": [{"text": "What is the refund policy?"}]}]


def test_groq_sse_parsing_from_fixture() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return _sse_response("groq_stream.sse")

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = GroqProvider(api_key=GROQ_KEY, client=client)
    tokens = asyncio.run(_provider_tokens(provider, L8))
    assert tokens == ["Refunds are", " allowed within 30 days [1]."]
    req = seen[0]
    assert req.url.path.endswith("/chat/completions")
    assert GROQ_KEY not in str(req.url)
    assert req.headers["authorization"] == f"Bearer {GROQ_KEY}"
    body = json.loads(req.content)
    assert body["model"] == L8 and body["stream"] is True
    assert body["messages"] == MESSAGES


@pytest.mark.parametrize("cls,key", [(GeminiProvider, GEMINI_KEY), (GroqProvider, GROQ_KEY)])
def test_api_key_never_in_exception_text(cls: Any, key: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        # A hostile/odd error body that echoes the key back.
        return httpx.Response(401, json={"error": {"message": f"invalid key {key}"}})

    provider = cls(api_key=key, client=httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    with pytest.raises(ProviderError) as info:
        asyncio.run(_provider_tokens(provider, "m"))
    assert info.value.status == 401
    assert key not in str(info.value) and key not in repr(info.value)

    # ...and not in the AllProvidersDown raised by the client either.
    client = LLMClient(
        {"gemini": provider, "groq": provider}, settings=_settings(llm_max_retries=0)
    )
    with pytest.raises(AllProvidersDown) as down:
        collect(client.stream("weak", MESSAGES))
    assert key not in str(down.value) and key not in repr(down.value.attempts)


def test_transport_error_message_has_no_key() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError(f"boom {request.url}", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    provider = GroqProvider(api_key=GROQ_KEY, client=client)
    with pytest.raises(ProviderError) as info:
        asyncio.run(_provider_tokens(provider, L8))
    assert info.value.retryable
    assert GROQ_KEY not in str(info.value)


def test_provider_reads_retry_after_header() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "7"}, json={"error": {}})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    with pytest.raises(ProviderError) as info:
        asyncio.run(_provider_tokens(GroqProvider(api_key=GROQ_KEY, client=client), L8))
    assert info.value.status == 429 and info.value.retry_after == 7.0 and info.value.retryable


def test_provider_without_key_is_unavailable() -> None:
    assert not GeminiProvider(api_key="").available
    assert GroqProvider(api_key="k").available


def test_stream_is_an_async_iterator() -> None:
    stream = _client(FakeProvider("gemini"), FakeProvider("groq")).stream("weak", MESSAGES)
    assert isinstance(stream, LLMStream)
    assert stream.served_by is None  # nothing served until iterated


# -- cost ---------------------------------------------------------------------------


def test_cost_estimate_nonnegative() -> None:
    for model in [FLASH, FLASH_LITE, L70, L8, "unknown-model", ""]:
        for tin, tout in [(0, 0), (1000, 500), (-5, -5)]:
            assert cost.estimate(model, tin, tout) >= 0.0
    assert cost.estimate(FLASH, 1_000_000, 0) > 0.0
    assert cost.estimate(L8, 1000, 1000) < cost.estimate(FLASH, 1000, 1000)
    assert cost.estimate("unknown-model", 1000, 1000) == 0.0
    assert cost.estimate("unknown-model", 1_000_000, 0, default_per_million=1.0) == 1.0
    assert cost.estimate("unknown-model", 10, 10, default_per_million=-3.0) == 0.0
    assert cost.estimate(f"models/{FLASH}", 1000, 0) == cost.estimate(FLASH, 1000, 0)


def test_cost_token_helpers() -> None:
    assert cost.count_tokens("") == 0
    assert cost.count_tokens("hello world") > 0
    assert cost.count_message_tokens(MESSAGES) >= sum(
        cost.count_tokens(m["content"]) for m in MESSAGES
    )


# -- review fixes -------------------------------------------------------------------


def test_caller_errors_do_not_open_breaker() -> None:
    settings = _settings(llm_max_retries=0, llm_breaker_failure_threshold=2)
    bad = Fail(ProviderError("HTTP 400", status=400))
    gemini = FakeProvider("gemini", script={FLASH: [bad, bad]})
    client = _client(gemini, FakeProvider("groq"), settings=settings)
    for _ in range(3):
        collect(client.stream("strong", MESSAGES))
    assert gemini.calls == [FLASH, FLASH, FLASH]  # two 400s: still closed


def test_provider_errors_open_breaker() -> None:
    settings = _settings(llm_max_retries=0, llm_breaker_failure_threshold=2)
    down = Fail(ProviderError("HTTP 503", status=503))
    gemini = FakeProvider("gemini", script={FLASH: [down, down]})
    client = _client(gemini, FakeProvider("groq"), settings=settings)
    for _ in range(3):
        collect(client.stream("strong", MESSAGES))
    assert gemini.calls == [FLASH, FLASH]  # two 503s: open


@pytest.mark.parametrize(
    "err",
    [
        ProviderError("gemini blocked the prompt (SAFETY)", retryable=False),
        ProviderError("gemini sent a malformed stream event", retryable=False),
        ProviderError("HTTP 404", status=404),
        ProviderError("HTTP 422", status=422),
    ],
)
def test_caller_error_kinds_are_not_health_failures(err: ProviderError) -> None:
    assert not err.health
    assert ProviderError("HTTP 429", status=429).health
    assert ProviderError("HTTP 401", status=401).health
    assert ProviderError("timed out").health


def test_total_deadline_stops_the_chain() -> None:
    clock = Clock()

    class Slow(FakeProvider):
        def stream(self, model: str, messages: list[dict[str, str]]) -> AsyncIterator[str]:
            clock.now += 50  # each attempt takes 50 s on the injected clock
            return super().stream(model, messages)

    gemini = Slow("gemini", default=Fail(ProviderError("HTTP 503", status=503)))
    groq = FakeProvider("groq")
    settings = _settings(llm_total_timeout_seconds=45.0)
    with pytest.raises(AllProvidersDown) as info:
        collect(_client(gemini, groq, settings=settings, clock=clock).stream("strong", MESSAGES))
    assert gemini.calls == [FLASH]  # neither the retry nor later targets were tried
    assert groq.calls == []
    assert info.value.attempts[-1] == Attempt("gemini", FLASH, "deadline exceeded")


def test_total_deadline_default() -> None:
    assert Settings().llm_total_timeout_seconds == 45.0


@pytest.mark.parametrize(
    "cls,fixture,model,text,reason,truncated",
    [
        (GeminiProvider, "gemini_stream.sse", FLASH, "Refunds are allowed within 30 days [1].",
         "STOP", False),
        (GeminiProvider, "gemini_truncated.sse", FLASH, "Refunds are allowed within",
         "MAX_TOKENS", True),
        (GroqProvider, "groq_stream.sse", L8, "Refunds are allowed within 30 days [1].",
         "stop", False),
        (GroqProvider, "groq_truncated.sse", L8, "Refunds are allowed within", "length", True),
    ],
)  # fmt: skip
def test_finish_reason_recorded(
    cls: Any, fixture: str, model: str, text: str, reason: str, truncated: bool
) -> None:
    transport = httpx.MockTransport(lambda request: _sse_response(fixture))
    provider = cls(api_key="k", client=httpx.AsyncClient(transport=transport))
    client = LLMClient(
        {provider.name: provider},
        settings=_settings(),
        chains={"weak": [Target(provider.name, model)]},
    )
    stream = client.stream("weak", MESSAGES)
    tokens = collect(stream)
    assert all(isinstance(t, str) for t in tokens)
    assert "".join(tokens) == text
    assert stream.finish_reason == reason
    assert stream.truncated is truncated


def test_truncated_false_without_finish_reason() -> None:
    stream = _client(FakeProvider("gemini"), FakeProvider("groq")).stream("weak", MESSAGES)
    assert collect(stream) == ["ok"]
    assert stream.finish_reason is None and stream.truncated is False


def test_max_output_tokens_in_request_bodies() -> None:
    bodies: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        name = "gemini" if "GenerateContent" in request.url.path else "groq"
        bodies[name] = json.loads(request.content)
        return _sse_response(f"{name}_stream.sse")

    def http() -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(handler))

    gemini = GeminiProvider(api_key="k", client=http(), max_output_tokens=256)
    groq = GroqProvider(api_key="k", client=http(), max_output_tokens=256)
    asyncio.run(_provider_tokens(gemini, FLASH))
    asyncio.run(_provider_tokens(groq, L8))
    assert bodies["gemini"]["generationConfig"] == {"maxOutputTokens": 256}
    assert bodies["groq"]["max_tokens"] == 256
    assert Settings().llm_max_output_tokens == 1024


def test_cost_unknown_model_warns_once(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="app.cost"):
        cost.estimate("mystery-model-x1", 10, 10)
        cost.estimate("mystery-model-x1", 20, 20)
        cost.estimate(FLASH, 10, 10)
    assert [r.getMessage().count("mystery-model-x1") for r in caplog.records] == [1]
