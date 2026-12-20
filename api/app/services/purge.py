"""30-day session expiry predicates and advisory-lock-guarded background purge (M9)."""

from __future__ import annotations

import asyncio
import logging
import os
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, or_, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Session

logger = logging.getLogger(__name__)

PURGE_ADVISORY_LOCK_KEY = 70492161
DEFAULT_SESSION_TTL_DAYS = 30
DEFAULT_PURGE_INTERVAL_S = 3600
STARTUP_PURGE_DELAY_S = 10.0


def session_ttl_days() -> int:
    raw = os.environ.get("SESSION_TTL_DAYS", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed > 0:
                return parsed
        except ValueError:
            pass
    return DEFAULT_SESSION_TTL_DAYS


def purge_interval_s() -> int:
    raw = os.environ.get("PURGE_INTERVAL_S", "").strip()
    if raw:
        try:
            parsed = int(raw)
            if parsed >= 60:
                return parsed
        except ValueError:
            pass
    return DEFAULT_PURGE_INTERVAL_S


def default_expires_at(now: datetime | None = None) -> datetime:
    """Return the 30-day expiry timestamp for a newly created session."""
    base = now if now is not None else datetime.now(UTC)
    return base + timedelta(days=session_ttl_days())


def not_expired_clause(now: datetime | None = None) -> Any:
    """SQLAlchemy WHERE predicate treating expired sessions as gone on every read."""
    cutoff = now if now is not None else datetime.now(UTC)
    return or_(Session.expires_at.is_(None), Session.expires_at > cutoff)


async def purge_expired_sessions(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    now: datetime | None = None,
) -> int | None:
    """Delete expired sessions under pg_try_advisory_xact_lock; returns count or None if locked.

    The lock belongs to the transaction, so however the purge ends it cannot stay behind on a
    pooled connection.
    """
    cutoff = now if now is not None else datetime.now(UTC)
    async with session_factory() as db, db.begin():
        locked = bool(
            (
                await db.execute(
                    text("SELECT pg_try_advisory_xact_lock(:key)"),
                    {"key": PURGE_ADVISORY_LOCK_KEY},
                )
            ).scalar_one()
        )
        if not locked:
            return None

        res = await db.execute(
            delete(Session).where(
                Session.expires_at.is_not(None),
                Session.expires_at <= cutoff,
            )
        )
        return int(res.rowcount or 0)


class PurgeScheduler:
    """Runs the expired-session purge soon after startup, then at most once per interval.

    Render Free stops the process after 15 idle minutes, so the loop alone may never reach
    its hourly tick; requests also `kick` it (without waiting for it).
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        *,
        interval_s: int | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._session_factory = session_factory
        self._interval_s = max(60, interval_s if interval_s is not None else purge_interval_s())
        self._clock = clock
        self._last_started_at: float | None = None

    def _claim_if_due(self) -> bool:
        now = self._clock()
        if self._last_started_at is not None and now - self._last_started_at < self._interval_s:
            return False
        self._last_started_at = now
        return True

    async def _purge(self) -> None:
        try:
            removed = await purge_expired_sessions(self._session_factory)
            if removed:
                logger.info("Purged %d expired sessions", removed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Expired-session purge failed (%s)", type(exc).__name__)

    def kick(self, background_tasks: set[asyncio.Task[Any]]) -> None:
        """Start a purge in the background if one is due; never blocks the caller."""
        if not self._claim_if_due():
            return
        task = asyncio.create_task(self._purge())
        background_tasks.add(task)
        task.add_done_callback(background_tasks.discard)

    @staticmethod
    def kick_from(app_state: Any) -> None:
        """Opportunistic purge from a request handler (no-op when the app has no purger)."""
        purger = getattr(app_state, "purger", None)
        if purger is not None:
            purger.kick(app_state.background_tasks)

    async def run_loop(self, *, initial_delay_s: float = STARTUP_PURGE_DELAY_S) -> None:
        await asyncio.sleep(max(0.0, initial_delay_s))
        while True:
            if self._claim_if_due():
                await self._purge()
            await asyncio.sleep(self._interval_s)
