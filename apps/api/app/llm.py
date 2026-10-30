"""Streaming LLM client with retries, tier fallback chains and per-provider circuit breakers.

Transport: plain httpx (already a dependency) against each provider's REST API, behind a
small ``Provider`` protocol so tests inject fakes and never touch the network:

* ``GeminiProvider``: ``models/{model}:streamGenerateContent?alt=sse`` (key in the
  ``x-goog-api-key`` header).
* ``GroqProvider``: OpenAI-compatible ``/chat/completions`` with ``stream: true`` (key in
  the ``Authorization`` header).

LiteLLM was considered and rejected: it pulls a large dependency tree (openai SDK,
tokenizers, aiohttp, jinja2, ...) into a free-tier container for two providers we can
reach with ~100 lines of httpx, and its own retry/fallback layer would hide the exact
semantics this module needs (no retry after the first token, per-call reporting of the
serving model, injectable clock for the breaker).

``LLMClient.stream(tier, messages)`` returns an ``LLMStream`` (an ``AsyncIterator[str]``
of text deltas). Per call it walks the tier's chain:

* strong: Gemini Flash -> Groq Llama 70B -> the weak chain
* weak:   Groq Llama 8B -> Gemini Flash-Lite

For each target: skip if the provider has no API key or its circuit breaker is open;
otherwise call it with a time-to-first-token timeout (includes connect). 429, 5xx,
timeouts and transport errors are retried up to ``LLM_MAX_RETRIES`` times with backoff
(``Retry-After`` honoured, clamped to ``[0, LLM_MAX_RETRY_AFTER_SECONDS]``); other errors
move straight to the next target. When every target fails, ``AllProvidersDown`` is raised.

Once the first token has been yielded the target is committed: a later failure (error
event, transport error, gap longer than ``LLM_STREAM_IDLE_TIMEOUT_SECONDS``) raises
``LLMStreamError`` instead of retrying or falling back, so the caller never sees
duplicated text.

Circuit breaker (per provider, shared across calls): after
``LLM_BREAKER_FAILURE_THRESHOLD`` consecutive failed targets the provider is skipped for
``LLM_BREAKER_COOLDOWN_SECONDS``; a 401/403 opens it at once for
``LLM_BREAKER_AUTH_COOLDOWN_SECONDS``. After the cool-down one failure re-opens it, one
success closes it.

Which target served the call, and every attempt made, are on the returned stream
(``served_by``, ``attempts``) -- per call, not shared state.

Chaos: ``CHAOS_LLM_FAIL_RATE`` (0..1) fails that fraction of attempts with a synthetic
retryable 503 before the provider is called (fault-injection tests).

Secrets: API keys only travel in request headers. They are never put in URLs, logs or
exception text; provider error bodies are truncated and scrubbed of the key.
"""

import asyncio
import contextlib
import json
import logging
import random
import time
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Protocol

import httpx

from app.config import Settings, get_settings

log = logging.getLogger(__name__)

Message = dict[str, str]
RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504}
AUTH_STATUS = {401, 403}
GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"
GROQ_BASE_URL = "https://api.groq.com/openai/v1"
ERROR_DETAIL_CHARS = 200


# -- errors / records -----------------------------------------------------------------


class ProviderError(RuntimeError):
    """One provider call failed. Messages never include API keys."""

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        retry_after: float | None = None,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        # transport-level failures (no status) are transient by default
        self.retryable = (
            retryable if retryable is not None else status is None or status in RETRYABLE_STATUS
        )


class LLMStreamError(RuntimeError):
    """The serving provider failed after tokens were already yielded (no fallback)."""


@dataclass(frozen=True)
class Target:
    provider: str
    model: str


@dataclass(frozen=True)
class Attempt:
    provider: str
    model: str
    outcome: str


class AllProvidersDown(RuntimeError):
    """Every target in the tier's fallback chain failed or was skipped."""

    def __init__(self, tier: str, attempts: list[Attempt]) -> None:
        summary = "; ".join(f"{a.provider}/{a.model}: {a.outcome}" for a in attempts)
        super().__init__(f"all LLM providers failed for tier {tier!r} ({summary or 'no targets'})")
        self.tier = tier
        self.attempts = attempts


# -- providers ------------------------------------------------------------------------


class Provider(Protocol):
    name: str

    @property
    def available(self) -> bool: ...

    def stream(self, model: str, messages: list[Message]) -> AsyncIterator[str]: ...


