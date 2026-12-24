"""Retrieval + routing eval over ``docs/demo-corpus`` and ``eval/golden.jsonl``.

Usage (from ``apps/api``)::

    python -m eval.run_eval [--min-hit-rate 0.7] [--k 6] [--corpus PATH] [--json OUT] [--live]

Offline (default, what CI runs; no keys, no network apart from a first-time tiktoken
vocab download when it is not cached):

* the corpus goes through the real seed/ingestion path (``scripts.seed_demo.seed`` ->
  ``ingest_document`` -> parse -> chunk -> ``embed_and_index``) into an in-memory SQLite
  database, a temporary local object store and an in-memory Qdrant collection;
* dense vectors come from ``eval.embedder.HashingEmbedder`` (deterministic, lexical);
  sparse vectors, Qdrant RRF fusion and the ``Retriever`` are the production code;
* reranking uses the production ``Reranker`` with no Cohere key and no local model, i.e.
  its lexical BM25 stage.

``--live`` swaps in the configured embedder (Gemini, needs ``GEMINI_API_KEY``) and the
configured reranker chain (Cohere when ``COHERE_API_KEY`` is set, else the local
cross-encoder if installed, else lexical). It makes network calls and costs quota.

For every golden question it records the top-``k`` reranked chunk titles, then reports
hit-rate@1/3/k, MRR and the misses. It also routes each question with the heuristic
router over its retrieved context and reports the tier split, the estimated saving versus
an all-strong baseline (prompt tokens from the real prompt builder, a fixed
``ASSUMED_OUTPUT_TOKENS`` per answer) and how the router's tiers line up with the golden
``complexity`` labels. Exits 1 when hit-rate@k is below ``--min-hit-rate`` (or MRR below
``--min-mrr``), 2 when the corpus fails to ingest.
"""

import argparse
import contextlib
import json
import logging
import sys
import tempfile
import warnings
from collections.abc import Iterator, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from qdrant_client import QdrantClient
from sqlalchemy import create_engine
from sqlalchemy.pool import StaticPool

from app import answering, cost, db, embeddings, redis_client, storage, vectorstore
from app.config import get_settings
from app.db import Base
from app.embeddings import Embedder
from app.redis_client import RedisGuard
from app.rerank import Reranker, RerankerLike, get_reranker
from app.retrieval import Retriever
from app.routing import Router
from app.storage import LocalObjectStore
from app.vectorstore import Hit, VectorStore
from eval.embedder import HashingEmbedder
from eval.golden import GOLDEN_PATH, GoldenItem, load_golden
from eval.metrics import RankedResult, hit_rate_at_k, mrr, router_savings
from scripts import seed_demo

ASSUMED_OUTPUT_TOKENS = 300  # typical cited answer; output tokens dominate strong-tier cost
OFFLINE_DIM = 512
WORKSPACE = seed_demo.WORKSPACE

log = logging.getLogger("eval")


@dataclass
class QuestionResult:
    id: str
    question: str
    complexity: str
    expected_titles: list[str]
    retrieved_titles: list[str]
    first_hit_rank: int | None
    tier: str
    model: str
    router_score: float
    router_reason: str
    tokens_in: int
    tokens_out: int


@dataclass
class Report:
    mode: str
    k: int
    questions: int
    hit_rate: dict[str, float]
    mrr: float
    routing: dict[str, Any]
    results: list[QuestionResult] = field(default_factory=list)


@contextlib.contextmanager
def _patched(target: object, name: str, value: object) -> Iterator[None]:
    old = getattr(target, name)
    setattr(target, name, value)
    try:
        yield
    finally:
        setattr(target, name, old)


@contextlib.contextmanager
def eval_environment(embedder: Embedder, dim: int, workdir: Path) -> Iterator[VectorStore]:
    """Point the app's DB, object store, embedder and vector store at throwaway local
    instances for the duration of the block (the same seams the tests use). Redis (the
    query-embedding cache) is disabled so runs are hermetic and never reuse vectors."""
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    objects = LocalObjectStore(workdir / "objects")
    store = VectorStore(QdrantClient(":memory:"), collection="eval", dim=dim)
    with contextlib.ExitStack() as stack:
        stack.enter_context(_patched(db, "get_engine", lambda: engine))
        stack.enter_context(_patched(storage, "get_object_store", lambda: objects))
        stack.enter_context(_patched(embeddings, "get_embedder", lambda: embedder))
        stack.enter_context(_patched(vectorstore, "get_vector_store", lambda: store))
        no_redis = RedisGuard(None)
        stack.enter_context(_patched(redis_client, "get_redis_guard", lambda: no_redis))
        yield store
    engine.dispose()


