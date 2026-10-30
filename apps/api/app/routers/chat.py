"""Chat: ``POST /chat/stream`` (Server-Sent Events) and chat session history.

Event stream (``event: <name>`` + one ``data: <json>`` line + blank line):

* ``route {tier, model}`` -> ``token {text}``* -> ``citations [...]`` -> ``done {message_id,
  session_id[, truncated]}``; ``error {code}`` replaces the remainder on failure. Codes are
  stable and never carry provider text: ``retrieval_failed``, ``llm_stream_interrupted``,
  ``internal_error``. (``llm_unavailable`` is not emitted: when every provider is down the
  answer degrades to a retrieval-only one, see below.)
* While waiting for the model, a ``: keep-alive`` comment is sent every
  ``HEARTBEAT_SECONDS`` so proxies keep the connection open.

Sessions belong to a workspace and a subject (``Principal.subject``: "owner" or a demo
visitor's random id); another subject's session is a 404 like a missing one.

Flow: the user message is committed (new or own session) before the response
starts. Retrieval (incl. the history-aware query rewrite) and routing are blocking and run
in the threadpool; DB work too. Then:

* no hits -> a fixed "no sources" answer, without calling the router or an LLM;
* all providers down before the first token -> a sources-only answer listing the top
  passages, ``route {tier: "none", model: "retrieval-only"}``;
* failure after tokens were streamed -> ``error {code: "llm_stream_interrupted"}``; the
  streamed text is saved with status ``incomplete``;
* client disconnect -> the LLM stream is closed and the partial answer is saved as
  ``incomplete``;
* model stopped early (length/safety) -> message status ``truncated`` and
  ``done.truncated = true``.

Every saved assistant answer gets a ``RouteLog`` (tier, router score, the model that
actually served, latency from request start, estimated tokens and cost).

Metrics (``app.metrics``) come from the same seams as the spans: stage durations,
``route_decisions_total``, ``chat_ttft_seconds`` (request start to the first model token),
``rag_degraded_total`` (sources-only answers; ``retrieval_failed`` streams) and token/cost
counters (the ``RouteLog`` estimates).

Tracing (``app.telemetry``): inside the request's server span, ``rag.retrieve`` (with the
retriever's ``rag.rewrite`` and ``rag.rerank`` children), ``rag.route`` and
``rag.generate``. ``rag.generate`` spans several SSE frames, so it is never made the
current span across a ``yield`` (an async generator's frames can resume in another
context, and a context token must be detached where it was attached); it is started
detached, made current only around creating each provider read (so httpx spans are its
children), and ended exactly once: when the stream ends, fails (error status) or the
client disconnects (``rag.outcome = client_disconnected``). Attributes are counts, sizes,
tier, model and flags, never question or document text.
"""

import asyncio
import contextlib
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncGenerator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, Protocol

import anyio
from anyio import from_thread
from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.concurrency import run_in_threadpool
from opentelemetry import context as otel_context
from opentelemetry import trace
from opentelemetry.trace import Span
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.responses import StreamingResponse
from starlette.types import Send

from app import answering, cost, db, llm, metrics, routing
from app.db import get_db
from app.deps import Principal, get_principal
from app.llm import AllProvidersDown, LLMClient, LLMStream, LLMStreamError
from app.models import ChatSession, Message, MessageStatus, RouteLog
from app.ratelimit import limit_chat
from app.retrieval import Retriever
from app.routing import Router
from app.telemetry import mark_error, stage_span, tracer
from app.vectorstore import Hit

log = logging.getLogger(__name__)
router = APIRouter(prefix="/chat", tags=["chat"])

MAX_MESSAGE_CHARS = 4000
HISTORY_FETCH = 20  # newest messages loaded before trimming (answering.trim_history)
HEARTBEAT_SECONDS = 15.0
REWRITE_TIMEOUT_SECONDS = 4.0
SESSION_LIST_LIMIT = 50
TITLE_CHARS = 80
CANNED_WORDS_PER_TOKEN = 8
HEARTBEAT = ": keep-alive\n\n"
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


# -- dependencies ---------------------------------------------------------------------


class RetrieverLike(Protocol):
    def retrieve(self, query: str, history: list[Message], workspace: str) -> list[Hit]: ...


