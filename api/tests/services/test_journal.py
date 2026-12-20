from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import delete, select

from app.core.ports import StaleEpochError
from app.core.types import Cursor, TurnRecord
from app.models import Event, Session, Turn
from app.services.journal import (
    PostgresJournal,
    SessionAuthError,
    SessionNotFoundError,
    SessionNotLiveError,
)
from app.services.owner import hash_owner_key
from tests.services._db_helpers import (
    make_sample_plan,
    make_test_settings,
    neon_session_factory,
)


async def _insert_session(
    factory,
    *,
    owner_key: str = "owner-1",
    status: str = "consented",
    recording_consent: bool = True,
    expires_at: datetime | None = None,
    with_plan: bool = True,
) -> uuid.UUID:
    sid = uuid.uuid4()
    plan = make_sample_plan().model_dump(mode="json") if with_plan else None
    async with factory() as db, db.begin():
        db.add(
            Session(
                id=sid,
                owner_key_hash=hash_owner_key(owner_key),
                status=status,
                role_title="Senior Backend Engineer",
                prefs={"duration_min": 5, "focus": ["Redis"]},
                plan=plan,
                consent={"data_processing": {"version": "v1"}, "recording": recording_consent},
                echo_mode="headset",
                expires_at=expires_at or (datetime.now(UTC) + timedelta(days=30)),
            )
        )
    return sid


async def _cleanup_sessions(factory, sids: list[uuid.UUID]) -> None:
    if not sids:
        return
    async with factory() as db, db.begin():
        await db.execute(delete(Session).where(Session.id.in_(sids)))


async def test_journal_attach_enforces_owner_consent_status_and_expiry() -> None:
    created: list[uuid.UUID] = []
    settings = make_test_settings()

    async with neon_session_factory() as (_, factory):
        journal = PostgresJournal(factory, settings)
        try:
            with pytest.raises(SessionNotFoundError):
                await journal.attach("not-a-uuid", hash_owner_key("owner-1"))
            with pytest.raises(SessionNotFoundError):
                await journal.attach(str(uuid.uuid4()), hash_owner_key("owner-1"))

            expired_id = await _insert_session(
                factory, expires_at=datetime.now(UTC) - timedelta(seconds=5)
            )
            created.append(expired_id)
            with pytest.raises(SessionNotFoundError):
                await journal.attach(str(expired_id), hash_owner_key("owner-1"))

            good_id = await _insert_session(factory, owner_key="owner-a", status="consented")
            created.append(good_id)
            with pytest.raises(SessionAuthError):
                await journal.attach(str(good_id), hash_owner_key("owner-b"))

            no_consent_id = await _insert_session(
                factory, status="consented", recording_consent=False
            )
            created.append(no_consent_id)
            with pytest.raises(SessionAuthError):
                await journal.attach(str(no_consent_id), hash_owner_key("owner-1"))

            planned_id = await _insert_session(factory, status="planned")
            created.append(planned_id)
            with pytest.raises(SessionNotLiveError):
                await journal.attach(str(planned_id), hash_owner_key("owner-1"))
        finally:
            await _cleanup_sessions(factory, created)


