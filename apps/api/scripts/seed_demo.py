"""Seed the read-only ``demo`` workspace from ``docs/demo-corpus``.

Usage (from ``apps/api``, with the same environment as the API: ``DATABASE_URL``,
Qdrant, storage and ``GEMINI_API_KEY``)::

    python -m scripts.seed_demo [--corpus PATH] [--queue]

or ``make seed-demo`` from the repo root. Each supported file (.md, .txt, .html, ...) goes
through the same path as an API upload (``app.ingest.service.create_document``): the bytes
are stored, a row is inserted and ingestion runs. By default ingestion runs inline in this
process (no Celery worker needed; transient failures are retried immediately);
``--queue`` hands it to the Celery workers instead.

Idempotent: documents are deduplicated by content hash per workspace, so a second run
creates nothing (documents that previously failed are retried). Changing a file's bytes
adds a new document; remove stale ones through the API.
"""

import argparse
import logging
import os
import sys
from dataclasses import dataclass
from pathlib import Path

from app import db, storage
from app.ingest import service
from app.ingest.parsers import SUPPORTED_EXTENSIONS
from app.worker import tasks

WORKSPACE = "demo"
SOURCE_TYPE = "seed"
log = logging.getLogger("seed_demo")


@dataclass
class SeedResult:
    created: int = 0  # new documents (or failed ones re-ingested)
    existing: int = 0  # already present with identical bytes
    failed: int = 0  # ended in status "failed" during this run


def default_corpus_dir() -> Path:
    env = os.environ.get("DEMO_CORPUS_DIR")
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[3] / "docs" / "demo-corpus"


def corpus_files(corpus: Path) -> list[Path]:
    """Supported, non-hidden files directly inside ``corpus``, in name order."""
    if not corpus.is_dir():
        raise FileNotFoundError(f"demo corpus not found: {corpus}")
    return sorted(
        p
        for p in corpus.iterdir()
        if p.is_file() and not p.name.startswith(".") and p.suffix.lower() in SUPPORTED_EXTENSIONS
    )


def run_inline(document_id: str) -> None:
    tasks.ingest_document.apply(args=(document_id,))


def seed(corpus: Path, *, inline: bool = True) -> SeedResult:
    result = SeedResult()
    store = storage.get_object_store()
    dispatch = run_inline if inline else service.queue_ingestion
    with db.new_session() as session:
        for path in corpus_files(corpus):
            doc, created = service.create_document(
                session,
                store,
                WORKSPACE,
                path.read_bytes(),
                ext=path.suffix.lower(),
                title=path.stem,
                source_type=SOURCE_TYPE,
                source_uri=path.name,
                dispatch=dispatch,
            )
            if created:
                result.created += 1
            else:
                result.existing += 1
            if doc.status == "failed":
                result.failed += 1
            log.info("%-40s %-8s %s", path.name, "new" if created else "exists", doc.status)
    return result


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--corpus", type=Path, default=None, help="corpus directory")
    parser.add_argument(
        "--queue", action="store_true", help="queue ingestion to Celery instead of inline"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    corpus = args.corpus or default_corpus_dir()
    result = seed(corpus, inline=not args.queue)
    log.info(
        "demo workspace: %d new, %d already present, %d failed",
        result.created,
        result.existing,
        result.failed,
    )
    return 1 if result.failed else 0


if __name__ == "__main__":
    sys.exit(main())