class LLMQueryRewriter:
    """Sync ``Rewriter`` for ``Retriever`` backed by the async LLM client (weak tier).

    ``Retriever.retrieve`` runs in a threadpool worker; this bridges back to the API's
    event loop with ``anyio.from_thread.run`` so the singleton ``LLMClient`` (whose httpx
    clients belong to that loop) is used on its own loop. Bounded by ``timeout``; any
    failure raises, and ``Retriever`` then searches with the original query. Called from
    a thread anyio did not start (e.g. a Celery worker) it raises ``RuntimeError``, with
    the same fallback.
    """

    def __init__(self, client: LLMClient, timeout: float = REWRITE_TIMEOUT_SECONDS) -> None:
        self._client = client
        self._timeout = timeout

    def __call__(self, query: str, history: list[Message]) -> str:
        return from_thread.run(self._rewrite, query, history)

    async def _rewrite(self, query: str, history: list[Message]) -> str:
        stream = self._client.stream("weak", answering.build_rewrite_prompt(query, history))
        parts: list[str] = []
        try:
            with anyio.fail_after(self._timeout):
                async for token in stream:
                    parts.append(token)
                    text = "".join(parts).strip()
                    if "\n" in text or len(text) > answering.REWRITE_MAX_CHARS:
                        break  # the query is the first line; stop paying for the rest
        finally:
            await stream.aclose()
        return answering.clean_rewrite("".join(parts))


def get_chat_llm() -> LLMClient:
    return llm.get_llm_client()


def get_chat_router() -> Router:
    return routing.get_router()


def get_retriever(client: Annotated[LLMClient, Depends(get_chat_llm)]) -> RetrieverLike:
    return Retriever(rewriter=LLMQueryRewriter(client))


# -- schemas --------------------------------------------------------------------------


class ChatRequest(BaseModel):
    session_id: uuid.UUID | None = None
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_CHARS)

    @field_validator("message")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("message must not be blank")
        return value


class SessionOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    title: str | None
    created_at: datetime


class MessageOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    role: str
    content: str
    status: str
    citations: list[dict[str, Any]] | None = None
    created_at: datetime

    @field_validator("citations", mode="before")
    @classmethod
    def _parse_citations(cls, value: Any) -> Any:
        return json.loads(value) if isinstance(value, str) else value


class SessionDetail(SessionOut):
    messages: list[MessageOut]


# -- persistence (sync; always called through the threadpool) -------------------------


class SessionNotFound(LookupError):
    pass


@dataclass(frozen=True)
class Turn:
    session_id: uuid.UUID
    history: list[Message]  # trimmed, chronological, excludes the new user message


@dataclass
class Answer:
    tier: str
    score: float
    model: str
    tokens_in: int = 0
    generated: bool = False  # produced by an LLM: tokens and cost are logged
    parts: list[str] = field(default_factory=list)
    citations: list[dict[str, Any]] | None = None  # persisted once they have been sent

    @property
    def text(self) -> str:
        return "".join(self.parts)


def _owned_session(s: Session, principal: Principal, session_id: uuid.UUID) -> ChatSession:
    """The session if this principal (workspace and subject) owns it; else SessionNotFound."""
    found = s.get(ChatSession, session_id)
    if (
        found is None
        or found.workspace != principal.workspace
        or found.owner_subject != principal.subject
    ):
        raise SessionNotFound
    return found


def _start_turn(principal: Principal, session_id: uuid.UUID | None, text: str) -> Turn:
    with db.new_session() as s:
        history: list[Message] = []
        if session_id is None:
            chat_session = ChatSession(
                workspace=principal.workspace,
                owner_subject=principal.subject,
                title=answering.snippet(text, TITLE_CHARS),
            )
            s.add(chat_session)
            s.flush()
        else:
            chat_session = _owned_session(s, principal, session_id)
            recent = s.scalars(
                select(Message)
                .where(Message.session_id == chat_session.id)
                .order_by(Message.created_at.desc())
                .limit(HISTORY_FETCH)
            ).all()
            history = answering.trim_history(list(reversed(recent)))
        s.add(Message(session_id=chat_session.id, role="user", content=text))
        s.commit()
        return Turn(chat_session.id, history)


