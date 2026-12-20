from __future__ import annotations

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select

from app.core.ports import LlmUnavailable
from app.core.types import (
    DeliveryMetrics,
    Headline,
    InterviewPlan,
    TurnRecord,
)
from app.core.types import Report as ReportSchema
from app.models import Report, Session, Turn
from app.services.owner import hash_owner_key
from app.services.report_jobs import ReportJobRunner
from tests.services._db_helpers import (
    make_sample_plan,
    make_test_settings,
    neon_session_factory,
)


def _fake_report() -> ReportSchema:
    return ReportSchema(
        headline=Headline(
            demonstrated=1,
            partial=0,
            not_demonstrated=0,
            not_assessed=1,
            total=2,
        ),
        requirements=[],
        strengths=[],
        gaps=[],
        delivery=DeliveryMetrics(answers=1, interruptions=0),
        latency={"p50_ms": 800, "p90_ms": 950, "n": 1},
        verified_ratio=1.0,
        model="groq-gpt-oss-120b",
        prompt_version="v1",
        notes=[],
    )


async def _seed_analyzing_session(factory) -> uuid.UUID:
    sid = uuid.uuid4()
    now = datetime.now(UTC)
    async with factory() as db, db.begin():
        db.add(
            Session(
                id=sid,
                owner_key_hash=hash_owner_key("report-owner"),
                status="analyzing",
                role_title="Senior Backend Engineer",
                plan=make_sample_plan().model_dump(mode="json"),
                expires_at=now + timedelta(days=30),
            )
        )
        db.add_all(
            [
                Turn(
                    session_id=sid,
                    seq=1,
                    role="interviewer",
                    text="Tell me about your Redis cache.",
                    spoken_text="Tell me about your Redis cache.",
                ),
                Turn(
                    session_id=sid,
                    seq=2,
                    role="candidate",
                    text="We used Redis read-through caching and cut p95 by 40 percent.",
                ),
            ]
        )
    return sid


async def _cleanup_sessions(factory, sids: list[uuid.UUID]) -> None:
    if not sids:
        return
    async with factory() as db, db.begin():
        await db.execute(delete(Session).where(Session.id.in_(sids)))


async def _wait_for_status(
    runner: ReportJobRunner, sid: str, target: str, *, timeout_s: float = 20.0
) -> dict:
    deadline = asyncio.get_running_loop().time() + timeout_s
    last: dict = {}
    while asyncio.get_running_loop().time() < deadline:
        last = await runner.get_or_restart(sid)
        if last["status"] == target:
            return last
        await asyncio.sleep(0.2)
    raise AssertionError(f"Timed out waiting for status={target!r}; last={last!r}")


async def test_report_job_runs_to_ready_and_is_idempotent_on_input_last_seq() -> None:
    created: list[uuid.UUID] = []
    calls = 0

    class _FakeAssessor:
        async def assess(self, plan: InterviewPlan, turns: list[TurnRecord]) -> ReportSchema:
            nonlocal calls
            calls += 1
            assert plan.role_title == "Senior Backend Engineer"
            assert len(turns) == 2
            return _fake_report()

    async with neon_session_factory() as (_, factory):
        runner = ReportJobRunner(
            factory,
            make_test_settings(),
            ledger=None,
            assessor_factory=lambda: _FakeAssessor(),
        )
        try:
            sid = await _seed_analyzing_session(factory)
            created.append(sid)

            await runner.enqueue(str(sid))
            ready = await _wait_for_status(runner, str(sid), "ready")
            assert ready["error"] is None
            assert ready["report"]["headline"]["demonstrated"] == 1
            assert calls == 1

            # Enqueuing again with unchanged input_last_seq does not rerun assessor.
            await runner.enqueue(str(sid))
            await runner.wait_idle()
            assert calls == 1

            async with factory() as db:
                sess = (await db.execute(select(Session).where(Session.id == sid))).scalar_one()
                rep = (
                    await db.execute(select(Report).where(Report.session_id == sid))
                ).scalar_one()
                assert sess.status == "ready"
                assert rep.input_last_seq == 2
                assert rep.verified_ratio == 1.0
        finally:
            await runner.shutdown()
            await _cleanup_sessions(factory, created)


async def test_report_job_renews_lease_and_restarts_expired_lease_on_get() -> None:
    created: list[uuid.UUID] = []
    seen_lease_times: list[datetime] = []

    async with neon_session_factory() as (_, factory):
        sid = await _seed_analyzing_session(factory)
        created.append(sid)

        class _SlowAssessor:
            async def assess(self, plan: InterviewPlan, turns: list[TurnRecord]) -> ReportSchema:
                async with factory() as db:
                    r1 = (
                        await db.execute(select(Report).where(Report.session_id == sid))
                    ).scalar_one()
                    assert r1.lease_until is not None
                    seen_lease_times.append(r1.lease_until)
                await asyncio.sleep(1.3)
                async with factory() as db:
                    r2 = (
                        await db.execute(select(Report).where(Report.session_id == sid))
                    ).scalar_one()
                    assert r2.lease_until is not None
                    seen_lease_times.append(r2.lease_until)
                return _fake_report()

        runner = ReportJobRunner(
            factory,
            make_test_settings(),
            ledger=None,
            assessor_factory=lambda: _SlowAssessor(),
            lease_duration_s=8.0,
            renew_interval_s=0.4,
        )
        try:
            # Seed a crashed running report with an expired lease.
            async with factory() as db, db.begin():
                db.add(
                    Report(
                        session_id=sid,
                        status="running",
                        input_last_seq=2,
                        attempt=1,
                        lease_until=datetime.now(UTC) - timedelta(seconds=10),
                    )
                )

            # GET on an expired lease triggers a restart.
            first_get = await runner.get_or_restart(str(sid))
            assert first_get["status"] in {"pending", "running"}

            ready = await _wait_for_status(runner, str(sid), "ready")
            assert ready["status"] == "ready"
            assert len(seen_lease_times) == 2
            assert seen_lease_times[1] > seen_lease_times[0]

            async with factory() as db:
                rep = (
                    await db.execute(select(Report).where(Report.session_id == sid))
                ).scalar_one()
                assert rep.attempt == 2
                assert rep.lease_until is None
        finally:
            await runner.shutdown()
            await _cleanup_sessions(factory, created)


