from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import delete, update

from app.core.ports import LlmUnavailable
from app.core.types import DeliveryMetrics, Headline, InterviewPlan, TurnRecord
from app.core.types import Report as ReportSchema
from app.interview.documents import ExtractResult, InvalidDocumentError, ScannedDocumentError
from app.main import create_app
from app.models import Report, Session, Turn
from app.services.offline_seam import OfflineAdapters
from app.services.ratelimit import IpRateLimiter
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
            partial=1,
            not_demonstrated=0,
            not_assessed=0,
            total=2,
        ),
        requirements=[],
        strengths=[],
        gaps=[],
        delivery=DeliveryMetrics(answers=1, interruptions=0),
        latency={"p50_ms": 800, "p90_ms": 800, "n": 1},
        verified_ratio=1.0,
        model="fake-model",
        prompt_version="v1",
        notes=[],
    )


class _AlwaysBudgetLedger:
    def __init__(self, available: bool = True) -> None:
        self.available = available

    async def try_reserve(self, provider: Any, *, requests: int = 1, tokens: int = 0) -> bool:
        return self.available

    async def record(
        self, provider: Any, *, requests: int = 0, tokens: int = 0, units: int = 0
    ) -> None:
        return None

    async def has_budget_for_any(self, providers: Any) -> bool:
        return self.available


async def _cleanup_sessions(factory: Any, sids: list[str]) -> None:
    uuids = [uuid.UUID(s) for s in sids]
    if not uuids:
        return
    async with factory() as db, db.begin():
        await db.execute(delete(Session).where(Session.id.in_(uuids)))


async def _drain_background(app: Any) -> None:
    tasks = list(getattr(app.state, "background_tasks", ()))
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    if getattr(app.state, "report_jobs", None) is not None:
        await app.state.report_jobs.wait_idle()


async def test_consent_required_before_llm_and_missing_owner_key_returns_401() -> None:
    planner_calls = 0

    async def fake_build_plan(
        resume: str, jd: str, prefs: dict, *, ledger: Any = None
    ) -> InterviewPlan:
        nonlocal planner_calls
        planner_calls += 1
        return make_sample_plan()

    offline = OfflineAdapters(build_plan=fake_build_plan)
    async with neon_session_factory() as (_, factory):
        app = create_app(
            make_test_settings(),
            session_factory=factory,
            ledger=_AlwaysBudgetLedger(),
            offline=offline,
            preimport=False,
            enable_purge_loop=False,
        )
        async with app.router.lifespan_context(app):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client:
                # Missing X-Owner-Key -> 401 with protocol error shape.
                no_key = await client.post(
                    "/api/sessions",
                    data={
                        "resume_text": "Python engineer",
                        "jd_text": "Backend role",
                        "data_consent": "v1",
                    },
                )
                assert no_key.status_code == 401
                assert no_key.json()["error"]["code"] == "forbidden"
                assert no_key.headers.get("cache-control") == "no-store"

                # Missing data_consent -> 400 consent_required; planner never called.
                no_consent = await client.post(
                    "/api/sessions",
                    headers={"X-Owner-Key": "owner-consent-test"},
                    data={"resume_text": "Python engineer", "jd_text": "Backend role"},
                )
                assert no_consent.status_code == 400
                assert no_consent.json()["error"]["code"] == "consent_required"
                assert no_consent.headers.get("cache-control") == "no-store"

                wrong_consent = await client.post(
                    "/api/sessions",
                    headers={"X-Owner-Key": "owner-consent-test"},
                    data={
                        "resume_text": "Python engineer",
                        "jd_text": "Backend role",
                        "data_consent": "v0",
                    },
                )
                assert wrong_consent.status_code == 400
                assert wrong_consent.json()["error"]["code"] == "consent_required"

            await _drain_background(app)
            assert planner_calls == 0


