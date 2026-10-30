import hashlib
import logging
import re
import unicodedata
import uuid
from collections.abc import Callable
from datetime import datetime
from pathlib import PurePosixPath
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app import storage
from app.config import get_settings
from app.db import get_db
from app.deps import Principal, get_principal, require_owner
from app.ingest import fetch
from app.ingest.parsers import SUPPORTED_EXTENSIONS
from app.ingest.upload import InvalidUpload, UploadTooLarge, read_multipart_file
from app.models import Document
from app.worker import tasks

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/documents", tags=["documents"])

Fetcher = Callable[[str, int], tuple[bytes, str]]

_MEDIA_TYPE_EXT = {
    "text/html": ".html",
    "application/xhtml+xml": ".html",
    "application/pdf": ".pdf",
    "text/plain": ".txt",
    "text/markdown": ".md",
}
_UNSAFE_CHARS = re.compile(r"[^A-Za-z0-9._-]")
_MULTIPART_OVERHEAD = 64 * 1024  # boundaries + part headers allowed on top of the file


class DocumentOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    workspace: str
    title: str
    source_type: str
    source_uri: str | None
    status: str
    error: str | None
    created_at: datetime


class UrlIngestRequest(BaseModel):
    url: str = Field(min_length=1, max_length=2048)


def max_upload_bytes() -> int:
    return get_settings().max_upload_bytes


def get_fetcher() -> Fetcher:
    return fetch.fetch_url


def get_store() -> storage.ObjectStore:
    return storage.get_object_store()


def sanitize_filename(name: str | None) -> str:
    """Display-only basename: no directories, control chars or exotic characters."""
    base = re.split(r"[\\/]", name or "")[-1]
    base = unicodedata.normalize("NFKC", base)
    base = _UNSAFE_CHARS.sub("_", base).lstrip(".")
    base = re.sub(r"_{2,}", "_", base)
    path = PurePosixPath(base)
    stem, suffix = path.stem[:200], path.suffix[:16].lower()
    return f"{stem or 'upload'}{suffix}"