def _rank(retrieved: Sequence[str], expected: Sequence[str]) -> int | None:
    for rank, title in enumerate(retrieved, start=1):
        if title in expected:
            return rank
    return None


def evaluate(
    golden: Sequence[GoldenItem], retriever: Retriever, router: Router, k: int
) -> list[QuestionResult]:
    settings = get_settings()
    models = {"strong": settings.gemini_strong_model, "weak": settings.groq_weak_model}
    out: list[QuestionResult] = []
    for item in golden:
        hits: list[Hit] = retriever.retrieve(item.question, [], WORKSPACE)
        titles = [h.title for h in hits[:k]]
        sources = answering.select_sources(hits)
        route = router.route(item.question, sources)
        prompt = answering.build_prompt(item.question, sources, [])
        out.append(
            QuestionResult(
                id=item.id,
                question=item.question,
                complexity=item.complexity,
                expected_titles=list(item.expected_titles),
                retrieved_titles=titles,
                first_hit_rank=_rank(titles, item.expected_titles),
                tier=route.tier,
                model=models[route.tier],
                router_score=route.score,
                router_reason=route.reason,
                tokens_in=cost.count_message_tokens(prompt),
                tokens_out=ASSUMED_OUTPUT_TOKENS,
            )
        )
    return out


def _auc(positives: Sequence[float], negatives: Sequence[float]) -> float | None:
    """P(score of a random complex question > a random simple one); ties count half."""
    if not positives or not negatives:
        return None
    wins = sum(1.0 if p > n else 0.5 if p == n else 0.0 for p in positives for n in negatives)
    return wins / (len(positives) * len(negatives))


def routing_summary(results: Sequence[QuestionResult]) -> dict[str, Any]:
    savings = router_savings(results)
    by_label: dict[str, dict[str, int]] = {}
    scores: dict[str, list[float]] = {"simple": [], "complex": []}
    for r in results:
        cell = by_label.setdefault(r.complexity, {"weak": 0, "strong": 0})
        cell[r.tier] = cell.get(r.tier, 0) + 1
        scores[r.complexity].append(r.router_score)
    agree = sum(1 for r in results if (r.tier == "strong") == (r.complexity == "complex"))
    complex_n = len(scores["complex"])
    simple_n = len(scores["simple"])
    return {
        "cost_saved_pct": savings["cost_saved_pct"],
        "strong_share": savings["strong_share"],
        "tiers_by_label": by_label,
        "label_agreement": agree / len(results) if results else 0.0,
        "complex_recall": (by_label.get("complex", {}).get("strong", 0) / complex_n)
        if complex_n
        else 0.0,
        "simple_kept_weak": (by_label.get("simple", {}).get("weak", 0) / simple_n)
        if simple_n
        else 0.0,
        "mean_score": {label: (sum(v) / len(v) if v else 0.0) for label, v in scores.items()},
        "score_auc": _auc(scores["complex"], scores["simple"]),
    }


def build_report(mode: str, k: int, results: list[QuestionResult]) -> Report:
    ranked = [
        RankedResult(retrieved=r.retrieved_titles, relevant=frozenset(r.expected_titles))
        for r in results
    ]
    hit_rate = {f"@{n}": hit_rate_at_k(ranked, n) for n in sorted({1, 3, k})}
    return Report(
        mode=mode,
        k=k,
        questions=len(results),
        hit_rate=hit_rate,
        mrr=mrr(ranked),
        routing=routing_summary(results),
        results=results,
    )