async def test_session_lifecycle_plan_preview_owner_isolation_consent_end_report_transcript() -> (
    None
):
    created: list[str] = []
    plan = make_sample_plan()
    assessor_mode = "quota"

    async def fake_build_plan(
        resume: str, jd: str, prefs: dict, *, ledger: Any = None
    ) -> InterviewPlan:
        return plan

    class _FakeAssessor:
        async def assess(self, p: InterviewPlan, turns: list[TurnRecord]) -> ReportSchema:
            if assessor_mode == "quota":
                raise LlmUnavailable("quota")
            return _fake_report()

    offline = OfflineAdapters(build_plan=fake_build_plan)
    async with neon_session_factory() as (_, factory):
        settings = make_test_settings(resume_max_chars=500, jd_max_chars=300)
        ledger = _AlwaysBudgetLedger()
        report_jobs = ReportJobRunner(
            factory,
            settings,
            ledger=ledger,
            assessor_factory=lambda: _FakeAssessor(),
        )
        app = create_app(
            settings,
            session_factory=factory,
            ledger=ledger,
            report_jobs=report_jobs,
            offline=offline,
            preimport=False,
            enable_purge_loop=False,
        )
        try:
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client,
            ):
                owner_a = {"X-Owner-Key": f"owner-a-{uuid.uuid4()}"}
                owner_b = {"X-Owner-Key": f"owner-b-{uuid.uuid4()}"}

                # Create session with long resume so trimmed.resume == True.
                create_res = await client.post(
                    "/api/sessions",
                    headers=owner_a,
                    data={
                        "resume_text": "Experienced Python backend engineer. " * 40,
                        "jd_text": "Hiring backend engineer for Redis and Kubernetes.",
                        "prefs": json.dumps({"duration_min": 8, "focus": ["Redis"]}),
                        "data_consent": "v1",
                    },
                )
                assert create_res.status_code == 201
                assert create_res.headers.get("cache-control") == "no-store"
                body = create_res.json()
                sid = body["id"]
                created.append(sid)
                assert body["status"] == "draft"
                assert body["trimmed"] == {"resume": True, "jd": False}

                await _drain_background(app)

                # GET session -> planned, preview has topic names + why, NEVER exact questions.
                get_res = await client.get(f"/api/sessions/{sid}", headers=owner_a)
                assert get_res.status_code == 200
                assert get_res.headers.get("cache-control") == "no-store"
                sess_json = get_res.json()
                assert sess_json["status"] == "planned"
                assert sess_json["role_title"] == "Senior Backend Engineer"
                assert sess_json["recording_consent"] is False
                assert sess_json["error"] is None
                assert sess_json["limits"] == {"duration_min": 8}
                preview = sess_json["plan_preview"]
                assert len(preview["topics"]) == 2
                assert preview["topics"][0]["name"] == "Redis caching architecture"
                assert preview["topics"][0]["why"]
                assert preview["requirements"] == [
                    {"text": "Distributed caching with Redis", "priority": "must"},
                    {"text": "Kubernetes deployments", "priority": "nice"},
                ]
                assert "SECRET_EXACT_Q1" not in get_res.text
                assert "SECRET_EXACT_Q2" not in get_res.text

                # Owner B is completely isolated (404 on every owner-scoped endpoint).
                for method, path, extra in [
                    ("GET", f"/api/sessions/{sid}", {}),
                    (
                        "POST",
                        f"/api/sessions/{sid}/consent",
                        {"json": {"notice_version": "v1", "echo_mode": "headset"}},
                    ),
                    ("POST", f"/api/sessions/{sid}/end", {}),
                    ("GET", f"/api/sessions/{sid}/report", {}),
                    ("POST", f"/api/sessions/{sid}/report/retry", {}),
                    ("GET", f"/api/sessions/{sid}/transcript", {}),
                ]:
                    blocked = await client.request(method, path, headers=owner_b, **extra)
                    assert blocked.status_code == 404
                    assert blocked.json()["error"]["code"] == "not_found"
                    assert blocked.headers.get("cache-control") == "no-store"

                # Recording consent -> 204, status becomes consented.
                consent_res = await client.post(
                    f"/api/sessions/{sid}/consent",
                    headers=owner_a,
                    json={"notice_version": "v1", "echo_mode": "speakers"},
                )
                assert consent_res.status_code == 204
                assert consent_res.headers.get("cache-control") == "no-store"

                after_consent = (await client.get(f"/api/sessions/{sid}", headers=owner_a)).json()
                assert after_consent["status"] == "consented"
                assert after_consent["recording_consent"] is True

                # Seed turns to check transcript rendering (interviewer spoken_text + decision).
                async with factory() as db, db.begin():
                    db.add_all(
                        [
                            Turn(
                                session_id=uuid.UUID(sid),
                                seq=1,
                                role="interviewer",
                                text="Full generated interviewer question that was interrupted.",
                                spoken_text="Full generated interviewer...",
                                interrupted=True,
                                topic_id="T1",
                                decision="opening",
                            ),
                            Turn(
                                session_id=uuid.UUID(sid),
                                seq=2,
                                role="candidate",
                                text="I built the Redis read-through cache myself.",
                                topic_id="T1",
                            ),
                        ]
                    )

                transcript_res = await client.get(
                    f"/api/sessions/{sid}/transcript", headers=owner_a
                )
                assert transcript_res.status_code == 200
                assert transcript_res.headers.get("cache-control") == "no-store"
                turns = transcript_res.json()["turns"]
                assert len(turns) == 2
                assert turns[0]["role"] == "interviewer"
                assert turns[0]["spoken_text"] == "Full generated interviewer..."
                assert turns[0]["text"] == "Full generated interviewer..."
                assert turns[0]["decision"] == "opening"
                assert turns[1]["role"] == "candidate"
                assert turns[1]["text"] == "I built the Redis read-through cache myself."

                # End session -> 202; first report run hits quota -> pending + error="quota".
                end_res = await client.post(f"/api/sessions/{sid}/end", headers=owner_a)
                assert end_res.status_code == 202
                assert end_res.headers.get("cache-control") == "no-store"
                await _drain_background(app)

                rep_quota = await client.get(f"/api/sessions/{sid}/report", headers=owner_a)
                assert rep_quota.status_code == 200
                assert rep_quota.json() == {"status": "pending", "report": None, "error": "quota"}

                # Retry after quota recovers -> 202 -> ready.
                assessor_mode = "ok"
                retry_res = await client.post(f"/api/sessions/{sid}/report/retry", headers=owner_a)
                assert retry_res.status_code == 202
                await _drain_background(app)

                rep_ready = await client.get(f"/api/sessions/{sid}/report", headers=owner_a)
                assert rep_ready.status_code == 200
                assert rep_ready.json()["status"] == "ready"
                assert rep_ready.json()["report"]["headline"]["demonstrated"] == 1

                # Mark session expired -> treated as gone (404) on every read.
                async with factory() as db, db.begin():
                    await db.execute(
                        update(Session)
                        .where(Session.id == uuid.UUID(sid))
                        .values(expires_at=datetime.now(UTC) - timedelta(seconds=1))
                    )
                assert (
                    await client.get(f"/api/sessions/{sid}", headers=owner_a)
                ).status_code == 404
                assert (
                    await client.get(f"/api/sessions/{sid}/transcript", headers=owner_a)
                ).status_code == 404
                assert (
                    await client.get(f"/api/sessions/{sid}/report", headers=owner_a)
                ).status_code == 404
        finally:
            await _cleanup_sessions(factory, created)


