from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, event, select, text, update

from app.models import Session
from app.services.admission import SessionAdmission
from app.services.journal import SessionAuthError, SessionNotFoundError
from app.services.owner import hash_owner_key
from app.services.purge import (
    PURGE_ADVISORY_LOCK_KEY,
    PurgeScheduler,
    default_expires_at,
    purge_expired_sessions,
)
from tests.services._db_helpers import neon_session_factory


async def _cleanup_sessions(factory, sids: list[uuid.UUID]) -> None:
    if not sids:
        return
    async with factory() as db, db.begin():
        await db.execute(delete(Session).where(Session.id.in_(sids)))


async def test_admission_in_process_cap_reacquire_and_sync_or_async_release() -> None:
    admission = SessionAdmission(max_live_sessions=1, session_factory=None)
    sid_a = str(uuid.uuid4())
    sid_b = str(uuid.uuid4())
    owner = hash_owner_key("owner-a")

    assert await admission.acquire(sid_a, owner) is True
    # Reconnect / second tab for same session is permitted.
    assert await admission.acquire(sid_a, owner) is True
    # Distinct session blocked at cap=1.
    assert await admission.acquire(sid_b, owner) is False

    # Synchronous release works without warning or await.
    admission.release(sid_a)
    assert await admission.acquire(sid_b, owner) is True

    # Awaitable release also works cleanly.
    await admission.release(sid_b)
    assert await admission.acquire(sid_a, owner) is True


async def test_admission_db_live_check_stale_recovery_and_per_owner_cap() -> None:
    created: list[uuid.UUID] = []
    now = datetime.now(UTC)

    async with neon_session_factory() as (_, factory):
        try:
            fresh_other = uuid.uuid4()
            candidate_y = uuid.uuid4()
            same_owner_z = uuid.uuid4()
            created.extend([fresh_other, candidate_y, same_owner_z])

            async with factory() as db, db.begin():
                db.add_all(
                    [
                        Session(
                            id=fresh_other,
                            owner_key_hash=hash_owner_key("owner-x"),
                            status="live",
                            updated_at=now,
                            expires_at=now + timedelta(days=30),
                        ),
                        Session(
                            id=candidate_y,
                            owner_key_hash=hash_owner_key("owner-y"),
                            status="consented",
                            updated_at=now,
                            expires_at=now + timedelta(days=30),
                        ),
                        Session(
                            id=same_owner_z,
                            owner_key_hash=hash_owner_key("owner-x"),
                            status="consented",
                            updated_at=now,
                            expires_at=now + timedelta(days=30),
                        ),
                    ]
                )

            # Fresh DB live session blocks at max_live_sessions=1.
            admission_one = SessionAdmission(
                max_live_sessions=1, session_factory=factory, stale_after_s=120
            )
            owner_x = hash_owner_key("owner-x")
            owner_y = hash_owner_key("owner-y")
            assert await admission_one.acquire(str(candidate_y), owner_y) is False

            # Even with max_live_sessions=2, same owner cannot hold two live sessions.
            admission_two = SessionAdmission(
                max_live_sessions=2, session_factory=factory, stale_after_s=120
            )
            assert await admission_two.acquire(str(same_owner_z), owner_x) is False

            # Age fresh_other beyond stale_after_s -> recovered to paused, freeing slot.
            async with factory() as db, db.begin():
                await db.execute(
                    update(Session)
                    .where(Session.id == fresh_other)
                    .values(updated_at=now - timedelta(seconds=600))
                )

            assert await admission_one.acquire(str(candidate_y), owner_y) is True
            admission_one.release(str(candidate_y))

            async with factory() as db:
                recovered = (
                    await db.execute(select(Session).where(Session.id == fresh_other))
                ).scalar_one()
                assert recovered.status == "paused"

            # Rejected acquire after pre-attach reverts rejected session from live -> paused.
            assert await admission_one.acquire(str(fresh_other), owner_x) is True
            async with factory() as db, db.begin():
                row_y = (
                    await db.execute(select(Session).where(Session.id == candidate_y))
                ).scalar_one()
                row_y.status = "live"
                row_y.updated_at = now
            assert await admission_one.acquire(str(candidate_y), owner_y) is False
            admission_one.release(str(fresh_other))
            async with factory() as db:
                reverted_y = (
                    await db.execute(select(Session).where(Session.id == candidate_y))
                ).scalar_one()
                assert reverted_y.status == "paused"
        finally:
            await _cleanup_sessions(factory, created)


