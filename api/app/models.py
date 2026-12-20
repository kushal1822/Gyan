"""SQLAlchemy 2 typed ORM models for Gyan."""

from __future__ import annotations

import uuid
from datetime import date, datetime
from enum import StrEnum
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    MetaData,
    Text,
    func,
)
from sqlalchemy import text as sa_text
from sqlalchemy.dialects.postgresql import ARRAY, JSONB, REAL
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

NAMING_CONVENTION: dict[str, str] = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    """Declarative base with deterministic constraint naming for Alembic."""

    metadata = MetaData(naming_convention=NAMING_CONVENTION)


class SessionStatus(StrEnum):
    DRAFT = "draft"
    PLANNED = "planned"
    CONSENTED = "consented"
    LIVE = "live"
    PAUSED = "paused"
    ANALYZING = "analyzing"
    READY = "ready"
    FAILED = "failed"
    ABANDONED = "abandoned"


class TurnRole(StrEnum):
    INTERVIEWER = "interviewer"
    CANDIDATE = "candidate"


_SESSION_STATUS_SQL = ", ".join(f"'{s.value}'" for s in SessionStatus)
_TURN_ROLE_SQL = ", ".join(f"'{r.value}'" for r in TurnRole)


class Session(Base):
    __tablename__ = "sessions"
    __table_args__ = (CheckConstraint(f"status IN ({_SESSION_STATUS_SQL})", name="status"),)

    id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), primary_key=True, default=uuid.uuid4
    )
    owner_key_hash: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    status: Mapped[str] = mapped_column(
        Text,
        nullable=False,
        default=SessionStatus.DRAFT.value,
        server_default=sa_text(f"'{SessionStatus.DRAFT.value}'"),
    )
    role_title: Mapped[str | None] = mapped_column(Text, nullable=True)
    resume_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    jd_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    jd_sha256: Mapped[str | None] = mapped_column(Text, nullable=True)
    prefs: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    plan: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    keyterms: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    consent: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    connection_epoch: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa_text("0")
    )
    cursor: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    echo_mode: Mapped[str | None] = mapped_column(Text, nullable=True)
    active_seconds: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa_text("0")
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    end_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )
    expires_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )

    turns: Mapped[list[Turn]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    report: Mapped[Report | None] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        passive_deletes=True,
        uselist=False,
    )
    events: Mapped[list[Event]] = relationship(
        back_populates="session",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class Turn(Base):
    __tablename__ = "turns"
    __table_args__ = (CheckConstraint(f"role IN ({_TURN_ROLE_SQL})", name="role"),)

    session_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    seq: Mapped[int] = mapped_column(Integer, primary_key=True)
    role: Mapped[str] = mapped_column(Text, nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    spoken_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    interrupted: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=False, server_default=sa_text("false")
    )
    delivery_state: Mapped[str | None] = mapped_column(Text, nullable=True)
    topic_id: Mapped[str | None] = mapped_column(Text, nullable=True)
    decision: Mapped[str | None] = mapped_column(Text, nullable=True)
    segment_ids: Mapped[list[str] | None] = mapped_column(ARRAY(Text), nullable=True)
    audio_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    latency: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    session: Mapped[Session] = relationship(back_populates="turns")


class TurnSegment(Base):
    """Side table enforcing per-session uniqueness of Gnani STT segment IDs.

    PostgreSQL GIN indexes on `turns.segment_ids` cannot enforce uniqueness or
    exclusion constraints, and a B-tree unique index on the array column only
    rejects identical whole arrays rather than overlapping elements. This side
    table (maintained by a DB trigger on `turns` in the migration) gives a true
    B-tree unique primary key over `(session_id, segment_id)` with cascade delete.
    """

    __tablename__ = "turn_segments"
    __table_args__ = (
        ForeignKeyConstraint(
            ["session_id", "turn_seq"],
            ["turns.session_id", "turns.seq"],
            ondelete="CASCADE",
            name="fk_turn_segments_turn",
        ),
        Index("ix_turn_segments_session_turn", "session_id", "turn_seq"),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), primary_key=True)
    segment_id: Mapped[str] = mapped_column(Text, primary_key=True)
    turn_seq: Mapped[int] = mapped_column(Integer, nullable=False)


class Report(Base):
    __tablename__ = "reports"

    session_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    status: Mapped[str] = mapped_column(
        Text, nullable=False, default="pending", server_default=sa_text("'pending'")
    )
    input_last_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    rubric_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    prompt_version: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempt: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa_text("0")
    )
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    model: Mapped[str | None] = mapped_column(Text, nullable=True)
    result: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    verified_ratio: Mapped[float | None] = mapped_column(REAL, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    session: Mapped[Session] = relationship(back_populates="report")


class Event(Base):
    """Structured telemetry events; must never store transcript or document text."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("sessions.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    type: Mapped[str] = mapped_column(Text, nullable=False, index=True)
    payload: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    env: Mapped[str] = mapped_column(
        Text, nullable=False, default="local", server_default=sa_text("'local'")
    )
    at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )

    session: Mapped[Session | None] = relationship(back_populates="events")


class DailyUsage(Base):
    """Persisted daily provider usage counters keyed by IST date and provider."""

    __tablename__ = "daily_usage"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    provider: Mapped[str] = mapped_column(Text, primary_key=True)
    requests: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa_text("0")
    )
    tokens: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa_text("0")
    )
    units: Mapped[int] = mapped_column(
        Integer, nullable=False, default=0, server_default=sa_text("0")
    )