def _create_document(
    session: Session,
    store: storage.ObjectStore,
    principal: Principal,
    data: bytes,
    *,
    ext: str,
    title: str,
    source_type: str,
    source_uri: str,
) -> tuple[Document, bool]:
    """Store + insert + enqueue, or return the existing document for identical bytes."""
    digest = hashlib.sha256(data).hexdigest()
    lookup = select(Document).where(
        Document.workspace == principal.workspace, Document.content_hash == digest
    )
    existing = session.scalars(lookup).first()
    if existing is not None and existing.status != "failed":
        return existing, False

    key = f"{principal.workspace}/{digest}{ext}"
    store.put(key, data)
    if existing is not None:  # earlier attempt failed: retry it under the same id
        existing.status, existing.error = "pending", None
        existing.storage_key = key
        session.commit()
        _enqueue(session, existing)
        return existing, True
    doc = Document(
        workspace=principal.workspace,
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

    _enqueue(session, doc)
    return doc, True


def _enqueue(session: Session, doc: Document) -> None:
    try:
        tasks.ingest_document.delay(str(doc.id))
    except Exception:
        logger.exception("could not enqueue ingestion for %s", doc.id)
        doc.status = "failed"
        doc.error = "Could not queue ingestion"
        session.commit()
    # pick up status written by an eager/fast worker, unless it was deleted meanwhile
    if session.scalar(select(Document.id).where(Document.id == doc.id)) is not None:
        session.refresh(doc)


def _remove_document(session: Session, store: storage.ObjectStore, doc: Document) -> None:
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


_UPLOAD_OPENAPI: dict[str, Any] = {
    "requestBody": {
        "required": True,
        "content": {
            "multipart/form-data": {
                "schema": {
                    "type": "object",
                    "required": ["file"],
                    "properties": {"file": {"type": "string", "format": "binary"}},
                }
            }
        },
    }
}


@router.post(
    "",
    response_model=DocumentOut,
    status_code=status.HTTP_202_ACCEPTED,
    openapi_extra=_UPLOAD_OPENAPI,
)
async def upload_document(
    request: Request,
    response: Response,
    principal: Annotated[Principal, Depends(require_owner)],
    session: Annotated[Session, Depends(get_db)],
    store: Annotated[storage.ObjectStore, Depends(get_store)],
) -> Document:
    """Multipart upload (field ``file``), read as a bounded stream (never spooled)."""
    limit = max_upload_bytes()
    body_limit = limit + _MULTIPART_OVERHEAD
    too_large = HTTPException(
        status.HTTP_413_CONTENT_TOO_LARGE, f"File exceeds the {limit}-byte upload limit"
    )
    declared = request.headers.get("content-length", "")
    if declared.isdigit() and int(declared) > body_limit:
        raise too_large  # fail fast; the stream below is still capped independently

    try:
        raw_name, data = await read_multipart_file(
            request.headers.get("content-type", ""),
            request.stream(),
            max_file_bytes=limit,
            max_body_bytes=body_limit,
        )
    except UploadTooLarge:
        raise too_large from None
    except InvalidUpload as exc:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, str(exc)) from exc

    filename = sanitize_filename(raw_name)
    ext = PurePosixPath(filename).suffix
    if ext not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            f"Unsupported file type {ext or '(none)'!r}; allowed: "
            + ", ".join(sorted(SUPPORTED_EXTENSIONS)),
        )

    doc, created = await run_in_threadpool(
        _create_document,
        session,
        store,
        principal,
        data,
        ext=ext,
        title=PurePosixPath(filename).stem,
        source_type="upload",
        source_uri=filename,
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return doc


@router.post("/url", response_model=DocumentOut, status_code=status.HTTP_202_ACCEPTED)
def ingest_url(
    body: UrlIngestRequest,
    response: Response,
    principal: Annotated[Principal, Depends(require_owner)],
    session: Annotated[Session, Depends(get_db)],
    store: Annotated[storage.ObjectStore, Depends(get_store)],
    fetcher: Annotated[Fetcher, Depends(get_fetcher)],
) -> Document:
    url = body.url.strip()
    try:
        data, media_type = fetcher(url, get_settings().max_fetch_bytes)
    except fetch.UnsafeURL as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"URL rejected: {exc}") from exc
    except fetch.FetchError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Could not fetch URL: {exc}") from exc

    ext = _MEDIA_TYPE_EXT.get(media_type)
    if ext is None:  # fetcher contract violated; never store unknown types
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"Unsupported content type {media_type}")
    previous = session.scalars(
        select(Document).where(
            Document.workspace == principal.workspace,
            Document.source_type == "url",
            Document.source_uri == url,
        )
    ).first()
    if previous is not None and previous.content_hash != hashlib.sha256(data).hexdigest():
        _remove_document(session, store, previous)  # page changed: replace the old version
    doc, created = _create_document(
        session,
        store,
        principal,
        data,
        ext=ext,
        title=url,
        source_type="url",
        source_uri=url,
    )
    if not created:
        response.status_code = status.HTTP_200_OK
    return doc


def _get_owned(session: Session, principal: Principal, document_id: uuid.UUID) -> Document:
    doc = session.get(Document, document_id)
    if doc is None or doc.workspace != principal.workspace:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Document not found")
    return doc


@router.get("", response_model=list[DocumentOut])
def list_documents(
    principal: Annotated[Principal, Depends(get_principal)],
    session: Annotated[Session, Depends(get_db)],
) -> list[Document]:
    stmt = (
        select(Document)
        .where(Document.workspace == principal.workspace)
        .order_by(Document.created_at.desc())
    )
    return list(session.scalars(stmt))


@router.get("/{document_id}", response_model=DocumentOut)
def get_document(
    document_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    session: Annotated[Session, Depends(get_db)],
) -> Document:
    return _get_owned(session, principal, document_id)


@router.delete("/{document_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_document(
    document_id: uuid.UUID,
    principal: Annotated[Principal, Depends(require_owner)],
    session: Annotated[Session, Depends(get_db)],
    store: Annotated[storage.ObjectStore, Depends(get_store)],
) -> None:
    _remove_document(session, store, _get_owned(session, principal, document_id))