def format_report(report: Report) -> str:
    lines = [f"CiteRoute eval ({report.mode}): {report.questions} golden questions"]
    lines.append(
        "retrieval: "
        + "  ".join(f"hit-rate{n}={v:.3f}" for n, v in report.hit_rate.items())
        + f"  MRR@{report.k}={report.mrr:.3f}"
    )
    misses = [r for r in report.results if r.first_hit_rank is None]
    lines.append(f"misses@{report.k}: {len(misses)}")
    for r in misses:
        got = ", ".join(dict.fromkeys(r.retrieved_titles)) or "(nothing)"
        lines.append(f"  {r.id} {r.question!r}\n      expected {r.expected_titles}; got {got}")
    late = [r for r in report.results if r.first_hit_rank and r.first_hit_rank > 1]
    if late:
        ranks = ", ".join(f"{r.id}@{r.first_hit_rank}" for r in late)
        lines.append(f"hit below rank 1: {ranks}")
    rt = report.routing
    lines.append(
        f"routing: strong share {rt['strong_share']:.1%}, est. cost saved vs all-strong "
        f"{rt['cost_saved_pct']:.1f}% (output tokens assumed {ASSUMED_OUTPUT_TOKENS})"
    )
    for label in ("simple", "complex"):
        cell = rt["tiers_by_label"].get(label, {})
        lines.append(
            f"  {label:<7} -> weak {cell.get('weak', 0):>2}, strong {cell.get('strong', 0):>2}"
            f"  (mean score {rt['mean_score'][label]:.2f})"
        )
    auc = rt["score_auc"]
    lines.append(
        f"  label agreement {rt['label_agreement']:.1%}; complex sent strong "
        f"{rt['complex_recall']:.1%}; simple kept weak {rt['simple_kept_weak']:.1%}; "
        f"score AUC {'n/a' if auc is None else f'{auc:.2f}'}"
    )
    for r in report.results:
        if (r.tier == "strong") != (r.complexity == "complex"):
            lines.append(f"  misrouted {r.id} ({r.complexity} -> {r.tier}): {r.router_reason}")
    return "\n".join(lines)


def run(corpus: Path, golden: Sequence[GoldenItem], k: int, *, live: bool = False) -> Report | None:
    """Ingest ``corpus`` and evaluate ``golden``. ``None`` when ingestion failed."""
    settings = get_settings()
    embedder: Embedder
    reranker: RerankerLike
    if live:
        embedder, dim, reranker = embeddings.get_embedder(), settings.embedding_dim, get_reranker()
    else:
        embedder, dim = HashingEmbedder(dim=OFFLINE_DIM), OFFLINE_DIM
        reranker = Reranker(api_key="", local_scorer=None)  # lexical stage
    with tempfile.TemporaryDirectory() as tmp, eval_environment(embedder, dim, Path(tmp)):
        seeded = seed_demo.seed(corpus)
        if seeded.failed or not seeded.created:
            log.error("corpus ingestion failed: %s", seeded)
            return None
        retriever = Retriever(reranker=reranker, top_k=max(k, settings.retrieval_top_k))
        results = evaluate(golden, retriever, Router(), k)
    return build_report("live" if live else "offline", k, results)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Retrieval and routing eval (demo corpus).")
    parser.add_argument("--min-hit-rate", type=float, default=0.0, help="gate on hit-rate@k")
    parser.add_argument("--min-mrr", type=float, default=0.0, help="gate on MRR")
    parser.add_argument("--k", type=int, default=6, help="cut-off rank (default 6 = top_k)")
    parser.add_argument("--corpus", type=Path, default=None, help="corpus directory")
    parser.add_argument("--golden", type=Path, default=GOLDEN_PATH, help="golden JSONL")
    parser.add_argument("--json", type=Path, default=None, help="write the full report here")
    parser.add_argument(
        "--live", action="store_true", help="real embedder/reranker from env keys (network)"
    )
    args = parser.parse_args(argv)
    if args.k < 1:
        parser.error("--k must be >= 1")

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    warnings.filterwarnings("ignore", message="Payload indexes have no effect")
    if args.live and not get_settings().gemini_api_key:
        log.error("--live needs GEMINI_API_KEY")
        return 2

    report = run(
        args.corpus or seed_demo.default_corpus_dir(),
        load_golden(args.golden),
        args.k,
        live=args.live,
    )
    if report is None:
        return 2
    print(format_report(report))
    if args.json:
        args.json.write_text(json.dumps(asdict(report), indent=2) + "\n", encoding="utf-8")

    hit = report.hit_rate[f"@{args.k}"]
    failed = []
    if hit < args.min_hit_rate:
        failed.append(f"hit-rate@{args.k} {hit:.3f} < {args.min_hit_rate:.3f}")
    if report.mrr < args.min_mrr:
        failed.append(f"MRR {report.mrr:.3f} < {args.min_mrr:.3f}")
    if failed:
        print("EVAL GATE FAILED: " + "; ".join(failed))
        return 1
    print(f"eval gate passed (hit-rate@{args.k} >= {args.min_hit_rate:.2f})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
