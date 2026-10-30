"""The golden question set (``golden.jsonl``) and the demo corpus's document titles.

One JSON object per line::

    {"id": "q01", "question": "...", "expected_titles": ["Hybrid Retrieval"],
     "expected_phrase": "1 / (k + rank)", "complexity": "simple"}

* ``expected_titles``: titles of the documents that answer the question (any one of them
  in the results is a hit). Titles are the ones ingestion stores: the parser's title, or
  the file stem when a file has none (``corpus_titles``).
* ``expected_phrase``: a distinctive phrase from one of those documents (checked by the
  tests, so a question cannot silently drift away from the corpus).
* ``complexity``: ``simple`` (one fact, one place) or ``complex`` (comparison, synthesis,
  several parts or documents); used to check the router's tier choices.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, cast

from app.ingest.parsers import parse
from scripts.seed_demo import corpus_files

GOLDEN_PATH = Path(__file__).with_name("golden.jsonl")
Complexity = Literal["simple", "complex"]


@dataclass(frozen=True)
class GoldenItem:
    id: str
    question: str
    expected_titles: tuple[str, ...]
    expected_phrase: str
    complexity: Complexity


def _item(row: object, where: str) -> GoldenItem:
    if not isinstance(row, dict):
        raise ValueError(f"{where}: expected a JSON object")
    try:
        titles = row["expected_titles"]
        item = GoldenItem(
            id=str(row["id"]),
            question=str(row["question"]),
            expected_titles=tuple(str(t) for t in titles),
            expected_phrase=str(row.get("expected_phrase", "")),
            complexity=cast(Complexity, row["complexity"]),
        )
    except (KeyError, TypeError) as exc:
        raise ValueError(f"{where}: missing or invalid field ({exc})") from None
    if not isinstance(titles, list) or not item.expected_titles:
        raise ValueError(f"{where}: expected_titles must be a non-empty list")
    if item.complexity not in ("simple", "complex"):
        raise ValueError(f"{where}: complexity must be 'simple' or 'complex'")
    if not item.question.strip():
        raise ValueError(f"{where}: empty question")
    return item


def load_golden(path: Path = GOLDEN_PATH) -> list[GoldenItem]:
    items: list[GoldenItem] = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if line.strip():
            items.append(_item(json.loads(line), f"{path.name}:{n}"))
    return items


def corpus_titles(corpus: Path) -> dict[str, str]:
    """File name -> the title ingestion stores for it (seed uses the stem as fallback)."""
    return {
        p.name: parse(p.read_bytes(), p.name, fallback_title=p.stem).title
        for p in corpus_files(corpus)
    }