def _save_answer(
    session_id: uuid.UUID, answer: Answer, msg_status: MessageStatus, latency_ms: int
) -> uuid.UUID:
    content = answer.text
    tokens_in = answer.tokens_in if answer.generated else 0
    tokens_out = cost.count_tokens(content) if answer.generated else 0
    est = cost.estimate(answer.model, tokens_in, tokens_out) if answer.generated else 0.0
    if answer.generated:  # the same estimates as the RouteLog row below
        metrics.record_llm_usage(answer.model, tokens_in, tokens_out, est)
    with db.new_session() as s:
        msg = Message(
            session_id=session_id,
            role="assistant",
            content=content,
            status=msg_status,
            citations=None if answer.citations is None else json.dumps(answer.citations),
        )
        s.add(msg)
        s.flush()
        s.add(
            RouteLog(
                message_id=msg.id,
                tier=answer.tier,
                score=answer.score,
                model=answer.model[:128],
                latency_ms=latency_ms,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                est_cost=est,
            )
        )
        s.commit()
        return msg.id


# -- SSE ------------------------------------------------------------------------------


def sse(event: str, data: Any) -> str:
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    return f"event: {event}\ndata: {payload}\n\n"  # json.dumps escapes newlines


def _word_chunks(text: str, words: int = CANNED_WORDS_PER_TOKEN) -> list[str]:
    pieces = re.findall(r"\s*\S+\s*", text) or [text]
    return ["".join(pieces[i : i + words]) for i in range(0, len(pieces), words)]


async def _pump(
    stream: LLMStream, interval: float, trace_ctx: otel_context.Context | None = None
) -> AsyncGenerator[str | None]:
    """Tokens from ``stream``; ``None`` each ``interval`` seconds without one (heartbeat).

    Each read runs in a task created with ``trace_ctx`` current (tasks copy the context
    they are created in), so spans of the provider's HTTP calls nest under it; the
    context is attached and detached around the task creation only, never across a
    ``yield``.

    On exit (end, error, cancellation or close) the pending read is cancelled and the
    LLM stream closed, which closes the provider's HTTP response.
    """
    pending: asyncio.Task[str] | None = None
    try:
        while True:
            if pending is None:
                attached = otel_context.attach(trace_ctx) if trace_ctx is not None else None
                try:
                    pending = asyncio.ensure_future(stream.__anext__())
                finally:
                    if attached is not None:
                        otel_context.detach(attached)
            done, _ = await asyncio.wait({pending}, timeout=interval)
            if not done:
                yield None
                continue
            finished, pending = pending, None
            try:
                token = finished.result()
            except StopAsyncIteration:
                return
            yield token
    finally:
        with anyio.CancelScope(shield=True):
            if pending is not None:
                pending.cancel()
                with contextlib.suppress(BaseException):
                    await pending
            try:
                await stream.aclose()
            except Exception:  # cleanup only
                log.debug("closing LLM stream failed", exc_info=True)


class SSEResponse(StreamingResponse):
    """Closes the event generator deterministically when the client goes away.

    Starlette cancels the response on ``http.disconnect`` (ASGI < 2.4) but on a failed
    ``send`` (ASGI >= 2.4) it just stops iterating; closing here runs the generator's
    cleanup (stop the LLM stream, save the partial answer) right away instead of at GC.
    """

    media_type = "text/event-stream"

    async def stream_response(self, send: Send) -> None:
        iterator = self.body_iterator
        try:
            await super().stream_response(send)
        finally:
            aclose = getattr(iterator, "aclose", None)
            if aclose is not None:
                with anyio.CancelScope(shield=True):
                    await aclose()


class _GenerateSpan:
    """``rag.generate``: started detached, ended once (see the module docstring)."""

    def __init__(self, tier: str, tokens_in: int) -> None:
        self.span: Span = tracer.start_span(
            "rag.generate",
            attributes={"rag.tier": tier, "rag.tokens_in": tokens_in},
            record_exception=False,
            set_status_on_exception=False,
        )
        self.context = trace.set_span_in_context(self.span)
        self._started = time.monotonic()
        self._ended = False

    def first_token(self, model: str) -> None:
        self.span.set_attribute("rag.model", model)
        self.span.set_attribute(
            "rag.first_token_ms", int((time.monotonic() - self._started) * 1000)
        )

    def end(
        self, outcome: str, answer: Answer, *, error: BaseException | str | None = None
    ) -> None:
        if self._ended:
            return
        self._ended = True
        # same seam as the span: rag_stage_duration_seconds{stage="generate"}
        metrics.observe_stage("generate", time.monotonic() - self._started)
        span = self.span
        span.set_attribute("rag.outcome", outcome)
        span.set_attribute("rag.output.chunks", len(answer.parts))
        span.set_attribute("rag.output.chars", sum(len(p) for p in answer.parts))
        span.set_attribute("rag.truncated", outcome == "truncated")
        if error is not None:
            mark_error(span, error)
        span.end()


