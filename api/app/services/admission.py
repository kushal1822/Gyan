"""Live-session admission guard with DB live check and stale-live recovery."""

from __future__ import annotations

import asyncio
import hmac
import uuid
from collections.abc import Generator
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Session
from app.services.journal import SessionAuthError, SessionNotFoundError

DEFAULT_STALE_LIVE_AFTER_S = 300


class _DoneAwaitable:
    """Allows `release(sid)` to work identically whether awaited or called synchronously."""

    def __await__(self) -> Generator[None]:
        if False:
            yield
        return None


class SessionAdmission:
    """Caps concurrent live sessions across in-process memory and Postgres `live` rows."""

    def __init__(
        self,
        *,
        max_live_sessions: int = 1,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        stale_after_s: int = DEFAULT_STALE_LIVE_AFTER_S,
    ) -> None:
        self._max_live_sessions = max(1, int(max_live_sessions))
        self._session_factory = session_factory
        self._stale_after_s = max(1, int(stale_after_s))
        self._active: set[str] = set()
        self._lock = asyncio.Lock()

    @property
    def active_count(self) -> int:
        return len(self._active)

    async def recover_stale_live(self) -> int:
        """Mark stale DB `live` sessions not held by this process as `paused`."""
        if self._session_factory is None:
            return 0
        now = datetime.now(UTC)
        stale_cutoff = now - timedelta(seconds=self._stale_after_s)
        active_uuids = self._active_uuids()

        async with self._session_factory() as db, db.begin():
            stmt = (
                update(Session)
                .where(
                    Session.status == "live",
                    Session.updated_at < stale_cutoff,
                    ~Session.id.in_(active_uuids) if active_uuids else True,
                )
                .values(status="paused", updated_at=now)
            )
            res = await db.execute(stmt)
            return int(res.rowcount or 0)

    def _active_uuids(self) -> list[uuid.UUID]:
        parsed: list[uuid.UUID] = []
        for raw in self._active:
            try:
                parsed.append(uuid.UUID(raw))
            except ValueError:
                continue
        return parsed

    async def _revert_rejected_live(self, target_uuid: uuid.UUID) -> None:
        """If a caller (e.g. ws.py) called journal.attach before acquire, clear its phantom live."""
        if self._session_factory is None:
            return
        now = datetime.now(UTC)
        async with self._session_factory() as db, db.begin():
            await db.execute(
                update(Session)
                .where(Session.id == target_uuid, Session.status == "live")
                .values(status="paused", updated_at=now)
            )

    async def _check_owner(self, target_uuid: uuid.UUID, owner_key_hash: str) -> None:
        if self._session_factory is None:
            return
        async with self._session_factory() as db:
            stored = (
                await db.execute(select(Session.owner_key_hash).where(Session.id == target_uuid))
            ).scalar_one_or_none()
        if stored is None:
            raise SessionNotFoundError("Session not found.")
        if not hmac.compare_digest(stored, owner_key_hash):
            raise SessionAuthError("Owner key mismatch.")

    async def acquire(self, session_id: str, owner_key_hash: str) -> bool:
        """Reserve a live slot for session_id; returns False when at capacity.

        Only the session's owner (by canonical id) gets past the first check; an unknown id
        raises SessionNotFoundError and another owner's key SessionAuthError, before any row
        is touched.
        """
        try:
            target_uuid = uuid.UUID(session_id)
        except (ValueError, TypeError) as exc:
            raise SessionNotFoundError("Session not found.") from exc
        if str(target_uuid) != session_id:
            raise SessionNotFoundError("Session not found.")

        async with self._lock:
            await self._check_owner(target_uuid, owner_key_hash)

            if session_id in self._active:
                return True

            if len(self._active) >= self._max_live_sessions:
                await self._revert_rejected_live(target_uuid)
                return False

            if self._session_factory is not None:
                now = datetime.now(UTC)
                stale_cutoff = now - timedelta(seconds=self._stale_after_s)
                active_uuids = self._active_uuids()

                async with self._session_factory() as db, db.begin():
                    # Recover stale live rows left behind by a dead worker/restart.
                    recover_stmt = (
                        update(Session)
                        .where(
                            Session.status == "live",
                            Session.updated_at < stale_cutoff,
                            ~Session.id.in_(active_uuids) if active_uuids else True,
                        )
                        .values(status="paused", updated_at=now)
                    )
                    await db.execute(recover_stmt)

                    live_rows = (
                        await db.execute(
                            select(Session.id, Session.owner_key_hash).where(
                                Session.status == "live",
                                or_(Session.expires_at.is_(None), Session.expires_at > now),
                            )
                        )
                    ).all()

                    other_live_ids = {
                        str(r.id)
                        for r in live_rows
                        if str(r.id) != session_id and str(r.id) not in self._active
                    }
                    if len(self._active) + len(other_live_ids) >= self._max_live_sessions:
                        await db.execute(
                            update(Session)
                            .where(Session.id == target_uuid, Session.status == "live")
                            .values(status="paused", updated_at=now)
                        )
                        return False

                    # Enforce one active live session per owner key (M10).
                    for r in live_rows:
                        if r.id != target_uuid and r.owner_key_hash == owner_key_hash:
                            await db.execute(
                                update(Session)
                                .where(Session.id == target_uuid, Session.status == "live")
                                .values(status="paused", updated_at=now)
                            )
                            return False

            self._active.add(session_id)
            return True

    def release(self, session_id: str) -> _DoneAwaitable:
        """Release a held in-process live slot (safe to call with or without `await`)."""
        self._active.discard(session_id)
        return _DoneAwaitable()
