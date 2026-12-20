"""Lease-based background report assessment jobs backed by Neon `reports`."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, cast

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.ports import Assessor, LlmUnavailable, QuotaLedger
from app.core.types import Cursor, InterviewPlan, TurnRecord
from app.models import Report, Session, Turn
from app.services.quota import excluded_from_demo_reserve

logger = logging.getLogger(__name__)

DEFAULT_LEASE_DURATION_S = 60.0
DEFAULT_RENEW_INTERVAL_S = 20.0
DEFAULT_QUOTA_RETRY_AFTER_S = 60.0
MAX_QUOTA_ATTEMPTS = 3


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


class ReportJobRunner:
    """Manages idempotent, lease-protected background report generation."""

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        *,
        ledger: QuotaLedger | None,
        assessor_factory: Callable[[], Assessor] | None = None,
        lease_duration_s: float = DEFAULT_LEASE_DURATION_S,
        renew_interval_s: float = DEFAULT_RENEW_INTERVAL_S,
        quota_retry_after_s: float = DEFAULT_QUOTA_RETRY_AFTER_S,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._ledger = ledger
        self._assessor_factory = assessor_factory
        self._lease_duration_s = max(0.1, float(lease_duration_s))
        self._renew_interval_s = max(0.05, float(renew_interval_s))
        self._quota_retry_after_s = max(0.0, float(quota_retry_after_s))
        self._tasks: set[asyncio.Task[None]] = set()

    def _resolve_assessor(self) -> Assessor:
        if self._assessor_factory is not None:
            return self._assessor_factory()
        from app.assessment.assessor import GroqAssessor

        return cast(Assessor, GroqAssessor(settings=self._settings, ledger=self._ledger))

    def _spawn(self, coro: Any) -> asyncio.Task[None]:
        task: asyncio.Task[None] = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    async def wait_idle(self) -> None:
        """Await all currently scheduled background report tasks."""
        while self._tasks:
            batch = list(self._tasks)
            await asyncio.gather(*batch, return_exceptions=True)

    async def shutdown(self) -> None:
        """Cancel and drain all active background report tasks."""
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)
        self._tasks.clear()

    async def enqueue(self, session_id: str, *, retry: bool = False) -> None:
        """Schedule report generation idempotently for session_id."""
        sid = uuid.UUID(session_id)
        now = datetime.now(UTC)

        async with self._session_factory() as db, db.begin():
            sess = (await db.execute(select(Session).where(Session.id == sid))).scalar_one_or_none()
            if sess is None or (sess.expires_at is not None and sess.expires_at <= now):
                return

            last_seq = int(
                (
                    await db.execute(
                        select(func.coalesce(func.max(Turn.seq), 0)).where(Turn.session_id == sid)
                    )
                ).scalar_one()
            )

            existing = (
                await db.execute(select(Report).where(Report.session_id == sid).with_for_update())
            ).scalar_one_or_none()

            if existing is None:
                db.add(
                    Report(
                        session_id=sid,
                        status="pending",
                        input_last_seq=last_seq,
                        attempt=0,
                        error=None,
                    )
                )
            else:
                same_input = existing.input_last_seq == last_seq
                if existing.status == "ready" and same_input:
                    return
                if (
                    existing.status == "running"
                    and same_input
                    and existing.lease_until is not None
                    and existing.lease_until > now
                ):
                    return
                if (
                    existing.status == "pending"
                    and existing.error == "quota"
                    and not retry
                    and same_input
                ):
                    return

                existing.status = "pending"
                existing.input_last_seq = last_seq
                existing.error = None
                existing.lease_until = None
                existing.updated_at = now

        self._spawn(self._run_job(sid, last_seq))

    async def get_or_restart(self, session_id: str) -> dict[str, Any]:
        """Return report status payload, automatically restarting any expired running lease."""
        sid = uuid.UUID(session_id)
        now = datetime.now(UTC)

        async with self._session_factory() as db:
            rep = (
                await db.execute(select(Report).where(Report.session_id == sid))
            ).scalar_one_or_none()
            sess_status = (
                await db.execute(select(Session.status).where(Session.id == sid))
            ).scalar_one_or_none()

        if rep is None:
            if sess_status == "analyzing":
                await self.enqueue(session_id)
            return {"status": "pending", "report": None, "error": None}

        if rep.status in ("running", "pending") and await self._claim_restart(sid, now):
            await self.enqueue(session_id, retry=True)
            return {"status": "pending", "report": None, "error": None}

        return {
            "status": rep.status,
            "report": rep.result if rep.status == "ready" else None,
            "error": rep.error,
        }

    async def _claim_restart(self, sid: uuid.UUID, now: datetime) -> bool:
        """Mark a report for one rerun if its job died, never started, or its quota wait is over.

        Nothing else re-runs these; the job fails a quota-parked report after the last attempt.
        One conditional UPDATE, so only one of several concurrent GETs restarts it.
        """
        quota_cutoff = now - timedelta(seconds=self._quota_retry_after_s)
        never_started_cutoff = now - timedelta(seconds=self._lease_duration_s)
        async with self._session_factory() as db, db.begin():
            claimed = (
                await db.execute(
                    update(Report)
                    .where(
                        Report.session_id == sid,
                        or_(
                            (Report.status == "running")
                            & or_(Report.lease_until.is_(None), Report.lease_until <= now),
                            (Report.status == "pending")
                            & (Report.error == "quota")
                            & (Report.updated_at <= quota_cutoff),
                            (Report.status == "pending")
                            & Report.error.is_(None)
                            & (Report.updated_at <= never_started_cutoff),
                        ),
                    )
                    .values(status="pending", error=None, lease_until=None, updated_at=now)
                    .returning(Report.session_id)
                )
            ).scalar_one_or_none()
        return claimed is not None

    async def _renew_lease(self, sid: uuid.UUID, attempt: int) -> None:
        while True:
            await asyncio.sleep(self._renew_interval_s)
            now = datetime.now(UTC)
            new_lease = now + timedelta(seconds=self._lease_duration_s)
            try:
                async with self._session_factory() as db, db.begin():
                    res = await db.execute(
                        update(Report)
                        .where(
                            Report.session_id == sid,
                            Report.status == "running",
                            Report.attempt == attempt,
                        )
                        .values(lease_until=new_lease, updated_at=now)
                    )
                    if (res.rowcount or 0) == 0:
                        return
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Report lease renewal failed (%s)", type(exc).__name__)

    async def _run_job(self, sid: uuid.UUID, expected_last_seq: int) -> None:
        now = datetime.now(UTC)
        lease_until = now + timedelta(seconds=self._lease_duration_s)

        async with self._session_factory() as db, db.begin():
            claim_stmt = (
                update(Report)
                .where(
                    Report.session_id == sid,
                    Report.input_last_seq == expected_last_seq,
                    or_(
                        Report.status.in_(("pending", "failed")),
                        (Report.status == "running")
                        & or_(Report.lease_until.is_(None), Report.lease_until <= now),
                    ),
                )
                .values(
                    status="running",
                    attempt=Report.attempt + 1,
                    lease_until=lease_until,
                    error=None,
                    updated_at=now,
                )
                .returning(Report.attempt)
            )
            claimed_attempt = (await db.execute(claim_stmt)).scalar_one_or_none()
            if claimed_attempt is None:
                return

        attempt = int(claimed_attempt)
        renewer = asyncio.create_task(self._renew_lease(sid, attempt))
        try:
            async with self._session_factory() as db:
                sess = (
                    await db.execute(select(Session).where(Session.id == sid))
                ).scalar_one_or_none()
                if sess is None or sess.plan is None:
                    raise RuntimeError("Session or plan missing for report assessment.")
                turn_rows = (
                    (
                        await db.execute(
                            select(Turn)
                            .where(Turn.session_id == sid, Turn.seq <= expected_last_seq)
                            .order_by(Turn.seq.asc())
                        )
                    )
                    .scalars()
                    .all()
                )

            plan = InterviewPlan.model_validate(sess.plan)
            cursor = Cursor.model_validate(sess.cursor) if sess.cursor else None
            turns = [_turn_to_record(t) for t in turn_rows]
            assessor = self._resolve_assessor()
            with excluded_from_demo_reserve(plan.source != "sample"):
                if self._assessor_factory is None and cursor is not None:
                    report = await cast(Any, assessor).assess(plan, turns, cursor=cursor)
                else:
                    report = await assessor.assess(plan, turns)

            done_at = datetime.now(UTC)
            async with self._session_factory() as db, db.begin():
                await db.execute(
                    update(Report)
                    .where(Report.session_id == sid, Report.attempt == attempt)
                    .values(
                        status="ready",
                        result=report.model_dump(mode="json"),
                        model=report.model,
                        prompt_version=report.prompt_version,
                        verified_ratio=report.verified_ratio,
                        lease_until=None,
                        error=None,
                        updated_at=done_at,
                    )
                )
                await db.execute(
                    update(Session)
                    .where(Session.id == sid, Session.status == "analyzing")
                    .values(status="ready", updated_at=done_at)
                )
        except LlmUnavailable as exc:
            done_at = datetime.now(UTC)
            is_quota = getattr(exc, "reason", None) == "quota"
            next_status = "pending" if is_quota and attempt < MAX_QUOTA_ATTEMPTS else "failed"
            next_error = "quota" if is_quota else str(exc.reason)
            async with self._session_factory() as db, db.begin():
                await db.execute(
                    update(Report)
                    .where(Report.session_id == sid, Report.attempt == attempt)
                    .values(
                        status=next_status,
                        error=next_error,
                        lease_until=None,
                        updated_at=done_at,
                    )
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Report assessment failed (%s)", type(exc).__name__)
            done_at = datetime.now(UTC)
            async with self._session_factory() as db, db.begin():
                await db.execute(
                    update(Report)
                    .where(Report.session_id == sid, Report.attempt == attempt)
                    .values(
                        status="failed",
                        error="assessment_failed",
                        lease_until=None,
                        updated_at=done_at,
                    )
                )
        finally:
            renewer.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await renewer