async def test_sample_session_skips_planner_and_planning_failure_sets_failed_error() -> None:
    created: list[str] = []
    planner_calls = 0

    async def failing_planner(
        resume: str, jd: str, prefs: dict, *, ledger: Any = None
    ) -> InterviewPlan:
        nonlocal planner_calls
        planner_calls += 1
        raise RuntimeError("upstream planner failure")

    offline = OfflineAdapters(build_plan=failing_planner)
    async with neon_session_factory() as (_, factory):
        app = create_app(
            make_test_settings(),
            session_factory=factory,
            ledger=_AlwaysBudgetLedger(),
            offline=offline,
            preimport=False,
            enable_purge_loop=False,
        )
        try:
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client,
            ):
                owner = {"X-Owner-Key": f"owner-sample-{uuid.uuid4()}"}

                # Sample endpoint must NOT call planner.
                sample_res = await client.post("/api/sessions/sample", headers=owner)
                assert sample_res.status_code == 201
                assert sample_res.headers.get("cache-control") == "no-store"
                sample_body = sample_res.json()
                created.append(sample_body["id"])
                assert sample_body["status"] == "planned"
                assert planner_calls == 0

                # Failing planner transitions draft -> failed with error="planning_failed".
                fail_res = await client.post(
                    "/api/sessions",
                    headers=owner,
                    data={
                        "resume_text": "Backend engineer with Redis experience",
                        "jd_text": "Hiring backend engineer",
                        "data_consent": "v1",
                    },
                )
                assert fail_res.status_code == 201
                fail_sid = fail_res.json()["id"]
                created.append(fail_sid)
                await _drain_background(app)
                assert planner_calls == 1

                got = (await client.get(f"/api/sessions/{fail_sid}", headers=owner)).json()
                assert got["status"] == "failed"
                assert got["error"] == "planning_failed"
        finally:
            await _cleanup_sessions(factory, created)