class _Exchange:
    """One question -> answer exchange, as SSE frames."""

    def __init__(
        self,
        turn: Turn,
        query: str,
        workspace: str,
        retriever: RetrieverLike,
        chat_router: Router,
        client: LLMClient,
    ) -> None:
        self._turn = turn
        self._query = query
        self._workspace = workspace
        self._retriever = retriever
        self._router = chat_router
        self._client = client
        self._started = time.monotonic()
        self._answer: Answer | None = None  # set once answer text starts streaming
        self._saved = False

    async def events(self) -> AsyncGenerator[str]:
        try:
            async with contextlib.aclosing(self._run()) as frames:
                async for frame in frames:
                    yield frame
        except Exception:
            log.exception("chat stream failed")
            yield sse("error", {"code": "internal_error"})
        finally:
            if self._answer is not None and not self._saved:
                # client went away (or an unexpected error): keep what was streamed
                with anyio.CancelScope(shield=True):
                    try:
                        await self._save(self._answer, "incomplete")
                    except Exception:
                        log.exception("could not save partial answer")

    async def _save(self, answer: Answer, msg_status: MessageStatus) -> uuid.UUID:
        self._saved = True  # before awaiting: the cleanup path must never save twice
        latency_ms = int((time.monotonic() - self._started) * 1000)
        return await run_in_threadpool(
            _save_answer, self._turn.session_id, answer, msg_status, latency_ms
        )

    def _done(self, message_id: uuid.UUID, truncated: bool = False) -> str:
        payload: dict[str, Any] = {
            "message_id": str(message_id),
            "session_id": str(self._turn.session_id),
        }
        if truncated:
            payload["truncated"] = True
        return sse("done", payload)

    async def _run(self) -> AsyncGenerator[str]:
        history = self._turn.history
        try:
            with stage_span("rag.retrieve") as span:
                span.set_attribute("rag.workspace", self._workspace)
                span.set_attribute("rag.query.chars", len(self._query))
                span.set_attribute("rag.history.messages", len(history))
                hits = await run_in_threadpool(
                    self._retriever.retrieve, self._query, history, self._workspace
                )
                span.set_attribute("rag.hits", len(hits))
        except Exception as exc:
            log.warning("retrieval failed (%s)", type(exc).__name__)
            # the stream already answered 200, so count it: RAGDegradedAnswersHigh alerts
            metrics.record_degraded("retrieval_failed")
            yield sse("error", {"code": "retrieval_failed"})
            return
        if not hits:
            no_sources = Answer("none", 0.0, "no-sources")
            async for frame in self._canned(no_sources, answering.NO_SOURCES_MESSAGE, []):
                yield frame
            return

        sources = answering.select_sources(hits)
        cites = answering.citations(sources)
        with stage_span("rag.route") as span:
            span.set_attribute("rag.sources", len(sources))
            route = await run_in_threadpool(self._router.route, self._query, sources)
            span.set_attribute("rag.tier", route.tier)
            span.set_attribute("rag.router.score", route.score)
        metrics.record_route_decision(route.tier)
        prompt = answering.build_prompt(self._query, sources, history)
        answer = Answer(
            route.tier, route.score, "", cost.count_message_tokens(prompt), generated=True
        )
        stream = self._client.stream(route.tier, prompt)
        gen = _GenerateSpan(route.tier, answer.tokens_in)
        try:
            async with contextlib.aclosing(_pump(stream, HEARTBEAT_SECONDS, gen.context)) as tokens:
                async for token in tokens:
                    if token is None:
                        yield HEARTBEAT
                        continue
                    if self._answer is None:
                        served = stream.served_by
                        answer.model = served.model if served is not None else "unknown"
                        self._answer = answer
                        gen.first_token(answer.model)
                        metrics.observe_ttft(answer.tier, time.monotonic() - self._started)
                        yield sse("route", {"tier": answer.tier, "model": answer.model})
                    answer.parts.append(token)
                    yield sse("token", {"text": token})
        except AllProvidersDown as exc:
            gen.end("all_providers_down", answer, error=exc)
            metrics.record_degraded("all_providers_down")
            log.warning("all LLM providers down (tier %s); retrieval-only answer", route.tier)
            degraded = Answer("none", route.score, "retrieval-only")
            text = answering.retrieval_only_answer(sources)
            async for frame in self._canned(degraded, text, cites):
                yield frame
            return
        except LLMStreamError as exc:
            gen.end("llm_stream_interrupted", answer, error=exc)
            log.warning("LLM stream interrupted after %d tokens", len(answer.parts))
            if self._answer is not None:
                await self._save(answer, "incomplete")
            yield sse("error", {"code": "llm_stream_interrupted"})
            return
        except (GeneratorExit, asyncio.CancelledError):
            gen.end("client_disconnected", answer)  # not a failure of ours
            raise
        except BaseException as exc:
            gen.end("error", answer, error=exc)
            raise

        gen.end("truncated" if stream.truncated else "complete", answer)
        if self._answer is None:  # the client never yields an empty served stream
            self._answer = answer
            yield sse("route", {"tier": answer.tier, "model": answer.model or "unknown"})
        yield sse("citations", cites)
        answer.citations = cites
        message_id = await self._save(answer, "truncated" if stream.truncated else "complete")
        yield self._done(message_id, truncated=stream.truncated)

    async def _canned(
        self, answer: Answer, text: str, cites: Sequence[dict[str, Any]]
    ) -> AsyncGenerator[str]:
        """A fixed answer streamed like a model's (no router, no LLM)."""
        self._answer = answer
        yield sse("route", {"tier": answer.tier, "model": answer.model})
        for piece in _word_chunks(text):
            answer.parts.append(piece)
            yield sse("token", {"text": piece})
        answer.citations = list(cites)
        yield sse("citations", answer.citations)
        message_id = await self._save(answer, "complete")
        yield self._done(message_id)