async def test_admission_refuses_a_wrong_owner_or_unknown_id_without_touching_any_row() -> None:
    created: list[uuid.UUID] = []
    now = datetime.now(UTC)

    async with neon_session_factory() as (_, factory):
        try:
            busy = uuid.uuid4()
            victim = uuid.uuid4()
            stale = uuid.uuid4()
            created.extend([busy, victim, stale])
            async with factory() as db, db.begin():
                db.add_all(
                    [
                        Session(
                            id=busy,
                            owner_key_hash=hash_owner_key("owner-busy"),
                            status="live",
                            updated_at=now,
                            expires_at=now + timedelta(days=30),
                        ),
                        Session(
                            id=victim,
                            owner_key_hash=hash_owner_key("owner-victim"),
                            status="live",
                            updated_at=now,
                            expires_at=now + timedelta(days=30),
                        ),
                        Session(
                            id=stale,
                            owner_key_hash=hash_owner_key("owner-stale"),
                            status="live",
                            updated_at=now - timedelta(seconds=600),
                            expires_at=now + timedelta(days=30),
                        ),
                    ]
                )

            async def statuses() -> dict[uuid.UUID, str]:
                async with factory() as db:
                    rows = (
                        await db.execute(
                            select(Session.id, Session.status).where(Session.id.in_(created))
                        )
                    ).all()
                return {r.id: r.status for r in rows}

            admission = SessionAdmission(
                max_live_sessions=1, session_factory=factory, stale_after_s=120
            )
            victim_owner = hash_owner_key("owner-victim")
            with pytest.raises(SessionAuthError):
                await admission.acquire(str(victim), hash_owner_key("attacker"))
            for unknown_id in (str(victim).upper(), victim.hex, "not-a-uuid", str(uuid.uuid4())):
                with pytest.raises(SessionNotFoundError):
                    await admission.acquire(unknown_id, victim_owner)
            assert admission.active_count == 0
            assert await statuses() == {busy: "live", victim: "live", stale: "live"}

            # The real owner still gets the normal capacity handling.
            assert await admission.acquire(str(victim), victim_owner) is False
            assert await statuses() == {busy: "live", victim: "paused", stale: "paused"}
        finally:
            await _cleanup_sessions(factory, created)


async def test_an_interrupted_purge_never_leaves_its_lock_behind() -> None:
    async with neon_session_factory() as (engine, factory):

        def _interrupt_release(_conn, _cursor, statement, *_args) -> None:  # type: ignore[no-untyped-def]
            if "advisory_unlock" in statement:
                raise RuntimeError("interrupted while releasing the purge lock")

        event.listen(engine.sync_engine, "before_cursor_execute", _interrupt_release)
        try:
            with contextlib.suppress(RuntimeError):
                await purge_expired_sessions(factory)
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", _interrupt_release)

        async with factory() as db:
            held = (
                await db.execute(
                    text(
                        "SELECT count(*) FROM pg_locks "
                        "WHERE locktype = 'advisory' AND objid = :key AND granted"
                    ),
                    {"key": PURGE_ADVISORY_LOCK_KEY},
                )
            ).scalar_one()
        assert held == 0


async def test_purge_deletes_only_expired_sessions_and_respects_advisory_lock() -> None:
    now = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
    assert default_expires_at(now) == now + timedelta(days=30)

    created: list[uuid.UUID] = []
    real_now = datetime.now(UTC)

    async with neon_session_factory() as (engine, factory):
        try:
            expired_sid = uuid.uuid4()
            active_sid = uuid.uuid4()
            created.extend([expired_sid, active_sid])

            async with factory() as db, db.begin():
                db.add_all(
                    [
                        Session(
                            id=expired_sid,
                            owner_key_hash=hash_owner_key("purge-owner"),
                            status="ready",
                            expires_at=real_now - timedelta(minutes=5),
                        ),
                        Session(
                            id=active_sid,
                            owner_key_hash=hash_owner_key("purge-owner"),
                            status="ready",
                            expires_at=real_now + timedelta(days=10),
                        ),
                    ]
                )

            # While another transaction holds the advisory lock, purge skips cleanly.
            async with engine.begin() as holder_conn:
                got_lock = (
                    await holder_conn.execute(
                        text("SELECT pg_try_advisory_xact_lock(:key)"),
                        {"key": PURGE_ADVISORY_LOCK_KEY},
                    )
                ).scalar_one()
                assert got_lock is True
                skipped = await purge_expired_sessions(factory)
                assert skipped is None

            # Once lock is released, purge deletes expired_sid and keeps active_sid.
            deleted_count = await purge_expired_sessions(factory)
            assert deleted_count is not None and deleted_count >= 1

            async with factory() as db:
                remaining = (
                    (await db.execute(select(Session.id).where(Session.id.in_(created))))
                    .scalars()
                    .all()
                )
            assert remaining == [active_sid]
        finally:
            await _cleanup_sessions(factory, created)


async def test_purge_loop_runs_soon_after_startup_not_an_hour_later() -> None:
    # Render Free stops the process after 15 idle minutes, so an hour-first loop never purges.
    async with neon_session_factory() as (_, factory):
        sid = uuid.uuid4()
        try:
            async with factory() as db, db.begin():
                db.add(
                    Session(
                        id=sid,
                        owner_key_hash=hash_owner_key("purge-owner"),
                        status="ready",
                        expires_at=datetime.now(UTC) - timedelta(minutes=5),
                    )
                )
            loop_task = asyncio.create_task(PurgeScheduler(factory).run_loop(initial_delay_s=0.0))
            try:
                deadline = asyncio.get_running_loop().time() + 10.0
                gone = False
                while not gone and asyncio.get_running_loop().time() < deadline:
                    async with factory() as db:
                        gone = (
                            await db.execute(select(Session.id).where(Session.id == sid))
                        ).scalar_one_or_none() is None
                    if not gone:
                        await asyncio.sleep(0.2)
            finally:
                loop_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await loop_task
            assert gone
        finally:
            await _cleanup_sessions(factory, [sid])