async def test_upload_errors_daily_budget_and_cf_ip_rate_limiting() -> None:
    created: list[str] = []
    extract_mode = "ok"

    def fake_extract(data: bytes, filename: str) -> ExtractResult:
        if extract_mode == "scanned":
            raise ScannedDocumentError("Looks scanned; paste text instead.")
        if extract_mode == "invalid":
            raise InvalidDocumentError("Corrupt file.")
        return ExtractResult(text="A" * 300, pages=1, kind="pdf", warnings=[])

    async def fake_plan(resume: str, jd: str, prefs: dict, *, ledger: Any = None) -> InterviewPlan:
        return make_sample_plan()

    offline = OfflineAdapters(extract_text=fake_extract, build_plan=fake_plan)
    ledger = _AlwaysBudgetLedger(available=True)
    limiter = IpRateLimiter(session_per_hour=2, sample_per_hour=10)

    async with neon_session_factory() as (_, factory):
        app = create_app(
            make_test_settings(),
            session_factory=factory,
            ledger=ledger,
            rate_limiter=limiter,
            offline=offline,
            preimport=False,
            enable_purge_loop=False,
        )
        try:
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client,
            ):
                owner = {"X-Owner-Key": f"owner-err-{uuid.uuid4()}"}

                # Oversized upload (>3 MB) -> 413 too_large (different CF IP to not burn limit).
                too_big = await client.post(
                    "/api/sessions",
                    headers={**owner, "CF-Connecting-IP": "198.51.100.1"},
                    data={"jd_text": "Role", "data_consent": "v1"},
                    files={
                        "resume_file": (
                            "big.pdf",
                            b"%PDF-" + b"x" * (3 * 1024 * 1024),
                            "application/pdf",
                        )
                    },
                )
                assert too_big.status_code == 413
                assert too_big.json()["error"]["code"] == "too_large"

                # Scanned PDF -> 422 scanned_pdf.
                extract_mode = "scanned"
                scanned = await client.post(
                    "/api/sessions",
                    headers={**owner, "CF-Connecting-IP": "198.51.100.2"},
                    data={"jd_text": "Role", "data_consent": "v1"},
                    files={"resume_file": ("scan.pdf", b"%PDF-tiny", "application/pdf")},
                )
                assert scanned.status_code == 422
                assert scanned.json()["error"]["code"] == "scanned_pdf"

                # Corrupt file -> 400 invalid_file.
                extract_mode = "invalid"
                invalid = await client.post(
                    "/api/sessions",
                    headers={**owner, "CF-Connecting-IP": "198.51.100.3"},
                    data={"jd_text": "Role", "data_consent": "v1"},
                    files={"resume_file": ("bad.pdf", b"not-a-pdf", "application/pdf")},
                )
                assert invalid.status_code == 400
                assert invalid.json()["error"]["code"] == "invalid_file"

                # Daily budget exhausted -> 429 daily_budget.
                extract_mode = "ok"
                ledger.available = False
                budget_out = await client.post(
                    "/api/sessions",
                    headers={**owner, "CF-Connecting-IP": "198.51.100.4"},
                    data={
                        "resume_text": "Resume text",
                        "jd_text": "JD text",
                        "data_consent": "v1",
                    },
                )
                assert budget_out.status_code == 429
                assert budget_out.json()["error"]["code"] == "daily_budget"

                # CF-Connecting-IP rate limit cannot be bypassed by spoofing X-Forwarded-For.
                ledger.available = True
                for attempt in range(2):
                    ok = await client.post(
                        "/api/sessions",
                        headers={
                            **owner,
                            "CF-Connecting-IP": "203.0.113.55",
                            "X-Forwarded-For": f"10.0.0.{attempt + 1}",
                        },
                        data={
                            "resume_text": "Resume text",
                            "jd_text": "JD text",
                            "data_consent": "v1",
                        },
                    )
                    assert ok.status_code == 201
                    created.append(ok.json()["id"])

                blocked = await client.post(
                    "/api/sessions",
                    headers={
                        **owner,
                        "CF-Connecting-IP": "203.0.113.55",
                        "X-Forwarded-For": "10.0.0.99",
                    },
                    data={
                        "resume_text": "Resume text",
                        "jd_text": "JD text",
                        "data_consent": "v1",
                    },
                )
                assert blocked.status_code == 429
                assert blocked.json()["error"]["code"] == "rate_limited"
                # Spoofed X-Forwarded-For without CF-Connecting-IP still hits client.host.
                for attempt in range(2):
                    ok = await client.post(
                        "/api/sessions",
                        headers={
                            **owner,
                            "X-Forwarded-For": f"192.0.2.{attempt + 1}",
                        },
                        data={
                            "resume_text": "Resume text",
                            "jd_text": "JD text",
                            "data_consent": "v1",
                        },
                    )
                    assert ok.status_code == 201
                    created.append(ok.json()["id"])

                blocked_no_cf = await client.post(
                    "/api/sessions",
                    headers={
                        **owner,
                        "X-Forwarded-For": "192.0.2.99",
                    },
                    data={
                        "resume_text": "Resume text",
                        "jd_text": "JD text",
                        "data_consent": "v1",
                    },
                )
                assert blocked_no_cf.status_code == 429
                assert blocked_no_cf.json()["error"]["code"] == "rate_limited"
                await _drain_background(app)
        finally:
            await _cleanup_sessions(factory, created)


