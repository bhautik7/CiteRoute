"""Routing statistics over ``RouteLog`` rows, for the dashboard (``GET /admin/routing-stats``).

A ``RouteLog`` has no timestamp or workspace of its own: its day is its assistant
``Message.created_at`` (UTC) and its workspace is that message's ``ChatSession.workspace``.

Costs:

* ``cost_usd``: the sum of the logged ``est_cost`` (what the serving models cost, priced
  when the answer was saved, see ``app.cost``).
* ``baseline_cost_usd``: what the same tokens would have cost on the strong tier's
  primary model (the "all-strong" baseline, ``GEMINI_STRONG_MODEL``). Pricing is linear
  in tokens, so a day's baseline is ``estimate(strong_model, sum(tokens_in),
  sum(tokens_out))`` and can be computed from SQL sums.
* ``cost_saved_pct``: ``saved_pct(actual, baseline)``; 0.0 when the baseline is 0. It can
  be negative when fallbacks served on a pricier model than the baseline.

``baseline_cost`` and ``saved_pct`` are shared with the offline eval
(``eval.metrics.router_savings``), so the dashboard and the eval report the same numbers.

``strong_share`` is strong / (strong + weak): the share of *routed* answers sent to the
strong tier. Answers that never reached a model (tier ``none``: no sources, or the
retrieval-only fallback) are counted as ``other`` and left out of the share.

Aggregation runs in SQL (one grouped query per window plus one ``ORDER BY ... OFFSET``
row for p95) and is portable across Postgres and SQLite; only the UTC-day expression is
dialect specific. p95 is the nearest-rank percentile (``ceil(0.95 * n)``-th smallest).
"""

import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any

from sqlalchemy import ColumnElement, Integer, String, case, func, select
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.orm import Session
from sqlalchemy.sql.compiler import SQLCompiler
from sqlalchemy.sql.functions import GenericFunction

from app.config import get_settings
from app.cost import estimate
from app.models import ChatSession, Message, RouteLog

P95 = 0.95


def baseline_model() -> str:
    """The all-strong baseline: the strong tier's primary model."""
    return get_settings().gemini_strong_model


def baseline_cost(tokens_in: int, tokens_out: int, strong_model: str | None = None) -> float:
    """USD cost of serving these tokens on the baseline (strong) model."""
    return estimate(strong_model or baseline_model(), tokens_in, tokens_out)


def saved_pct(actual: float, baseline: float) -> float:
    """Percent of ``baseline`` saved by ``actual``; 0.0 when the baseline is 0."""
    return 100.0 * (baseline - actual) / baseline if baseline > 0 else 0.0


class utc_day(GenericFunction[str]):
    """``YYYY-MM-DD`` of a timestamp in UTC (string, so both dialects compare alike)."""

    type = String()
    name = "utc_day"
    inherit_cache = True


@compiles(utc_day)
def _utc_day_default(element: utc_day, compiler: SQLCompiler, **kw: Any) -> str:
    # SQLite stores DateTime values as UTC wall-clock text (the app writes UTC only)
    return f"date({compiler.process(element.clauses, **kw)})"


@compiles(utc_day, "postgresql")
def _utc_day_postgres(element: utc_day, compiler: SQLCompiler, **kw: Any) -> str:
    arg = compiler.process(element.clauses, **kw)
    return f"to_char(({arg}) AT TIME ZONE 'UTC', 'YYYY-MM-DD')"


@dataclass
class DayStats:
    date: str
    total: int = 0
    strong: int = 0
    weak: int = 0
    other: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    baseline_cost_usd: float = 0.0
    cost_saved_usd: float = 0.0


@dataclass
class Totals:
    answers: int = 0
    strong: int = 0
    weak: int = 0
    other: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    cost_usd: float = 0.0
    baseline_cost_usd: float = 0.0
    cost_saved_usd: float = 0.0


@dataclass
class RoutingStats:
    days: int
    baseline_model: str
    strong_share: float = 0.0
    cost_saved_pct: float = 0.0
    p95_latency_ms: int = 0
    totals: Totals = field(default_factory=Totals)
    by_day: list[DayStats] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _count(cond: ColumnElement[bool]) -> ColumnElement[int]:
    return func.coalesce(func.sum(case((cond, 1), else_=0)), 0).cast(Integer)


def routing_stats(session: Session, workspace: str, days: int, now: datetime) -> RoutingStats:
    """Stats for ``workspace`` over the ``days`` UTC days ending today (inclusive).

    ``by_day`` has one entry per day, oldest first, zero-filled for days without answers.
    """
    if days < 1:
        raise ValueError("days must be >= 1")
    today = now.astimezone(UTC).date()
    first = today - timedelta(days=days - 1)
    start = datetime.combine(first, time.min, tzinfo=UTC)
    end = datetime.combine(today + timedelta(days=1), time.min, tzinfo=UTC)
    in_window = (
        ChatSession.workspace == workspace,
        Message.created_at >= start,
        Message.created_at < end,
    )

    def scoped(*cols: Any) -> Any:
        return (
            select(*cols)
            .select_from(RouteLog)
            .join(Message, Message.id == RouteLog.message_id)
            .join(ChatSession, ChatSession.id == Message.session_id)
            .where(*in_window)
        )

    day = utc_day(Message.created_at)
    rows = session.execute(
        scoped(
            day.label("day"),
            func.count().label("total"),
            _count(RouteLog.tier == "strong").label("strong"),
            _count(RouteLog.tier == "weak").label("weak"),
            func.coalesce(func.sum(RouteLog.tokens_in), 0).label("tokens_in"),
            func.coalesce(func.sum(RouteLog.tokens_out), 0).label("tokens_out"),
            func.coalesce(func.sum(RouteLog.est_cost), 0.0).label("cost"),
        ).group_by(day)
    ).all()

    model = baseline_model()
    by_date = {
        (first + timedelta(days=i)).isoformat(): DayStats(
            date=(first + timedelta(days=i)).isoformat()
        )
        for i in range(days)
    }
    totals = Totals()
    for row in rows:
        d = by_date.get(str(row.day))
        if d is None:  # defensive: outside the zero-filled window
            continue
        d.total, d.strong, d.weak = int(row.total), int(row.strong), int(row.weak)
        d.other = d.total - d.strong - d.weak
        d.tokens_in, d.tokens_out = int(row.tokens_in), int(row.tokens_out)
        d.cost_usd = float(row.cost)
        d.baseline_cost_usd = baseline_cost(d.tokens_in, d.tokens_out, model)
        d.cost_saved_usd = d.baseline_cost_usd - d.cost_usd
        totals.answers += d.total
        totals.strong += d.strong
        totals.weak += d.weak
        totals.other += d.other
        totals.tokens_in += d.tokens_in
        totals.tokens_out += d.tokens_out
        totals.cost_usd += d.cost_usd
        totals.baseline_cost_usd += d.baseline_cost_usd
    totals.cost_saved_usd = totals.baseline_cost_usd - totals.cost_usd

    routed = totals.strong + totals.weak
    stats = RoutingStats(
        days=days,
        baseline_model=model,
        strong_share=totals.strong / routed if routed else 0.0,
        cost_saved_pct=saved_pct(totals.cost_usd, totals.baseline_cost_usd),
        totals=totals,
        by_day=list(by_date.values()),
    )
    if totals.answers:
        rank = math.ceil(P95 * totals.answers)  # nearest rank, 1-based
        p95 = session.scalar(
            scoped(RouteLog.latency_ms).order_by(RouteLog.latency_ms).offset(rank - 1).limit(1)
        )
        stats.p95_latency_ms = int(p95 or 0)
    return stats
