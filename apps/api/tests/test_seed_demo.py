from pathlib import Path

import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from app.models import Document
from app.storage import LocalObjectStore
from app.vectorstore import VectorStore
from scripts import seed_demo


def _docs(engine: Engine, workspace: str) -> list[Document]:
    with Session(engine) as session:
        return list(session.scalars(select(Document).where(Document.workspace == workspace)))


def test_demo_corpus_is_present_and_supported() -> None:
    files = seed_demo.corpus_files(seed_demo.default_corpus_dir())
    assert 8 <= len(files) <= 12
    assert {f.suffix for f in files} <= {".md", ".txt", ".html"}


def test_seed_demo_is_idempotent(
    engine: Engine, object_store: LocalObjectStore, vector_store: VectorStore
) -> None:
    corpus = seed_demo.default_corpus_dir()
    expected = len(seed_demo.corpus_files(corpus))

    first = seed_demo.seed(corpus)
    chunks_after_first = vector_store.count(workspace="demo")
    second = seed_demo.seed(corpus)

    docs = _docs(engine, "demo")
    assert len(docs) == expected
    assert first.created == expected and first.existing == 0
    assert second.created == 0 and second.existing == expected
    assert all(d.status == "ready" for d in docs), [(d.title, d.error) for d in docs]
    assert all(d.source_type == "seed" for d in docs)
    # the second run indexed nothing new and touched no other workspace
    assert chunks_after_first > 0
    assert vector_store.count(workspace="demo") == chunks_after_first
    assert _docs(engine, "owner") == []


def test_seed_demo_retries_failed_documents_and_skips_unsupported(
    engine: Engine,
    object_store: LocalObjectStore,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "a.md").write_text("# Alpha\n\nAlpha routing notes.\n")
    (corpus / "notes.json").write_text("{}")  # unsupported: skipped
    (corpus / ".hidden.md").write_text("# Hidden\n\nskip me\n")

    from app.worker import tasks

    def down(document: Document, chunks: object) -> None:
        raise RuntimeError("vector store down")

    monkeypatch.setattr(tasks, "index_chunks", down)
    failed = seed_demo.seed(corpus)
    assert failed.failed == 1
    assert [d.status for d in _docs(engine, "demo")] == ["failed"]

    monkeypatch.setattr(tasks, "index_chunks", lambda d, c: None)
    retried = seed_demo.seed(corpus)
    docs = _docs(engine, "demo")
    assert retried.created == 1 and retried.failed == 0
    assert [(d.title, d.status) for d in docs] == [("Alpha", "ready")]