async def test_journal_epoch_cas_supersede_and_idempotent_turn_upsert() -> None:
    created: list[uuid.UUID] = []
    settings = make_test_settings()

    async with neon_session_factory() as (_, factory):
        journal = PostgresJournal(factory, settings)
        try:
            sid = await _insert_session(factory, owner_key="owner-1", status="consented")
            created.append(sid)
            owner_hash = hash_owner_key("owner-1")

            snap1 = await journal.attach(str(sid), owner_hash)
            assert snap1.epoch == 1
            assert snap1.status == "live"
            assert snap1.limit_s == 300
            assert snap1.echo_mode == "headset"
            assert snap1.plan.role_title == "Senior Backend Engineer"

            # Upsert turn seq=1 twice (idempotent + latency merge + turn_segments trigger).
            await journal.upsert_turn(
                str(sid),
                1,
                TurnRecord(
                    seq=1,
                    role="candidate",
                    text="We added Redis.",
                    delivery_state="open",
                    topic_id="T1",
                    segment_ids=["seg-1"],
                    audio_ms=1200,
                    latency={"server_total_ms": 820},
                ),
            )
            await journal.upsert_turn(
                str(sid),
                1,
                TurnRecord(
                    seq=1,
                    role="candidate",
                    text="We added Redis and cut p95 latency by 40 percent.",
                    delivery_state="closed",
                    topic_id="T1",
                    segment_ids=["seg-1", "seg-2"],
                    audio_ms=2600,
                    latency={"ear_to_ear_ms": 1150},
                ),
            )

            # Second attach supersedes epoch 1 -> epoch 2 and loads persisted turn.
            snap2 = await journal.attach(str(sid), owner_hash)
            assert snap2.epoch == 2
            assert len(snap2.turns) == 1
            assert snap2.turns[0].text == "We added Redis and cut p95 latency by 40 percent."
            assert snap2.turns[0].segment_ids == ["seg-1", "seg-2"]
            assert snap2.turns[0].latency == {"server_total_ms": 820, "ear_to_ear_ms": 1150}

            # Every write using stale epoch=1 must raise StaleEpochError.
            with pytest.raises(StaleEpochError):
                await journal.upsert_turn(
                    str(sid), 1, TurnRecord(seq=2, role="interviewer", text="stale")
                )
            with pytest.raises(StaleEpochError):
                await journal.save_cursor(str(sid), 1, Cursor(phase="topic", active_elapsed_s=15.0))
            with pytest.raises(StaleEpochError):
                await journal.set_status(str(sid), 1, "paused")

            # Writes using current epoch=2 succeed.
            await journal.save_cursor(
                str(sid), 2, Cursor(phase="topic", topic_index=1, active_elapsed_s=42.5)
            )
            await journal.set_status(str(sid), 2, "analyzing", end_reason="completed")

            async with factory() as db:
                row = (await db.execute(select(Session).where(Session.id == sid))).scalar_one()
                assert row.status == "analyzing"
                assert row.end_reason == "completed"
                assert row.ended_at is not None
                assert row.active_seconds == 42
                assert row.cursor is not None and row.cursor["topic_index"] == 1
        finally:
            await _cleanup_sessions(factory, created)


async def test_late_writes_after_the_session_ended_are_ignored_not_applied() -> None:
    created: list[uuid.UUID] = []
    settings = make_test_settings()

    async with neon_session_factory() as (_, factory):
        journal = PostgresJournal(factory, settings)
        try:
            sid = await _insert_session(factory)
            created.append(sid)
            snap = await journal.attach(str(sid), hash_owner_key("owner-1"))
            await journal.save_cursor(
                str(sid), snap.epoch, Cursor(phase="ended", active_elapsed_s=90.0)
            )
            await journal.set_status(str(sid), snap.epoch, "analyzing", end_reason="completed")

            # Same epoch, but the session is already ending: no error, and nothing changes.
            await journal.set_status(str(sid), snap.epoch, "paused")
            await journal.save_cursor(
                str(sid), snap.epoch, Cursor(phase="topic", active_elapsed_s=5.0)
            )
            await journal.upsert_turn(
                str(sid), snap.epoch, TurnRecord(seq=9, role="candidate", text="late")
            )

            async with factory() as db:
                row = (await db.execute(select(Session).where(Session.id == sid))).scalar_one()
                assert row.status == "analyzing"
                assert row.cursor is not None and row.cursor["phase"] == "ended"
                assert row.active_seconds == 90
                late_turns = (
                    (await db.execute(select(Turn).where(Turn.session_id == sid))).scalars().all()
                )
                assert late_turns == []
        finally:
            await _cleanup_sessions(factory, created)


async def test_journal_record_event_tags_env_local_vs_prod() -> None:
    created: list[uuid.UUID] = []
    local_settings = make_test_settings(env="development")
    prod_settings = make_test_settings(env="production")

    async with neon_session_factory() as (_, factory):
        local_journal = PostgresJournal(factory, local_settings)
        prod_journal = PostgresJournal(factory, prod_settings)
        try:
            sid = await _insert_session(factory)
            created.append(sid)

            await local_journal.record_event(str(sid), "test_local_evt", {"k": 1})
            await prod_journal.record_event(str(sid), "test_prod_evt", {"k": 2})

            async with factory() as db:
                events = (
                    (
                        await db.execute(
                            select(Event).where(Event.session_id == sid).order_by(Event.id)
                        )
                    )
                    .scalars()
                    .all()
                )
            by_type = {e.type: e.env for e in events}
            assert by_type["test_local_evt"] == "local"
            assert by_type["test_prod_evt"] == "prod"
        finally:
            await _cleanup_sessions(factory, created)
