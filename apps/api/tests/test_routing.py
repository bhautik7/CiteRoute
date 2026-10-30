import math
import types
from dataclasses import replace
from typing import Any

import pytest

from app.config import Settings
from app.routing import HeuristicScorer, Route, RouteLLMScorer, Router
from app.vectorstore import Hit

EASY = "What is the refund policy?"
HARD = (
    "Compare the 2023 and 2024 refund policies, explain how the prorated amount calculation "
    "changed, and write a Python function that computes the refund for a given plan. "
    "Also, what are the trade-offs of each approach?"
)


def _hit(i: int, text: str, doc: str = "d1", score: float = 0.5) -> Hit:
    return Hit(chunk_id=f"c{i}", doc_id=doc, text=text, heading_path=[], score=score, ord=i)


EASY_HITS = [_hit(0, "Our refund policy allows refunds within 30 days of purchase.")]


class ConstScorer:
    name = "const"

    def __init__(self, value: float) -> None:
        self.value = value

    def score(self, query: str, hits: list[Hit]) -> float:
        return self.value


class BoomScorer:
    name = "routellm"

    def score(self, query: str, hits: list[Hit]) -> float:
        raise RuntimeError("model weights missing")


def test_router_easy_query_weak() -> None:
    route = Router(threshold=0.5).route(EASY, EASY_HITS)
    assert isinstance(route, Route)
    assert route.tier == "weak"
    assert 0.0 <= route.score < 0.5
    assert "heuristic" in route.reason


def test_router_hard_query_strong() -> None:
    hits = [_hit(i, f"Refund policy text {i}", doc=f"d{i}") for i in range(4)]
    route = Router(threshold=0.5).route(HARD, hits)
    assert route.tier == "strong"
    assert 0.5 <= route.score <= 1.0
    assert "heuristic" in route.reason


def test_router_error_uses_heuristic() -> None:
    router = Router(scorer=BoomScorer(), threshold=0.2, heuristic_threshold=0.5)
    easy = router.route(EASY, EASY_HITS)
    assert easy.tier == "weak"
    assert "routellm failed" in easy.reason and "RuntimeError" in easy.reason
    assert "heuristic" in easy.reason
    hard = router.route(HARD, [])
    assert hard.tier == "strong"


def test_router_primary_scorer_uses_threshold() -> None:
    assert Router(scorer=ConstScorer(0.6), threshold=0.5).route(EASY, []).tier == "strong"
    route = Router(scorer=ConstScorer(0.6), threshold=0.7).route(EASY, [])
    assert route.tier == "weak"
    assert route.score == pytest.approx(0.6)
    assert route.reason.startswith("const")


def test_router_threshold_defaults_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    assert Settings().router_threshold == 0.5
    monkeypatch.setattr("app.routing.get_settings", lambda: Settings(router_threshold=0.95))
    assert Router(scorer=ConstScorer(0.9)).route(EASY, []).tier == "weak"


@pytest.mark.parametrize("bad", [math.nan, 1.5, -0.1])
def test_router_invalid_score_uses_heuristic(bad: float) -> None:
    route = Router(scorer=ConstScorer(bad), threshold=0.5).route(EASY, EASY_HITS)
    assert route.tier == "weak"
    assert "heuristic" in route.reason
    assert "invalid score" in route.reason


def test_router_ignores_hit_score_magnitudes() -> None:
    hits = [_hit(i, f"policy section {i}", doc=f"d{i}", score=0.01) for i in range(5)]
    scaled = [replace(h, score=h.score * 1000) for h in hits]
    scorer = HeuristicScorer()
    assert scorer.score(EASY, hits) == scorer.score(EASY, scaled)


def test_router_many_low_coverage_hits_raise_score() -> None:
    scorer = HeuristicScorer()
    unrelated = [_hit(i, "lorem ipsum dolor sit amet", doc=f"d{i}") for i in range(6)]
    assert scorer.score(EASY, unrelated) > scorer.score(EASY, EASY_HITS)


def test_router_scores_are_bounded() -> None:
    scorer = HeuristicScorer()
    huge = (HARD + " ") * 30
    hits = [_hit(i, "x", doc=f"d{i}") for i in range(30)]
    assert 0.0 <= scorer.score("", []) <= 1.0
    assert 0.0 <= scorer.score(huge, hits) <= 1.0


def test_routellm_scorer_unavailable_uses_heuristic() -> None:
    def missing(name: str) -> Any:
        raise ImportError(f"No module named {name!r}")

    scorer = RouteLLMScorer(importer=missing)
    route = Router(scorer=scorer, threshold=0.1, heuristic_threshold=0.5).route(EASY, EASY_HITS)
    assert route.tier == "weak"
    assert "routellm unavailable" in route.reason


def test_routellm_scorer_wraps_controller() -> None:
    seen: dict[str, Any] = {}

    class FakeMF:
        def calculate_strong_win_rate(self, prompt: str) -> float:
            seen["prompt"] = prompt
            return 0.8

    class FakeController:
        def __init__(self, **kwargs: Any) -> None:
            seen["kwargs"] = kwargs
            self.routers = {"mf": FakeMF()}

    module = types.SimpleNamespace(Controller=FakeController)
    scorer = RouteLLMScorer(router="mf", checkpoint="ckpt/x", importer=lambda name: module)
    route = Router(scorer=scorer, threshold=0.5).route(HARD, [])
    assert route.tier == "strong"
    assert route.score == pytest.approx(0.8)
    assert route.reason.startswith("routellm")
    assert seen["prompt"] == HARD
    assert seen["kwargs"]["routers"] == ["mf"]
    assert seen["kwargs"]["config"] == {"mf": {"checkpoint_path": "ckpt/x"}}


def test_status_code_question_is_not_code_math() -> None:
    _, why = HeuristicScorer().explain("Which HTTP status code is returned for a bad file?", [])
    assert "code/math" not in why


def test_walk_through_and_why_clauses_count_as_analysis() -> None:
    scorer = HeuristicScorer()
    for q in (
        "Walk me through what happens when a file is uploaded.",
        "How does the cache work, and why is it keyed by workspace?",
    ):
        assert "comparison/analysis" in scorer.explain(q, [])[1]


def test_many_sources_needs_broad_context() -> None:
    hits = [_hit(i, "x", doc=f"d{i % 3}") for i in range(6)]  # 3 documents
    assert "many sources" not in HeuristicScorer().explain(EASY, hits)[1]


def test_heuristic_only_router_uses_heuristic_threshold() -> None:
    q = "Walk me through what happens when a file is uploaded."
    assert Router(heuristic_threshold=0.3).route(q, []).tier == "strong"
    assert Router(heuristic_threshold=0.9).route(q, []).tier == "weak"
