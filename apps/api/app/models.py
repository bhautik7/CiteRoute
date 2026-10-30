import uuid
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, String, Text, Uuid
from sqlalchemy.orm import Mapped, mapped_column

from app.db import Base

DocumentStatus = Literal["pending", "processing", "ready", "failed"]
MessageStatus = Literal["complete", "incomplete", "truncated"]


def _now() -> datetime:
    return datetime.now(UTC)


class Document(Base):
    __tablename__ = "documents"
    # Dedupe: one document per (workspace, sha256 of the raw bytes).
    __table_args__ = (
        Index("uq_documents_workspace_content_hash", "workspace", "content_hash", unique=True),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workspace: Mapped[str] = mapped_column(String(32), index=True)
    title: Mapped[str] = mapped_column(String(512))
    source_type: Mapped[str] = mapped_column(String(32))
    source_uri: Mapped[str | None] = mapped_column(Text, default=None)
    content_hash: Mapped[str] = mapped_column(String(128), index=True)
    storage_key: Mapped[str | None] = mapped_column(String(256), default=None)
    status: Mapped[DocumentStatus] = mapped_column(String(16), default="pending")
    error: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class ChatSession(Base):
    __tablename__ = "chat_sessions"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    workspace: Mapped[str] = mapped_column(String(32), index=True)
    # Principal.subject: "owner", or a demo visitor's random id (sessions are per visitor)
    owner_subject: Mapped[str] = mapped_column(String(64), index=True, server_default="owner")
    title: Mapped[str | None] = mapped_column(String(512), default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    session_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("chat_sessions.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[str] = mapped_column(String(16))
    content: Mapped[str] = mapped_column(Text)
    # complete | incomplete (stream failed or client left) | truncated (model stopped early)
    status: Mapped[MessageStatus] = mapped_column(
        String(16), default="complete", server_default="complete"
    )
    # assistant answers: JSON list of the citation payloads streamed with the answer
    citations: Mapped[str | None] = mapped_column(Text, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)


class RouteLog(Base):
    __tablename__ = "route_logs"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    message_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("messages.id", ondelete="CASCADE"), index=True
    )
    tier: Mapped[str] = mapped_column(String(16))
    score: Mapped[float] = mapped_column(Float)
    model: Mapped[str] = mapped_column(String(128))
    latency_ms: Mapped[int] = mapped_column(Integer)
    tokens_in: Mapped[int] = mapped_column(Integer)
    tokens_out: Mapped[int] = mapped_column(Integer)
    est_cost: Mapped[float] = mapped_column(Float)
