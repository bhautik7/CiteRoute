import json
import math
from pathlib import Path

import pytest

from eval import run_eval
from eval.embedder import HashingEmbedder


def _cos(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b, strict=True))


def test_hashing_embedder_is_deterministic_normalised_and_lexical() -> None:
    emb = HashingEmbedder(dim=128)
    a, again = (
        emb.embed_query("circuit breaker cooldown"),
        emb.embed_query("circuit breaker cooldown"),
    )
    assert a == again and len(a) == 128
    assert math.isclose(math.sqrt(sum(x * x for x in a)), 1.0)
    near = emb.embed_documents(["The circuit breaker opens after failures."])[0]
    far = emb.embed_documents(["Chunks are measured in tokens."])[0]
    assert _cos(a, near) > _cos(a, far)
    assert emb.embed_query("") == [0.0] * 128


def _write(path: Path, rows: list[dict[str, object]]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))
    return path


@pytest.fixture
def tiny(tmp_path: Path) -> tuple[Path, Path]:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "a.md").write_text("# Breakers\n\nThe circuit breaker opens after two failures.\n")
    (corpus / "b.md").write_text("# Chunks\n\nChunks hold at most 500 tokens each.\n")
    golden = _write(
        tmp_path / "golden.jsonl",
        [
            {
                "id": "q1",
                "question": "When does the circuit breaker open?",
                "expected_titles": ["Breakers"],
                "expected_phrase": "two failures",
                "complexity": "simple",
            },
            {
                "id": "q2",
                "question": "How many tokens can chunks hold?",
                "expected_titles": ["Chunks"],
                "expected_phrase": "500 tokens",
                "complexity": "simple",
            },
            {
                "id": "q3",
                "question": "Unrelated question with no source?",
                "expected_titles": ["Missing"],
                "expected_phrase": "x",
                "complexity": "complex",
            },
        ],
    )
    return corpus, golden


def test_run_eval_reports_and_gates(
    tiny: tuple[Path, Path], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    corpus, golden = tiny
    out = tmp_path / "report.json"
    argv = ["--corpus", str(corpus), "--golden", str(golden), "--k", "1", "--json", str(out)]

    assert run_eval.main([*argv, "--min-hit-rate", "0.6"]) == 0
    report = json.loads(out.read_text())
    assert report["questions"] == 3
    assert report["hit_rate"]["@1"] == pytest.approx(2 / 3)
    assert report["mrr"] == pytest.approx(2 / 3)
    assert [r["first_hit_rank"] for r in report["results"]] == [1, 1, None]
    assert report["routing"]["tiers_by_label"]["simple"]["weak"] == 2
    text = capsys.readouterr().out
    assert "misses@1: 1" in text and "q3" in text

    assert run_eval.main([*argv, "--min-hit-rate", "0.9"]) == 1
    assert "EVAL GATE FAILED" in capsys.readouterr().out
    assert run_eval.main([*argv, "--min-mrr", "0.9"]) == 1


def test_run_eval_fails_when_corpus_does_not_ingest(
    tiny: tuple[Path, Path], tmp_path: Path
) -> None:
    _, golden = tiny
    empty = tmp_path / "empty"
    empty.mkdir()
    assert run_eval.main(["--corpus", str(empty), "--golden", str(golden)]) == 2


def test_routing_summary_handles_no_results() -> None:
    summary = run_eval.routing_summary([])
    assert summary["strong_share"] == 0.0 and summary["label_agreement"] == 0.0
    assert summary["score_auc"] is None