async def test_report_job_quota_out_sets_pending_quota_and_allows_retry() -> None:
    created: list[uuid.UUID] = []
    fail_mode = "quota"

    class _FlakyAssessor:
        async def assess(self, plan: InterviewPlan, turns: list[TurnRecord]) -> ReportSchema:
            if fail_mode == "quota":
                raise LlmUnavailable("quota")
            if fail_mode == "boom":
                raise RuntimeError("transient error")
            return _fake_report()

    async with neon_session_factory() as (_, factory):
        runner = ReportJobRunner(
            factory,
            make_test_settings(),
            ledger=None,
            assessor_factory=lambda: _FlakyAssessor(),
        )
        try:
            sid = await _seed_analyzing_session(factory)
            created.append(sid)

            # Quota exhaustion -> status="pending", error="quota".
            await runner.enqueue(str(sid))
            await runner.wait_idle()
            after_quota = await runner.get_or_restart(str(sid))
            assert after_quota["status"] == "pending"
            assert after_quota["error"] == "quota"
            assert after_quota["report"] is None

            # Unexpected error -> status="failed".
            fail_mode = "boom"
            await runner.enqueue(str(sid), retry=True)
            await runner.wait_idle()
            after_err = await runner.get_or_restart(str(sid))
            assert after_err["status"] == "failed"
            assert after_err["error"] is not None

            # Retry after recovery -> status="ready".
            fail_mode = "ok"
            await runner.enqueue(str(sid), retry=True)
            ready = await _wait_for_status(runner, str(sid), "ready")
            assert ready["status"] == "ready"
            assert ready["error"] is None
        finally:
            await runner.shutdown()
            await _cleanup_sessions(factory, created)


async def test_quota_parked_report_reruns_on_get_after_backoff_and_fails_after_3_tries() -> None:
    created: list[uuid.UUID] = []
    calls = 0

    class _QuotaAssessor:
        async def assess(self, plan: InterviewPlan, turns: list[TurnRecord]) -> ReportSchema:
            nonlocal calls
            calls += 1
            raise LlmUnavailable("quota")

    async with neon_session_factory() as (_, factory):
        patient = ReportJobRunner(
            factory, make_test_settings(), ledger=None, assessor_factory=lambda: _QuotaAssessor()
        )
        eager = ReportJobRunner(
            factory,
            make_test_settings(),
            ledger=None,
            assessor_factory=lambda: _QuotaAssessor(),
            quota_retry_after_s=0.0,
        )
        try:
            sid = await _seed_analyzing_session(factory)
            created.append(sid)

            await patient.enqueue(str(sid))
            await patient.wait_idle()
            assert calls == 1
            # Inside the backoff a GET only reports the quota wait.
            first = await patient.get_or_restart(str(sid))
            await patient.wait_idle()
            assert (first["status"], first["error"]) == ("pending", "quota")
            assert calls == 1

            # After the backoff each GET re-runs it, until the third attempt fails for good.
            for _ in range(5):
                await eager.get_or_restart(str(sid))
                await eager.wait_idle()
            assert calls == 3
            final = await eager.get_or_restart(str(sid))
            assert (final["status"], final["error"]) == ("failed", "quota")

            # The Retry button still runs it once more.
            await eager.enqueue(str(sid), retry=True)
            await eager.wait_idle()
            assert calls == 4
            again = await eager.get_or_restart(str(sid))
            assert (again["status"], again["error"]) == ("failed", "quota")
        finally:
            await patient.shutdown()
            await eager.shutdown()
            await _cleanup_sessions(factory, created)


async def test_a_pending_report_whose_job_never_started_restarts_on_get() -> None:
    created: list[uuid.UUID] = []

    class _FakeAssessor:
        async def assess(self, plan: InterviewPlan, turns: list[TurnRecord]) -> ReportSchema:
            return _fake_report()

    async with neon_session_factory() as (_, factory):
        runner = ReportJobRunner(
            factory,
            make_test_settings(),
            ledger=None,
            assessor_factory=lambda: _FakeAssessor(),
            lease_duration_s=8.0,
        )
        try:
            sid = await _seed_analyzing_session(factory)
            created.append(sid)
            # The process stopped (or Neon failed the claim) between enqueue and the job start.
            async with factory() as db, db.begin():
                db.add(
                    Report(
                        session_id=sid,
                        status="pending",
                        input_last_seq=2,
                        attempt=0,
                        error=None,
                        updated_at=datetime.now(UTC) - timedelta(seconds=30),
                    )
                )

            ready = await _wait_for_status(runner, str(sid), "ready", timeout_s=6.0)
            assert ready["report"]["headline"]["demonstrated"] == 1
        finally:
            await runner.shutdown()
            await _cleanup_sessions(factory, created)


def test_default_assessor_resolution_wires_groq_assessor() -> None:
    runner = ReportJobRunner(
        session_factory=None,  # type: ignore[arg-type]
        settings=make_test_settings(),
        ledger=None,
    )
    assessor = runner._resolve_assessor()
    assert type(assessor).__name__ == "GroqAssessor"
