import math
import uuid
from dataclasses import dataclass

import pytest

from app.cost import estimate
from app.models import RouteLog
from eval.metrics import RankedResult, hit_rate_at_k, mrr, router_savings

STRONG = "gemini-2.5-flash"
WEAK = "llama-3.1-8b-instant"


def _r(retrieved: list[str], relevant: set[str]) -> RankedResult:
    return RankedResult(retrieved=retrieved, relevant=frozenset(relevant))


# -- hit rate -------------------------------------------------------------------------


def test_hit_rate_at_k() -> None:
    results = [
        _r(["a", "b", "c"], {"a"}),  # rank 1
        _r(["x", "b", "c"], {"b"}),  # rank 2
        _r(["x", "y", "c"], {"c"}),  # rank 3
        _r(["x", "y", "z"], {"c"}),  # miss
    ]
    assert hit_rate_at_k(results, 1) == pytest.approx(0.25)
    assert hit_rate_at_k(results, 2) == pytest.approx(0.5)
    assert hit_rate_at_k(results, 3) == pytest.approx(0.75)


def test_hit_rate_counts_any_of_several_relevant_ids() -> None:
    results = [_r(["x", "b"], {"a", "b"})]
    assert hit_rate_at_k(results, 1) == 0.0
    assert hit_rate_at_k(results, 2) == 1.0


def test_hit_rate_k_larger_than_results() -> None:
    results = [_r(["x", "a"], {"a"}), _r(["x"], {"a"})]
    assert hit_rate_at_k(results, 50) == pytest.approx(0.5)


def test_hit_rate_empty_inputs() -> None:
    assert hit_rate_at_k([], 5) == 0.0
    assert hit_rate_at_k([_r([], {"a"})], 5) == 0.0


def test_hit_rate_no_relevant_doc_is_a_miss() -> None:
    assert hit_rate_at_k([_r(["a", "b"], set())], 2) == 0.0


def test_hit_rate_rejects_k_below_one() -> None:
    with pytest.raises(ValueError):
        hit_rate_at_k([_r(["a"], {"a"})], 0)


# -- MRR ------------------------------------------------------------------------------


def test_mrr_known_values() -> None:
    results = [
        _r(["a", "b", "c"], {"a"}),  # 1/1
        _r(["x", "b", "c"], {"b"}),  # 1/2
        _r(["x", "y", "c"], {"c"}),  # 1/3
        _r(["x", "y", "z"], {"c"}),  # 0
    ]
    assert mrr(results) == pytest.approx((1 + 1 / 2 + 1 / 3 + 0) / 4)


def test_mrr_uses_first_relevant_rank_only() -> None:
    # duplicates of the relevant id further down do not add to the reciprocal rank
    assert mrr([_r(["x", "a", "a", "b"], {"a", "b"})]) == pytest.approx(0.5)


def test_mrr_edge_cases() -> None:
    assert mrr([]) == 0.0
    assert mrr([_r([], {"a"})]) == 0.0
    assert mrr([_r(["a"], set())]) == 0.0


# -- router savings -------------------------------------------------------------------


@dataclass
class Log:
    tier: str
    model: str
    tokens_in: int
    tokens_out: int


def test_router_savings_all_weak_vs_all_strong_baseline() -> None:
    all_strong = [Log("strong", STRONG, 1000, 200) for _ in range(4)]
    out = router_savings(all_strong, strong_model=STRONG)
    assert out == {"cost_saved_pct": pytest.approx(0.0), "strong_share": 1.0}

    all_weak = [Log("weak", WEAK, 1000, 200) for _ in range(4)]
    out = router_savings(all_weak, strong_model=STRONG)
    weak_cost, strong_cost = estimate(WEAK, 1000, 200), estimate(STRONG, 1000, 200)
    expected = 100 * (strong_cost - weak_cost) / strong_cost
    assert out["strong_share"] == 0.0
    assert out["cost_saved_pct"] == pytest.approx(expected)
    # (0.30*1000 + 2.50*200) vs (0.05*1000 + 0.08*200) per 1M tokens -> 91.75% saved
    assert out["cost_saved_pct"] == pytest.approx(91.75)


def test_router_savings_mixed_tiers() -> None:
    logs = [Log("strong", STRONG, 1000, 0), Log("weak", WEAK, 1000, 0)]
    out = router_savings(logs, strong_model=STRONG)
    # actual 0.30 + 0.05, baseline 0.30 + 0.30 (per 1M tokens)
    assert out["cost_saved_pct"] == pytest.approx(100 * (0.60 - 0.35) / 0.60)
    assert out["strong_share"] == pytest.approx(0.5)


def test_router_savings_empty_and_zero_cost() -> None:
    assert router_savings([]) == {"cost_saved_pct": 0.0, "strong_share": 0.0}
    # zero tokens -> zero baseline: no division by zero
    out = router_savings([Log("weak", WEAK, 0, 0)])
    assert out == {"cost_saved_pct": 0.0, "strong_share": 0.0}


def test_router_savings_accepts_route_log_rows() -> None:
    row = RouteLog(
        message_id=uuid.uuid4(),
        tier="weak",
        score=0.1,
        model=WEAK,
        latency_ms=10,
        tokens_in=1000,
        tokens_out=0,
        est_cost=0.0,
    )
    out = router_savings([row], strong_model=STRONG)
    assert math.isclose(out["cost_saved_pct"], 100 * (0.30 - 0.05) / 0.30)
