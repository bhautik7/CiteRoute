"""Celery ingestion task: stored bytes -> parse -> chunk -> embed -> Qdrant upsert.

Hooks:

* ``index_chunks(document, chunks)`` — called once per successful parse with the
  ordered chunks. Must be idempotent per ``(document.id, chunk.ord)`` because a
  transient failure re-runs the whole task. Raise to trigger a retry.
* ``delete_chunks(document)`` — called by ``DELETE /documents/{id}`` before the row
  is removed.

They default to ``embed_and_index`` (Gemini dense + local BM25 sparse -> Qdrant) and
``delete_document_chunks``. Replace them by assigning the module attributes or pass
``index=`` to ``run_ingestion``. Embedding/Qdrant errors propagate so the task retries.
"""

import logging
import uuid
from collections.abc import Callable

from celery import Task
from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.exc import StaleDataError

from app import db, embeddings, sparse, storage, vectorstore
from app.embeddings import EmbeddingError, EmbeddingUnavailable
from app.ingest.chunker import Chunk, chunk
from app.ingest.parsers import ParseError, parse
from app.models import Document
from app.vectorstore import VectorStoreError
from app.worker.celery_app import celery_app

logger = logging.getLogger(__name__)

MAX_RETRIES = 3
# Shown to users; never include exception text (it can carry keys, URLs, internals).
EMBEDDING_REJECTED = "Embedding service rejected the request"
STORE_MISCONFIGURED = "Vector store misconfigured"

IndexChunks = Callable[[Document, list[Chunk]], None]
DeleteChunks = Callable[[Document], None]


def embed_and_index(document: Document, chunks: list[Chunk]) -> None:
    """Embed chunks and upsert them; idempotent per (document.id, chunk.ord).

    Each embedding batch is upserted as soon as it is embedded (so work done before a
    failure is kept); stale points from an older version are pruned once at the end.
    """
    store = vectorstore.get_vector_store()
    doc_id = str(document.id)
    if not chunks:
        store.delete_document(doc_id)  # clear anything a previous attempt left behind
        return
    embedder = embeddings.get_embedder()
    step = max(1, embedder.batch_size)
    for start in range(0, len(chunks), step):
        batch = chunks[start : start + step]
        texts = [c.text for c in batch]
        dense = embedder.embed_documents(texts)
        sparse_vecs = [sparse.encode(t) for t in texts]
        store.upsert(
            document.workspace, doc_id, batch, dense, sparse_vecs, title=document.title, prune=False
        )
    store.prune_document(doc_id, keep_ords=[c.ord for c in chunks])


def delete_document_chunks(document: Document) -> None:
    vectorstore.get_vector_store().delete_document(str(document.id))


index_chunks: IndexChunks = embed_and_index
delete_chunks: DeleteChunks = delete_document_chunks


def backoff_seconds(retries: int) -> int:
    return int(min(5 * 2**retries, 300))


def _mark_failed(document_id: uuid.UUID, reason: str) -> None:
    with db.new_session() as session:
        doc = session.get(Document, document_id)
        if doc is not None:
            doc.status = "failed"
            doc.error = reason[:2000]
            session.commit()


def _still_exists(session: Session, document_id: uuid.UUID) -> bool:
    session.commit()  # end the current transaction so we see concurrent deletes
    return session.scalar(select(Document.id).where(Document.id == document_id)) is not None


def run_ingestion(document_id: str, *, index: IndexChunks | None = None) -> None:
    """Ingest one document.

    Permanent problems (``ParseError``, missing original) mark the document failed and
    return normally. Anything else propagates so the Celery task can retry it.
    """
    try:
        doc_uuid = uuid.UUID(document_id)
    except ValueError:
        logger.error("ingest_document called with invalid id %r", document_id)
        return

    with db.new_session() as session:
        doc = session.get(Document, doc_uuid)
        if doc is None:
            logger.warning("document %s vanished before ingestion", document_id)
            # a DELETE may have raced an earlier attempt's upsert: drop any orphans
            vectorstore.get_vector_store().delete_document(document_id)
            return
        if doc.status == "ready":
            return  # duplicate delivery; already indexed
        doc.status = "processing"
        doc.error = None
        session.commit()

        if not doc.storage_key:
            doc.status, doc.error = "failed", "Original file was not stored"
            session.commit()
            return
        try:
            data = storage.get_object_store().get(doc.storage_key)
        except storage.ObjectNotFound:
            doc.status, doc.error = "failed", "Original file is missing from storage"
            session.commit()
            return

        try:
            parsed = parse(data, doc.storage_key, fallback_title=doc.title)
        except ParseError as exc:
            doc.status, doc.error = "failed", f"Could not parse document: {exc}"
            session.commit()
            return

        # commit the parsed title now so the indexed payload carries it
        doc.title = parsed.title
        try:
            session.commit()
        except StaleDataError:
            session.rollback()
            logger.info("document %s deleted during parsing; skipping", document_id)
            return

        chunks = chunk(parsed)
        if not _still_exists(session, doc_uuid):
            logger.info("document %s deleted before indexing; skipping", document_id)
            return
        (index or index_chunks)(doc, chunks)
        if not _still_exists(session, doc_uuid):
            # DELETE raced with indexing: its delete_chunks may have run before our
            # upsert, so remove what we just indexed.
            logger.info("document %s deleted during indexing; removing its chunks", document_id)
            delete_chunks(doc)
            return

        doc.status = "ready"
        doc.error = None
        session.commit()
        logger.info("document %s ready (%d chunks)", document_id, len(chunks))


def _permanent_reason(exc: Exception) -> str | None:
    """Sanitised user-facing reason for errors a retry cannot fix, else None."""
    if isinstance(exc, EmbeddingUnavailable):
        return None  # quota/outage: retry later
    if isinstance(exc, EmbeddingError):
        return EMBEDDING_REJECTED
    if isinstance(exc, VectorStoreError):
        return STORE_MISCONFIGURED
    return None


@celery_app.task(bind=True, name="ingest_document", max_retries=MAX_RETRIES)
def ingest_document(self: "Task[[str], None]", document_id: str) -> None:
    try:
        run_ingestion(document_id)
    except Exception as exc:
        reason = _permanent_reason(exc)
        if reason is not None:
            logger.exception("ingestion of %s failed permanently: %s", document_id, reason)
            try:
                _mark_failed(uuid.UUID(document_id), reason)
            except Exception:
                logger.exception("could not mark %s as failed", document_id)
            return
        retries = int(self.request.retries or 0)
        if retries >= MAX_RETRIES:
            logger.exception("ingestion of %s failed permanently", document_id)
            try:
                _mark_failed(
                    uuid.UUID(document_id), f"Ingestion failed after {retries + 1} attempts"
                )
            except Exception:
                logger.exception("could not mark %s as failed", document_id)
            return
        logger.warning("ingestion of %s failed (attempt %d), retrying", document_id, retries + 1)
        raise self.retry(exc=exc, countdown=backoff_seconds(retries)) from exc
