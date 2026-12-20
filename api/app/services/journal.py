"""Epoch-fenced Postgres session journal implementing app.core.ports.Journal."""

from __future__ import annotations

import hmac
import logging
import uuid
from datetime import UTC, datetime
from typing import Any, Literal, cast

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.ports import StaleEpochError
from app.core.types import (
    Cursor,
    EchoMode,
    InterviewPlan,
    SessionSnapshot,
    SessionStatus,
    TurnRecord,
)
from app.models import Event, Session, Turn

_ATTACHABLE_STATUSES = frozenset({"consented", "live", "paused"})
_TERMINAL_STATUSES = frozenset({"analyzing", "ready", "failed", "abandoned"})
_CAS_MAX_ATTEMPTS = 3

logger = logging.getLogger(__name__)


class SessionNotFoundError(LookupError):
    """Session does not exist, has an invalid UUID, or has expired."""


class SessionAuthError(PermissionError):
    """Owner key does not match or recording consent has not been given."""


class SessionNotLiveError(RuntimeError):
    """Session status is not attachable (must be consented, live, or paused)."""


def _parse_uuid(raw_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw_id)
    except (ValueError, TypeError) as exc:
        raise SessionNotFoundError(f"Invalid session id: {raw_id!r}") from exc


def _turn_to_record(row: Turn) -> TurnRecord:
    return TurnRecord(
        seq=row.seq,
        role=cast(Literal["interviewer", "candidate"], row.role),
        text=row.text,
        spoken_text=row.spoken_text,
        interrupted=row.interrupted,
        delivery_state=row.delivery_state,
        topic_id=row.topic_id,
        decision=cast(Any, row.decision),
        segment_ids=list(row.segment_ids or []),
        audio_ms=row.audio_ms,
        latency=dict(row.latency or {}),
        created_at=row.created_at,
    )


