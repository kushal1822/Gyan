from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, select

from app.core.ports import StaleEpochError
from app.core.types import Cursor, DeliveryMetrics, Headline, InterviewPlan, TurnRecord
from app.core.types import Report as ReportSchema
from app.main import create_app
from app.models import Session
from app.services.journal import PostgresJournal
from app.services.owner import hash_owner_key
from app.services.report_jobs import ReportJobRunner
from tests.services._db_helpers import (
    make_sample_plan,
    make_test_settings,
    neon_session_factory,
)

OWNER = "end-fencing-owner"


class _AlwaysBudgetLedger:
    async def try_reserve(self, provider: Any, *, requests: int = 1, tokens: int = 0) -> bool:
        return True

    async def record(
        self, provider: Any, *, requests: int = 0, tokens: int = 0, units: int = 0
    ) -> None:
        return None

    async def has_budget_for_any(self, providers: Any) -> bool:
        return True


class _FakeAssessor:
    async def assess(self, plan: InterviewPlan, turns: list[TurnRecord]) -> ReportSchema:
        return ReportSchema(
            headline=Headline(
                demonstrated=0, partial=0, not_demonstrated=0, not_assessed=1, total=1
            ),
            requirements=[],
            strengths=[],
            gaps=[],
            delivery=DeliveryMetrics(answers=0, interruptions=0),
            latency={"n": 0},
            verified_ratio=1.0,
            model="fake-model",
            prompt_version="v1",
            notes=[],
        )


async def test_rest_end_supersedes_the_live_connection_so_it_cannot_reopen_the_session() -> None:
    created: list[uuid.UUID] = []

    async with neon_session_factory() as (_, factory):
        settings = make_test_settings()
        ledger = _AlwaysBudgetLedger()
        app = create_app(
            settings,
            session_factory=factory,
            ledger=ledger,
            report_jobs=ReportJobRunner(
                factory, settings, ledger=ledger, assessor_factory=lambda: _FakeAssessor()
            ),
            preimport=False,
            enable_purge_loop=False,
        )
        journal = PostgresJournal(factory, settings)
        try:
            sid = uuid.uuid4()
            created.append(sid)
            async with factory() as db, db.begin():
                db.add(
                    Session(
                        id=sid,
                        owner_key_hash=hash_owner_key(OWNER),
                        status="consented",
                        role_title="Backend Engineer",
                        prefs={"duration_min": 5},
                        plan=make_sample_plan().model_dump(mode="json"),
                        consent={"data_processing": {"version": "v1"}, "recording": True},
                        expires_at=datetime.now(UTC) + timedelta(days=30),
                    )
                )
            live = await journal.attach(str(sid), hash_owner_key(OWNER))

            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client,
            ):
                res = await client.post(f"/api/sessions/{sid}/end", headers={"X-Owner-Key": OWNER})
                assert res.status_code == 202

                # The connection that was live before the REST end now writes on a dead epoch.
                with pytest.raises(StaleEpochError):
                    await journal.set_status(str(sid), live.epoch, "paused")
                with pytest.raises(StaleEpochError):
                    await journal.save_cursor(str(sid), live.epoch, Cursor(phase="topic"))
                with pytest.raises(StaleEpochError):
                    await journal.upsert_turn(
                        str(sid), live.epoch, TurnRecord(seq=5, role="candidate", text="late")
                    )

                tasks = list(app.state.background_tasks)
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                await app.state.report_jobs.wait_idle()

            async with factory() as db:
                row = (await db.execute(select(Session).where(Session.id == sid))).scalar_one()
                assert row.status in {"analyzing", "ready"}
                assert row.connection_epoch > live.epoch
        finally:
            async with factory() as db, db.begin():
                await db.execute(delete(Session).where(Session.id.in_(created)))