async def iter_sse_data(lines: AsyncIterator[str]) -> AsyncIterator[str]:
    """Yield the ``data`` payload of each Server-Sent Event (multi-line data joined)."""
    buf: list[str] = []
    async for raw in lines:
        line = raw.rstrip("\r")
        if not line:
            if buf:
                yield "\n".join(buf)
                buf = []
            continue
        if line.startswith(":"):
            continue
        field, _, value = line.partition(":")
        if field == "data":
            buf.append(value.removeprefix(" "))
    if buf:
        yield "\n".join(buf)


def _redact(text: str, secret: str) -> str:
    return text.replace(secret, "[redacted]") if secret else text


def _load_event(provider: str, data: str) -> dict[str, Any]:
    try:
        obj = json.loads(data)
    except ValueError:
        raise ProviderError(f"{provider} sent a malformed stream event", retryable=False) from None
    if not isinstance(obj, dict):
        raise ProviderError(f"{provider} sent an unexpected stream event", retryable=False)
    return obj


def _event_error(provider: str, obj: dict[str, Any]) -> ProviderError | None:
    err = obj.get("error")
    if err is None:
        return None
    code = err.get("code") if isinstance(err, dict) else None
    status = code if isinstance(code, int) else None
    return ProviderError(f"{provider} stream error event (code {code})", status=status)


def parse_gemini_event(data: str) -> str:
    """Text delta from one Gemini ``GenerateContentResponse`` SSE payload."""
    obj = _load_event("gemini", data)
    if (err := _event_error("gemini", obj)) is not None:
        raise err
    block = (obj.get("promptFeedback") or {}).get("blockReason")
    if block:
        raise ProviderError(f"gemini blocked the prompt ({block})", retryable=False)
    try:
        parts = obj["candidates"][0]["content"]["parts"]
    except (KeyError, IndexError, TypeError):
        return ""  # e.g. a final usage-only chunk
    return "".join(
        str(p.get("text", "")) for p in parts if isinstance(p, dict) and not p.get("thought")
    )


def parse_openai_event(data: str) -> str | None:
    """Text delta from one OpenAI-style chunk; ``None`` on the ``[DONE]`` sentinel."""
    if data.strip() == "[DONE]":
        return None
    obj = _load_event("groq", data)
    if (err := _event_error("groq", obj)) is not None:
        raise err
    try:
        content = obj["choices"][0]["delta"].get("content")
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""
    return str(content) if content else ""


class _HTTPProvider:
    name = "http"
    default_base_url = ""

    def __init__(
        self,
        api_key: str,
        *,
        base_url: str | None = None,
        connect_timeout: float = 5.0,
        read_timeout: float = 30.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._api_key = api_key
        self._base_url = (base_url or self.default_base_url).rstrip("/")
        self._timeout = httpx.Timeout(read_timeout, connect=connect_timeout)
        self._client = client

    @property
    def available(self) -> bool:
        return bool(self._api_key)

    def _http(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self._timeout)
        return self._client

    async def _sse(
        self,
        url: str,
        body: dict[str, Any],
        headers: dict[str, str],
        params: dict[str, str] | None = None,
    ) -> AsyncGenerator[str, None]:
        try:
            async with self._http().stream(
                "POST", url, json=body, headers=headers, params=params, timeout=self._timeout
            ) as resp:
                if resp.status_code >= 400:
                    await resp.aread()
                    raise self._http_error(resp)
                async for data in iter_sse_data(resp.aiter_lines()):
                    yield data
        except httpx.TimeoutException:
            raise ProviderError(f"{self.name} request timed out") from None
        except httpx.HTTPError as exc:
            # type only: httpx messages can embed the request URL
            raise ProviderError(f"{self.name} transport error: {type(exc).__name__}") from None

    def _http_error(self, resp: httpx.Response) -> ProviderError:
        retry_after: float | None = None
        with contextlib.suppress(ValueError):  # absent or an HTTP-date: use our backoff
            retry_after = float(resp.headers.get("Retry-After", ""))
        try:
            detail = str(resp.json()["error"]["message"])
        except Exception:
            detail = resp.text
        detail = _redact(detail[:ERROR_DETAIL_CHARS], self._api_key).strip()
        message = f"{self.name} HTTP {resp.status_code}" + (f": {detail}" if detail else "")
        return ProviderError(message, status=resp.status_code, retry_after=retry_after)


class GeminiProvider(_HTTPProvider):
    name = "gemini"
    default_base_url = GEMINI_BASE_URL

    async def stream(self, model: str, messages: list[Message]) -> AsyncIterator[str]:
        model = model.removeprefix("models/")
        url = f"{self._base_url}/models/{model}:streamGenerateContent"
        headers = {"x-goog-api-key": self._api_key}
        events = self._sse(url, gemini_body(messages), headers, params={"alt": "sse"})
        async with contextlib.aclosing(events):
            async for data in events:
                text = parse_gemini_event(data)
                if text:
                    yield text


def gemini_body(messages: list[Message]) -> dict[str, Any]:
    """OpenAI-style messages -> Gemini ``contents`` (+ ``systemInstruction``)."""
    system = [m["content"] for m in messages if m.get("role") == "system"]
    contents = [
        {
            "role": "model" if m.get("role") == "assistant" else "user",
            "parts": [{"text": m.get("content", "")}],
        }
        for m in messages
        if m.get("role") != "system"
    ]
    body: dict[str, Any] = {"contents": contents}
    if system:
        body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system)}]}
    return body