# -- endpoints ------------------------------------------------------------------------


@router.post(
    "/stream",
    response_class=SSEResponse,
    # per principal; a dependency, so a 429 is returned before the stream starts
    dependencies=[Depends(limit_chat)],
    responses={
        200: {"content": {"text/event-stream": {}}, "description": "SSE stream"},
        429: {"description": "Rate limited (see Retry-After)"},
    },
)
async def chat_stream(
    body: ChatRequest,
    principal: Annotated[Principal, Depends(get_principal)],
    retriever: Annotated[RetrieverLike, Depends(get_retriever)],
    chat_router: Annotated[Router, Depends(get_chat_router)],
    client: Annotated[LLMClient, Depends(get_chat_llm)],
) -> SSEResponse:
    try:
        turn = await run_in_threadpool(_start_turn, principal, body.session_id, body.message)
    except SessionNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Chat session not found") from None
    exchange = _Exchange(turn, body.message, principal.workspace, retriever, chat_router, client)
    headers = {**SSE_HEADERS, "X-Session-Id": str(turn.session_id)}
    return SSEResponse(exchange.events(), headers=headers)


@router.get("/sessions", response_model=list[SessionOut])
def list_sessions(
    principal: Annotated[Principal, Depends(get_principal)],
    session: Annotated[Session, Depends(get_db)],
) -> list[ChatSession]:
    stmt = (
        select(ChatSession)
        .where(
            ChatSession.workspace == principal.workspace,
            ChatSession.owner_subject == principal.subject,
        )
        .order_by(ChatSession.created_at.desc())
        .limit(SESSION_LIST_LIMIT)
    )
    return list(session.scalars(stmt))


@router.get("/sessions/{session_id}", response_model=SessionDetail)
def get_session(
    session_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    session: Annotated[Session, Depends(get_db)],
) -> SessionDetail:
    try:
        chat_session = _owned_session(session, principal, session_id)
    except SessionNotFound:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Chat session not found") from None
    messages = session.scalars(
        select(Message).where(Message.session_id == session_id).order_by(Message.created_at)
    ).all()
    return SessionDetail(
        id=chat_session.id,
        title=chat_session.title,
        created_at=chat_session.created_at,
        messages=[MessageOut.model_validate(m) for m in messages],
    )
