"""Retrieval and routing metrics.

Retrieval metrics take one ``RankedResult`` per query: ``retrieved`` is the ranked list of
ids the system returned (rank 1 first; repeats allowed, e.g. several chunks of one
document) and ``relevant`` is the set of ids that count as a correct answer source.

* ``hit_rate_at_k``: fraction of queries with at least one relevant id in the top ``k``.
* ``mrr``: mean over queries of ``1 / rank`` of the first relevant id (0 when none).

Both return 0.0 for an empty input; a query with no relevant ids is a miss.

``router_savings`` takes route-log-like records (``tier``, ``model``, ``tokens_in``,
``tokens_out``; ``app.models.RouteLog`` rows fit) and compares the estimated cost of the
models that served them with a baseline that sends the same tokens to ``strong_model``.
Costs come from ``app.cost.estimate``; the baseline and the saving share
``app.routing_stats`` with the dashboard (``GET /admin/routing-stats``).
"""

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Protocol

from app.cost import estimate
from app.routing_stats import baseline_cost, baseline_model, saved_pct


@dataclass(frozen=True)
class RankedResult:
    retrieved: Sequence[str]
    relevant: frozenset[str]


def _first_relevant_rank(result: RankedResult) -> int | None:
    for rank, item in enumerate(result.retrieved, start=1):
        if item in result.relevant:
            return rank
    return None


def hit_rate_at_k(results: Sequence[RankedResult], k: int) -> float:
    if k < 1:
        raise ValueError("k must be >= 1")
    if not results:
        return 0.0
    hits = sum(1 for r in results if any(item in r.relevant for item in r.retrieved[:k]))
    return hits / len(results)


def mrr(results: Sequence[RankedResult]) -> float:
    if not results:
        return 0.0
    total = 0.0
    for r in results:
        rank = _first_relevant_rank(r)
        if rank is not None:
            total += 1.0 / rank
    return total / len(results)


class RouteRecord(Protocol):
    @property
    def tier(self) -> str: ...

    @property
    def model(self) -> str: ...

    @property
    def tokens_in(self) -> int: ...

    @property
    def tokens_out(self) -> int: ...


def router_savings(
    logs: Iterable[RouteRecord], strong_model: str | None = None
) -> dict[str, float]:
    """``cost_saved_pct``: percent of the all-strong baseline cost saved (0.0 when the
    baseline is 0); ``strong_share``: fraction of records routed to the ``strong`` tier.
    ``strong_model`` defaults to the strong tier's primary model (``GEMINI_STRONG_MODEL``).
    """
    model = strong_model or baseline_model()
    n = strong = 0
    actual = baseline = 0.0
    for log in logs:
        n += 1
        strong += log.tier == "strong"
        actual += estimate(log.model, log.tokens_in, log.tokens_out)
        baseline += baseline_cost(log.tokens_in, log.tokens_out, model)
    return {"cost_saved_pct": saved_pct(actual, baseline), "strong_share": strong / n if n else 0.0}