async def test_get_report_restarts_expired_lease_via_http() -> None:
    created: list[str] = []
    calls = 0

    class _CountingAssessor:
        async def assess(self, p: InterviewPlan, turns: list[TurnRecord]) -> ReportSchema:
            nonlocal calls
            calls += 1
            return _fake_report()

    async with neon_session_factory() as (_, factory):
        settings = make_test_settings()
        ledger = _AlwaysBudgetLedger()
        report_jobs = ReportJobRunner(
            factory,
            settings,
            ledger=ledger,
            assessor_factory=lambda: _CountingAssessor(),
        )
        app = create_app(
            settings,
            session_factory=factory,
            ledger=ledger,
            report_jobs=report_jobs,
            preimport=False,
            enable_purge_loop=False,
        )
        try:
            async with (
                app.router.lifespan_context(app),
                httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://test"
                ) as client,
            ):
                owner = {"X-Owner-Key": f"owner-lease-{uuid.uuid4()}"}
                sample_res = await client.post("/api/sessions/sample", headers=owner)
                assert sample_res.status_code == 201
                sid = sample_res.json()["id"]
                created.append(sid)

                # Seed an expired running lease directly in reports.
                async with factory() as db, db.begin():
                    db.add(
                        Report(
                            session_id=uuid.UUID(sid),
                            status="running",
                            input_last_seq=0,
                            attempt=1,
                            lease_until=datetime.now(UTC) - timedelta(seconds=30),
                        )
                    )

                first = await client.get(f"/api/sessions/{sid}/report", headers=owner)
                assert first.status_code == 200
                assert first.json()["status"] in {"pending", "running"}

                await _drain_background(app)
                assert calls == 1

                second = await client.get(f"/api/sessions/{sid}/report", headers=owner)
                assert second.status_code == 200
                assert second.json()["status"] == "ready"
        finally:
            await _cleanup_sessions(factory, created)