class PostgresJournal:
    """Durable Postgres implementation of the Journal port."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._env = "prod" if settings.env == "production" else "local"

    @property
    def env_tag(self) -> str:
        return self._env

    async def _ignore_if_ended_else_raise(
        self, db: AsyncSession, sid: uuid.UUID, epoch: int, now: datetime, write: str
    ) -> None:
        """Called when a fenced UPDATE matched nothing: a superseded epoch still raises, but a
        late write from the current connection after the session ended is dropped."""
        row = (
            await db.execute(
                select(Session.connection_epoch, Session.status, Session.expires_at).where(
                    Session.id == sid
                )
            )
        ).first()
        if (
            row is not None
            and (row.expires_at is None or row.expires_at > now)
            and row.connection_epoch == epoch
            and row.status in _TERMINAL_STATUSES
        ):
            logger.info("Ignored late %s on %s session", write, row.status)
            return
        raise StaleEpochError(f"Stale epoch {epoch} for session {sid}.")

    async def attach(self, session_id: str, owner_key_hash: str) -> SessionSnapshot:
        """Verify owner, consent, status, and expiry; CAS-bump epoch; mark live; return snapshot."""
        sid = _parse_uuid(session_id)

        for _ in range(_CAS_MAX_ATTEMPTS):
            now = datetime.now(UTC)
            async with self._session_factory() as db, db.begin():
                row = (
                    await db.execute(select(Session).where(Session.id == sid))
                ).scalar_one_or_none()
                if row is None or (row.expires_at is not None and row.expires_at <= now):
                    raise SessionNotFoundError("Session not found.")

                if not hmac.compare_digest(row.owner_key_hash, owner_key_hash):
                    raise SessionAuthError("Owner key mismatch.")

                consent = row.consent or {}
                if not consent.get("recording"):
                    raise SessionAuthError("Recording consent is required.")

                if row.status not in _ATTACHABLE_STATUSES or row.plan is None:
                    raise SessionNotLiveError(f"Session in status {row.status!r} cannot attach.")

                observed_epoch = row.connection_epoch
                was_resumed = row.status in {"live", "paused"}

                cas_stmt = (
                    update(Session)
                    .where(
                        Session.id == sid,
                        Session.connection_epoch == observed_epoch,
                        Session.status.in_(_ATTACHABLE_STATUSES),
                        or_(Session.expires_at.is_(None), Session.expires_at > now),
                    )
                    .values(
                        connection_epoch=Session.connection_epoch + 1,
                        status="live",
                        started_at=func.coalesce(Session.started_at, now),
                        updated_at=now,
                    )
                    .returning(Session.connection_epoch)
                )
                new_epoch = (await db.execute(cas_stmt)).scalar_one_or_none()
                if new_epoch is None:
                    # Another concurrent attach won the CAS; retry with fresh state.
                    continue

                db.add(
                    Event(
                        session_id=sid,
                        type="connect",
                        payload={"epoch": int(new_epoch), "resumed": was_resumed},
                        env=self._env,
                    )
                )

                turn_rows = (
                    (
                        await db.execute(
                            select(Turn).where(Turn.session_id == sid).order_by(Turn.seq.asc())
                        )
                    )
                    .scalars()
                    .all()
                )

                plan = InterviewPlan.model_validate(row.plan)
                cursor = Cursor.model_validate(row.cursor) if row.cursor else Cursor()
                prefs = dict(row.prefs or {})
                raw_duration = int(prefs.get("duration_min") or 5)
                limit_s = min(max(raw_duration, 1), self._settings.max_session_minutes) * 60
                echo_mode: EchoMode | None = (
                    cast(EchoMode, row.echo_mode)
                    if row.echo_mode in {"headset", "speakers"}
                    else None
                )

                return SessionSnapshot(
                    id=str(row.id),
                    status="live",
                    epoch=int(new_epoch),
                    plan=plan,
                    cursor=cursor,
                    turns=[_turn_to_record(t) for t in turn_rows],
                    prefs=prefs,
                    echo_mode=echo_mode,
                    limit_s=limit_s,
                )

        raise StaleEpochError(f"Could not acquire connection epoch for session {session_id}.")

    async def upsert_turn(self, session_id: str, epoch: int, turn: TurnRecord) -> None:
        """Idempotently upsert on (session_id, seq); raises StaleEpochError on stale epoch."""
        sid = _parse_uuid(session_id)
        now = datetime.now(UTC)

        deduped_segments = list(dict.fromkeys(turn.segment_ids)) if turn.segment_ids else None
        latency_payload = dict(turn.latency) if turn.latency else None

        async with self._session_factory() as db, db.begin():
            row = (
                await db.execute(
                    select(Session.connection_epoch, Session.status, Session.expires_at)
                    .where(Session.id == sid)
                    .with_for_update()
                )
            ).first()
            if (
                row is None
                or (row.expires_at is not None and row.expires_at <= now)
                or row.connection_epoch != epoch
            ):
                raise StaleEpochError(f"Stale epoch {epoch} for session {session_id}.")
            if row.status in _TERMINAL_STATUSES:
                logger.info("Ignored late turn write on %s session", row.status)
                return

            stmt = pg_insert(Turn).values(
                session_id=sid,
                seq=turn.seq,
                role=turn.role,
                text=turn.text,
                spoken_text=turn.spoken_text,
                interrupted=turn.interrupted,
                delivery_state=turn.delivery_state,
                topic_id=turn.topic_id,
                decision=turn.decision,
                segment_ids=deduped_segments,
                audio_ms=turn.audio_ms,
                latency=latency_payload,
            )

            if latency_payload is not None:
                merged_latency: Any = func.coalesce(
                    Turn.latency,
                    func.cast("{}", JSONB),
                ).op("||")(stmt.excluded.latency)
            else:
                merged_latency = Turn.latency

            upsert = stmt.on_conflict_do_update(
                index_elements=[Turn.session_id, Turn.seq],
                set_={
                    "role": stmt.excluded.role,
                    "text": stmt.excluded.text,
                    "spoken_text": stmt.excluded.spoken_text,
                    "interrupted": stmt.excluded.interrupted,
                    "delivery_state": stmt.excluded.delivery_state,
                    "topic_id": stmt.excluded.topic_id,
                    "decision": stmt.excluded.decision,
                    "segment_ids": stmt.excluded.segment_ids,
                    "audio_ms": stmt.excluded.audio_ms,
                    "latency": merged_latency,
                },
            )
            await db.execute(upsert)
            await db.execute(update(Session).where(Session.id == sid).values(updated_at=now))

    async def save_cursor(self, session_id: str, epoch: int, cursor: Cursor) -> None:
        """Persist cursor and active_seconds fenced by connection_epoch."""
        sid = _parse_uuid(session_id)
        now = datetime.now(UTC)

        async with self._session_factory() as db, db.begin():
            res = await db.execute(
                update(Session)
                .where(
                    Session.id == sid,
                    Session.connection_epoch == epoch,
                    Session.status.not_in(_TERMINAL_STATUSES),
                    or_(Session.expires_at.is_(None), Session.expires_at > now),
                )
                .values(
                    cursor=cursor.model_dump(mode="json"),
                    active_seconds=max(0, int(cursor.active_elapsed_s)),
                    updated_at=now,
                )
            )
            if (res.rowcount or 0) == 0:
                await self._ignore_if_ended_else_raise(db, sid, epoch, now, "cursor save")

    async def set_status(
        self,
        session_id: str,
        epoch: int,
        status: SessionStatus,
        end_reason: str | None = None,
    ) -> None:
        """Update session status (and optional end_reason) fenced by connection_epoch."""
        sid = _parse_uuid(session_id)
        now = datetime.now(UTC)

        values: dict[str, Any] = {
            "status": status,
            "updated_at": now,
        }
        if end_reason is not None:
            values["end_reason"] = end_reason
        if status in _TERMINAL_STATUSES:
            values["ended_at"] = func.coalesce(Session.ended_at, now)

        async with self._session_factory() as db, db.begin():
            res = await db.execute(
                update(Session)
                .where(
                    Session.id == sid,
                    Session.connection_epoch == epoch,
                    Session.status.not_in(_TERMINAL_STATUSES),
                    or_(Session.expires_at.is_(None), Session.expires_at > now),
                )
                .values(**values)
            )
            if (res.rowcount or 0) == 0:
                await self._ignore_if_ended_else_raise(db, sid, epoch, now, "status write")

    async def record_event(
        self,
        session_id: str | None,
        type_: str,
        payload: dict[str, Any],
    ) -> None:
        """Persist a structured telemetry event tagged with local/prod env."""
        sid = _parse_uuid(session_id) if session_id is not None else None
        async with self._session_factory() as db, db.begin():
            db.add(
                Event(
                    session_id=sid,
                    type=type_,
                    payload=payload,
                    env=self._env,
                )
            )
