from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import delete, select

from app.main import create_app
from app.models import Event, Report, Session, Turn
from app.services.owner import hash_owner_key
from tests.services._db_helpers import (
    make_sample_plan,
    make_test_settings,
    neon_session_factory,
)


async def _cleanup_sessions(factory: Any, sids: list[uuid.UUID]) -> None:
    if not sids:
        return
    async with factory() as db, db.begin():
        await db.execute(delete(Session).where(Session.id.in_(sids)))


async def test_history_lists_owner_non_expired_sessions_and_cascades_deletes() -> None:
    created: list[uuid.UUID] = []
    now = datetime.now(UTC)
    key_a = f"hist-a-{uuid.uuid4()}"
    key_b = f"hist-b-{uuid.uuid4()}"

    async with neon_session_factory() as (_, factory):
        sid_a1 = uuid.uuid4()
        sid_a2 = uuid.uuid4()
        sid_a_expired = uuid.uuid4()
        sid_b1 = uuid.uuid4()
        created.extend([sid_a1, sid_a2, sid_a_expired, sid_b1])

        try:
            async with factory() as db, db.begin():
                db.add_all(
                    [
                        Session(
                            id=sid_a1,
                            owner_key_hash=hash_owner_key(key_a),
                            status="ready",
                            role_title="Platform Engineer",
                            active_seconds=240,
                            created_at=now - timedelta(minutes=10),
                            expires_at=now + timedelta(days=30),
                        ),
                        Session(
                            id=sid_a2,
                            owner_key_hash=hash_owner_key(key_a),
                            status="paused",
                            role_title="Staff SRE",
                            active_seconds=90,
                            created_at=now - timedelta(minutes=2),
                            expires_at=now + timedelta(days=30),
                        ),
                        Session(
                            id=sid_a_expired,
                            owner_key_hash=hash_owner_key(key_a),
                            status="ready",
                            role_title="Expired Role",
                            active_seconds=60,
                            created_at=now - timedelta(days=31),
                            expires_at=now - timedelta(minutes=1),
                        ),
                        Session(
                            id=sid_b1,
                            owner_key_hash=hash_owner_key(key_b),
                            status="planned",
                            role_title="Other Owner Role",
                            active_seconds=0,
                            created_at=now,
                            expires_at=now + timedelta(days=30),
                        ),
                    ]
                )
                db.add(
                    Turn(
                        session_id=sid_a1,
                        seq=1,
                        role="candidate",
                        text="Turn that must cascade delete.",
                    )
                )
                db.add(
                    Report(
                        session_id=sid_a1,
                        status="ready",
                        result={
                            "headline": {
                                "demonstrated": 3,
                                "partial": 1,
                                "not_demonstrated": 0,
                                "not_assessed": 1,
                                "total": 5,
                            }
                        },
                    )
                )

            app = create_app(
                make_test_settings(),
                session_factory=factory,
                preimport=False,
                enable_purge_loop=False,
            )
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client,
            ):
                hist_a = await client.get("/api/history", headers={"X-Owner-Key": key_a})
                assert hist_a.status_code == 200
                assert hist_a.headers.get("cache-control") == "no-store"
                items = hist_a.json()["sessions"]
                assert [it["id"] for it in items] == [str(sid_a2), str(sid_a1)]
                assert items[0]["headline"] is None
                assert items[0]["duration_s"] == 90
                assert items[1]["headline"] == {
                    "demonstrated": 3,
                    "partial": 1,
                    "not_demonstrated": 0,
                    "not_assessed": 1,
                    "total": 5,
                }

                # Owner B cannot delete Owner A's session.
                bad_del = await client.delete(
                    f"/api/sessions/{sid_a1}", headers={"X-Owner-Key": key_b}
                )
                assert bad_del.status_code == 404
                assert bad_del.json()["error"]["code"] == "not_found"

                # Owner A deletes sid_a1 -> 204 and cascades turns + report.
                del_one = await client.delete(
                    f"/api/sessions/{sid_a1}", headers={"X-Owner-Key": key_a}
                )
                assert del_one.status_code == 204
                assert del_one.headers.get("cache-control") == "no-store"

                async with factory() as db:
                    assert (
                        await db.execute(select(Turn).where(Turn.session_id == sid_a1))
                    ).first() is None
                    assert (
                        await db.execute(select(Report).where(Report.session_id == sid_a1))
                    ).first() is None

                # Owner A deletes all history -> wipes remaining A rows, leaves B intact.
                del_all = await client.delete("/api/history", headers={"X-Owner-Key": key_a})
                assert del_all.status_code == 204
                assert del_all.headers.get("cache-control") == "no-store"

                hist_a_after = await client.get("/api/history", headers={"X-Owner-Key": key_a})
                assert hist_a_after.json() == {"sessions": []}

                hist_b = await client.get("/api/history", headers={"X-Owner-Key": key_b})
                assert [it["id"] for it in hist_b.json()["sessions"]] == [str(sid_b1)]
        finally:
            await _cleanup_sessions(factory, created)


