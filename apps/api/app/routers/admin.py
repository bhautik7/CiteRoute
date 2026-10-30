"""Read-only admin views of the caller's workspace.

``GET /admin/routing-stats?days=30`` (``days`` 1..90): router and cost statistics for the
dashboard, aggregated from ``RouteLog`` rows of the caller's workspace only (the owner
sees the owner workspace; demo visitors see the demo workspace, aggregated across demo
visitors, never the owner's). See ``app.routing_stats`` for the definitions.
"""

from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import Principal, get_principal
from app.routing_stats import routing_stats

router = APIRouter(prefix="/admin", tags=["admin"])

MAX_DAYS = 90


class DayStatsOut(BaseModel):
    date: str  # YYYY-MM-DD (UTC)
    total: int
    strong: int
    weak: int
    other: int  # answers that reached no model (no sources / retrieval-only)
    tokens_in: int
    tokens_out: int
    cost_usd: float
    baseline_cost_usd: float
    cost_saved_usd: float


class TotalsOut(BaseModel):
    answers: int
    strong: int
    weak: int
    other: int
    tokens_in: int
    tokens_out: int
    cost_usd: float
    baseline_cost_usd: float
    cost_saved_usd: float


class RoutingStatsOut(BaseModel):
    days: int
    baseline_model: str
    strong_share: float  # strong / (strong + weak), 0..1
    cost_saved_pct: float  # vs the all-strong baseline; can be negative
    p95_latency_ms: int
    totals: TotalsOut
    by_day: list[DayStatsOut]  # one per UTC day, oldest first, zero-filled


def get_now() -> datetime:
    return datetime.now(UTC)


@router.get("/routing-stats", response_model=RoutingStatsOut)
async def get_routing_stats(
    principal: Annotated[Principal, Depends(get_principal)],
    session: Annotated[Session, Depends(get_db)],
    now: Annotated[datetime, Depends(get_now)],
    days: Annotated[int, Query(ge=1, le=MAX_DAYS)] = 30,
) -> RoutingStatsOut:
    stats = await run_in_threadpool(routing_stats, session, principal.workspace, days, now)
    return RoutingStatsOut.model_validate(stats.as_dict())