class GroqProvider(_HTTPProvider):
    name = "groq"
    default_base_url = GROQ_BASE_URL

    async def stream(self, model: str, messages: list[Message]) -> AsyncIterator[str]:
        url = f"{self._base_url}/chat/completions"
        headers = {"Authorization": f"Bearer {self._api_key}"}
        body = {"model": model, "messages": messages, "stream": True}
        events = self._sse(url, body, headers)
        async with contextlib.aclosing(events):
            async for data in events:
                text = parse_openai_event(data)
                if text is None:
                    return
                if text:
                    yield text


# -- circuit breaker ------------------------------------------------------------------


class CircuitBreaker:
    def __init__(
        self,
        threshold: int,
        cooldown: float,
        auth_cooldown: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._threshold = max(1, threshold)
        self._cooldown = cooldown
        self._auth_cooldown = auth_cooldown
        self._clock = clock
        self._failures = 0
        self._open_until = 0.0

    def allow(self) -> bool:
        return self._clock() >= self._open_until

    def record_success(self) -> None:
        self._failures = 0
        self._open_until = 0.0

    def record_failure(self, status: int | None) -> None:
        self._failures += 1
        now = self._clock()
        if status in AUTH_STATUS:
            self._open_until = now + self._auth_cooldown
        elif self._failures >= self._threshold:
            self._open_until = now + self._cooldown


# -- client ---------------------------------------------------------------------------


def build_chains(settings: Settings) -> dict[str, list[Target]]:
    weak = [
        Target("groq", settings.groq_weak_model),
        Target("gemini", settings.gemini_weak_model),
    ]
    strong = [
        Target("gemini", settings.gemini_strong_model),
        Target("groq", settings.groq_strong_model),
        *weak,
    ]
    return {"strong": strong, "weak": weak}


class LLMStream(AsyncIterator[str]):
    """Text deltas of one call, plus which target served it and every attempt made."""

    def __init__(self, tier: str, run: Callable[["LLMStream"], AsyncGenerator[str, None]]) -> None:
        self.tier = tier
        self.served_by: Target | None = None
        self.attempts: list[Attempt] = []
        self._gen = run(self)

    def __aiter__(self) -> "LLMStream":
        return self

    async def __anext__(self) -> str:
        return await self._gen.__anext__()

    async def aclose(self) -> None:
        await self._gen.aclose()


async def _aclose(it: AsyncIterator[str]) -> None:
    close = getattr(it, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except Exception:  # cleanup only
        log.debug("closing provider stream failed", exc_info=True)


class LLMClient:
    def __init__(
        self,
        providers: Mapping[str, Provider],
        *,
        settings: Settings | None = None,
        chains: Mapping[str, Sequence[Target]] | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
        rng: Callable[[], float] = random.random,
    ) -> None:
        s = settings or get_settings()
        self._providers = dict(providers)
        self._chains = {k: list(v) for k, v in (chains or build_chains(s)).items()}
        self._first_token_timeout = s.llm_first_token_timeout_seconds
        self._idle_timeout = s.llm_stream_idle_timeout_seconds
        self._max_retries = max(0, s.llm_max_retries)
        self._backoff = max(0.0, s.llm_backoff_base_seconds)
        self._max_retry_after = max(0.0, s.llm_max_retry_after_seconds)
        self._chaos_rate = min(1.0, max(0.0, s.chaos_llm_fail_rate))
        self._sleep = sleep
        self._rng = rng
        self._breakers = {
            name: CircuitBreaker(
                s.llm_breaker_failure_threshold,
                s.llm_breaker_cooldown_seconds,
                s.llm_breaker_auth_cooldown_seconds,
                clock,
            )
            for name in self._providers
        }

    def stream(self, tier: str, messages: list[Message]) -> LLMStream:
        chain = self._chains.get(tier)
        if chain is None:
            raise ValueError(f"unknown tier {tier!r}; expected one of {sorted(self._chains)}")
        return LLMStream(tier, lambda out: self._run(out, chain, list(messages)))

    async def _run(
        self, out: LLMStream, chain: list[Target], messages: list[Message]
    ) -> AsyncGenerator[str, None]:
        for target in chain:
            provider = self._providers.get(target.provider)
            if provider is None or not provider.available:
                out.attempts.append(Attempt(target.provider, target.model, "not configured"))
                continue
            breaker = self._breakers[target.provider]
            if not breaker.allow():
                out.attempts.append(Attempt(target.provider, target.model, "circuit open"))
                continue
            opened = await self._open(target, provider, messages, out)
            if isinstance(opened, ProviderError):
                breaker.record_failure(opened.status)
                continue
            it, first = opened
            out.served_by = target
            log.info("llm %s served by %s/%s", out.tier, target.provider, target.model)
            try:
                yield first
                while True:
                    try:
                        token = await asyncio.wait_for(it.__anext__(), self._idle_timeout)
                    except StopAsyncIteration:
                        break
                    except Exception as exc:
                        err = _as_provider_error(exc, "stream stalled")
                        breaker.record_failure(err.status)
                        out.attempts.append(
                            Attempt(target.provider, target.model, f"interrupted: {err}")
                        )
                        log.warning(
                            "llm %s/%s failed mid-stream: %s", target.provider, target.model, err
                        )
                        raise LLMStreamError(
                            f"{target.provider}/{target.model} stream interrupted: {err}"
                        ) from None
                    yield token
            finally:
                await _aclose(it)
            breaker.record_success()
            return
        raise AllProvidersDown(out.tier, out.attempts)

    async def _open(
        self, target: Target, provider: Provider, messages: list[Message], out: LLMStream
    ) -> tuple[AsyncIterator[str], str] | ProviderError:
        """Start the call and wait for its first token, with retries; else the last error."""
        err = ProviderError("not attempted")
        for attempt in range(self._max_retries + 1):
            it: AsyncIterator[str] | None = None
            try:
                if self._chaos_rate > 0 and self._rng() < self._chaos_rate:
                    raise ProviderError("chaos: injected failure", status=503)
                it = provider.stream(target.model, messages)
                first = await asyncio.wait_for(it.__anext__(), self._first_token_timeout)
            except StopAsyncIteration:
                err = ProviderError("empty response", retryable=False)
            except Exception as exc:
                err = _as_provider_error(exc, "timeout")
            else:
                return it, first
            if it is not None:
                await _aclose(it)
            out.attempts.append(Attempt(target.provider, target.model, str(err)))
            log.warning(
                "llm %s/%s attempt %d failed: %s", target.provider, target.model, attempt + 1, err
            )
            if not err.retryable or attempt >= self._max_retries:
                break
            await self._sleep(self._delay(attempt, err.retry_after))
        return err

    def _delay(self, attempt: int, retry_after: float | None) -> float:
        if retry_after is not None:
            return min(max(0.0, retry_after), self._max_retry_after)
        exp: float = self._backoff * 2**attempt
        return min(exp, self._max_retry_after) * random.uniform(0.5, 1.0)


def _as_provider_error(exc: Exception, timeout_message: str) -> ProviderError:
    if isinstance(exc, ProviderError):
        return exc
    if isinstance(exc, TimeoutError):
        return ProviderError(timeout_message)
    # type only: arbitrary exception text could carry request details
    return ProviderError(f"unexpected {type(exc).__name__}", retryable=False)


@lru_cache(maxsize=1)
def get_llm_client() -> LLMClient:
    s = get_settings()
    connect, read = s.llm_connect_timeout_seconds, s.llm_stream_idle_timeout_seconds
    return LLMClient(
        {
            "gemini": GeminiProvider(
                s.gemini_api_key,
                base_url=s.gemini_base_url,
                connect_timeout=connect,
                read_timeout=read,
            ),
            "groq": GroqProvider(
                s.groq_api_key, base_url=s.groq_base_url, connect_timeout=connect, read_timeout=read
            ),
        },
        settings=s,
    )