async def test_stats_latency_separates_prod_and_local_and_never_returns_text() -> None:
    created: list[uuid.UUID] = []
    now = datetime.now(UTC)

    async with neon_session_factory() as (_, factory):
        prod_sid = uuid.uuid4()
        local_sid = uuid.uuid4()
        created.extend([prod_sid, local_sid])

        try:
            async with factory() as db, db.begin():
                db.add_all(
                    [
                        Session(
                            id=prod_sid,
                            owner_key_hash=hash_owner_key("stats-prod"),
                            status="ready",
                            plan=make_sample_plan().model_dump(mode="json"),
                            expires_at=now + timedelta(days=30),
                        ),
                        Session(
                            id=local_sid,
                            owner_key_hash=hash_owner_key("stats-local"),
                            status="ready",
                            plan=make_sample_plan().model_dump(mode="json"),
                            expires_at=now + timedelta(days=30),
                        ),
                    ]
                )
                db.add_all(
                    [
                        Event(session_id=prod_sid, type="connect", payload={}, env="prod"),
                        Event(session_id=local_sid, type="connect", payload={}, env="local"),
                    ]
                )
                db.add_all(
                    [
                        Turn(
                            session_id=prod_sid,
                            seq=1,
                            role="interviewer",
                            text="CONFIDENTIAL_PROD_TEXT",
                            spoken_text="CONFIDENTIAL_PROD_SPOKEN",
                            latency={"server_total_ms": 1000},
                        ),
                        Turn(
                            session_id=prod_sid,
                            seq=2,
                            role="interviewer",
                            text="CONFIDENTIAL_PROD_TEXT_2",
                            latency={"ear_to_ear_ms": 2000, "server_total_ms": 1100},
                        ),
                        Turn(
                            session_id=local_sid,
                            seq=1,
                            role="interviewer",
                            text="CONFIDENTIAL_LOCAL_TEXT",
                            latency={"server_total_ms": 99999},
                        ),
                    ]
                )

            prod_app = create_app(
                make_test_settings(env="production"),
                session_factory=factory,
                preimport=False,
                enable_purge_loop=False,
            )
            async with (
                prod_app.router.lifespan_context(prod_app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=prod_app), base_url="http://test"
                ) as client,
            ):
                res = await client.get("/api/stats/latency")
                assert res.status_code == 200
                body = res.json()
                assert body["env"] == "prod"
                assert body["n"] >= 2
                # Local outlier 99999 ms MUST NOT contaminate prod max_ms.
                assert body["max_ms"] < 99999
                assert body["p50_ms"] is not None
                assert body["p90_ms"] is not None
                assert body["updated_at"] is not None
                assert "CONFIDENTIAL_" not in res.text

            local_app = create_app(
                make_test_settings(env="development"),
                session_factory=factory,
                preimport=False,
                enable_purge_loop=False,
            )
            async with (
                local_app.router.lifespan_context(local_app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=local_app), base_url="http://test"
                ) as client,
            ):
                res = await client.get("/api/stats/latency")
                assert res.status_code == 200
                body = res.json()
                assert body["env"] == "local"
                assert body["n"] >= 1
                assert body["max_ms"] >= 99999
                assert "CONFIDENTIAL_" not in res.text
        finally:
            await _cleanup_sessions(factory, created)
