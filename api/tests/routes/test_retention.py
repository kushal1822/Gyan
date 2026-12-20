from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import delete, select

from app.core.types import InterviewPlan
from app.main import create_app
from app.models import Session
from app.services.offline_seam import OfflineAdapters
from app.services.owner import hash_owner_key
from tests.services._db_helpers import (
    make_sample_plan,
    make_test_settings,
    neon_session_factory,
)

OWNER = "retention-owner"


class _AlwaysBudgetLedger:
    async def try_reserve(self, provider: Any, *, requests: int = 1, tokens: int = 0) -> bool:
        return True

    async def record(
        self, provider: Any, *, requests: int = 0, tokens: int = 0, units: int = 0
    ) -> None:
        return None

    async def has_budget_for_any(self, providers: Any) -> bool:
        return True


async def _fake_build_plan(
    resume: str, jd: str, prefs: dict, *, ledger: Any = None
) -> InterviewPlan:
    return make_sample_plan()


async def _drain_background(app: Any) -> None:
    tasks = list(getattr(app.state, "background_tasks", ()))
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)


def _make_app(factory: Any) -> Any:
    # A startup purge an hour away isolates the request-driven purge.
    return create_app(
        make_test_settings(),
        session_factory=factory,
        ledger=_AlwaysBudgetLedger(),
        offline=OfflineAdapters(build_plan=_fake_build_plan),
        preimport=False,
        purge_startup_delay_s=3600.0,
    )


async def test_requests_purge_expired_sessions_at_most_once_per_hour_without_blocking() -> None:
    created: list[uuid.UUID] = []

    async with neon_session_factory() as (_, factory):

        async def seed_expired() -> uuid.UUID:
            sid = uuid.uuid4()
            created.append(sid)
            async with factory() as db, db.begin():
                db.add(
                    Session(
                        id=sid,
                        owner_key_hash=hash_owner_key(OWNER),
                        status="ready",
                        role_title="Old role",
                        expires_at=datetime.now(UTC) - timedelta(minutes=1),
                    )
                )
            return sid

        async def exists(sid: uuid.UUID) -> bool:
            async with factory() as db:
                row = (await db.execute(select(Session.id).where(Session.id == sid))).first()
            return row is not None

        try:
            create_app_ = _make_app(factory)
            async with (
                create_app_.router.lifespan_context(create_app_),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=create_app_), base_url="http://test"
                ) as client,
            ):
                first = await seed_expired()
                resp = await client.post(
                    "/api/sessions",
                    headers={"X-Owner-Key": OWNER},
                    data={
                        "resume_text": "Python engineer",
                        "jd_text": "Backend role",
                        "data_consent": "v1",
                    },
                )
                assert resp.status_code == 201
                created.append(uuid.UUID(resp.json()["id"]))
                await _drain_background(create_app_)
                assert not await exists(first)

                # Within the hour neither route purges again in this process.
                second = await seed_expired()
                hist = await client.get("/api/history", headers={"X-Owner-Key": OWNER})
                assert hist.status_code == 200
                await _drain_background(create_app_)
                assert await exists(second)

            history_app = _make_app(factory)
            async with (
                history_app.router.lifespan_context(history_app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=history_app), base_url="http://test"
                ) as client,
            ):
                hist = await client.get("/api/history", headers={"X-Owner-Key": OWNER})
                assert hist.status_code == 200
                await _drain_background(history_app)
                assert not await exists(second)
        finally:
            async with factory() as db, db.begin():
                await db.execute(delete(Session).where(Session.id.in_(created)))
