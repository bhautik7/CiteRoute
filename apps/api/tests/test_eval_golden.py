import json
import re
from pathlib import Path

import pytest

from eval.golden import GOLDEN_PATH, GoldenItem, corpus_titles, load_golden
from scripts.seed_demo import corpus_files, default_corpus_dir


def _flat(text: str) -> str:
    return re.sub(r"\s+", " ", text).lower()


@pytest.fixture(scope="module")
def golden() -> list[GoldenItem]:
    return load_golden(GOLDEN_PATH)


def test_golden_set_is_well_formed(golden: list[GoldenItem]) -> None:
    assert len(golden) >= 30
    ids = [g.id for g in golden]
    assert len(ids) == len(set(ids)), "duplicate ids"
    assert len({g.question for g in golden}) == len(golden), "duplicate questions"
    labels = {g.complexity for g in golden}
    assert labels == {"simple", "complex"}
    for g in golden:
        assert g.question.strip() and g.expected_titles and g.expected_phrase.strip(), g.id


def test_golden_titles_exist_in_demo_corpus(golden: list[GoldenItem]) -> None:
    titles = corpus_titles(default_corpus_dir())
    for g in golden:
        unknown = set(g.expected_titles) - set(titles.values())
        assert not unknown, f"{g.id}: {unknown} not in {sorted(titles.values())}"


def test_golden_expected_phrase_occurs_in_an_expected_doc(golden: list[GoldenItem]) -> None:
    corpus = default_corpus_dir()
    titles = corpus_titles(corpus)
    text = {titles[p.name]: _flat(p.read_text(encoding="utf-8")) for p in corpus_files(corpus)}
    for g in golden:
        phrase = _flat(g.expected_phrase)
        assert any(phrase in text[t] for t in g.expected_titles), (g.id, g.expected_phrase)


def test_load_golden_rejects_bad_rows(tmp_path: Path) -> None:
    path = tmp_path / "g.jsonl"
    good = {
        "id": "q1",
        "question": "What?",
        "expected_titles": ["T"],
        "expected_phrase": "p",
        "complexity": "simple",
    }
    path.write_text(json.dumps(good) + "\n\n")  # blank lines are ignored
    assert [g.id for g in load_golden(path)] == ["q1"]

    for bad in (
        {**good, "complexity": "medium"},
        {**good, "expected_titles": []},
        {k: v for k, v in good.items() if k != "question"},
    ):
        path.write_text(json.dumps(bad) + "\n")
        with pytest.raises(ValueError):
            load_golden(path)
