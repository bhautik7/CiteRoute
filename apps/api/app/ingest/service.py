"""Document creation/removal shared by the documents API and ``scripts/seed_demo.py``.

``create_document`` stores the raw bytes, inserts the row and dispatches ingestion. It is
idempotent per ``(workspace, sha256(bytes))``: identical bytes return the existing
document, except a ``failed`` one, which is retried under the same id.
"""

import hashlib
import logging
from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import storage
from app.models import Document
from app.worker import tasks

logger = logging.getLogger(__name__)

# Starts ingestion of a document id; the default queues the Celery task.
Dispatch = Callable[[str], object]
QUEUE_FAILED = "Could not queue ingestion"


def queue_ingestion(document_id: str) -> None:
    tasks.ingest_document.delay(document_id)


def create_document(
    session: Session,
    store: storage.ObjectStore,
    workspace: str,
    data: bytes,
    *,
    ext: str,
    title: str,
    source_type: str,
    source_uri: str,
    dispatch: Dispatch | None = None,
) -> tuple[Document, bool]:
    """Store + insert + dispatch, or return the existing document for identical bytes.

    Returns ``(document, created)``; ``created`` is also true when a failed document was
    re-dispatched.
    """
    digest = hashlib.sha256(data).hexdigest()
    lookup = select(Document).where(
        Document.workspace == workspace, Document.content_hash == digest
    )
    existing = session.scalars(lookup).first()
    if existing is not None and existing.status != "failed":
        return existing, False

    key = f"{workspace}/{digest}{ext}"
    store.put(key, data)
    if existing is not None:  # earlier attempt failed: retry it under the same id
        existing.status, existing.error = "pending", None
        existing.storage_key = key
        session.commit()
        _dispatch(session, existing, dispatch)
        return existing, True
    doc = Document(
        workspace=workspace,
        title=title[:512],
        source_type=source_type,
        source_uri=source_uri,
        content_hash=digest,
        storage_key=key,
        status="pending",
    )
    session.add(doc)
    try:
        session.commit()
    except IntegrityError:
        session.rollback()  # concurrent upload of the same bytes won the race
        winner = session.scalars(lookup).first()
        if winner is None:
            raise
        return winner, False

    _dispatch(session, doc, dispatch)
    return doc, True


def _dispatch(session: Session, doc: Document, dispatch: Dispatch | None) -> None:
    try:
        (dispatch or queue_ingestion)(str(doc.id))
    except Exception:
        logger.exception("could not enqueue ingestion for %s", doc.id)
        doc.status = "failed"
        doc.error = QUEUE_FAILED
        session.commit()
    # pick up status written by an eager/fast worker, unless it was deleted meanwhile
    if session.scalar(select(Document.id).where(Document.id == doc.id)) is not None:
        session.refresh(doc)


def remove_document(session: Session, store: storage.ObjectStore, doc: Document) -> None:
    """Delete chunks, the row, and the stored object unless another row shares it."""
    tasks.delete_chunks(doc)
    key, doc_id = doc.storage_key, doc.id
    session.delete(doc)
    session.commit()
    if not key:
        return
    shared = session.scalar(
        select(Document.id).where(Document.storage_key == key, Document.id != doc_id).limit(1)
    )
    if shared is not None:
        return
    try:
        store.delete(key)
    except Exception:
        logger.exception("could not delete stored object %s", key)
