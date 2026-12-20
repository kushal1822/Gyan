from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
from sqlalchemy import delete, update

from app.core.types import DeliveryMetrics, Headline, InterviewPlan, TurnRecord
from app.core.types import Report as ReportSchema
from app.main import create_app
from app.models import Report, Session
from app.services.offline_seam import OfflineAdapters
from app.services.quota import reserve_excluded
from app.services.ratelimit import IpRateLimiter
from app.services.report_jobs import ReportJobRunner
from tests.services._db_helpers import (
    make_sample_plan,
    make_test_settings,
    neon_session_factory,
)


class _FlagRecordingLedger:
    def __init__(self) -> None:
        self.flags: list[tuple[str, bool]] = []

    async def try_reserve(self, provider: Any, *, requests: int = 1, tokens: int = 0) -> bool:
        self.flags.append(("try_reserve", reserve_excluded.get()))
        return True

    async def record(
        self, provider: Any, *, requests: int = 0, tokens: int = 0, units: int = 0
    ) -> None:
        return None

    async def has_budget_for_any(self, providers: Any) -> bool:
        self.flags.append(("has_budget_for_any", reserve_excluded.get()))
        return True


def _report() -> ReportSchema:
    return ReportSchema(
        headline=Headline(demonstrated=0, partial=0, not_demonstrated=0, not_assessed=1, total=1),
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


async def _drain(app: Any) -> None:
    tasks = list(app.state.background_tasks)
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
    await app.state.report_jobs.wait_idle()


async def test_end_and_report_retry_are_rate_limited_per_ip() -> None:
    created: list[str] = []

    class _Assessor:
        async def assess(self, plan: InterviewPlan, turns: list[TurnRecord]) -> ReportSchema:
            return _report()

    async with neon_session_factory() as (_, factory):
        settings = make_test_settings()
        ledger = _FlagRecordingLedger()
        app = create_app(
            settings,
            session_factory=factory,
            ledger=ledger,
            report_jobs=ReportJobRunner(
                factory, settings, ledger=ledger, assessor_factory=lambda: _Assessor()
            ),
            rate_limiter=IpRateLimiter(end_per_hour=2, retry_per_hour=2),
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
                owner = {"X-Owner-Key": f"owner-limits-{uuid.uuid4()}"}
                sample = await client.post("/api/sessions/sample", headers=owner)
                assert sample.status_code == 201
                sid = sample.json()["id"]
                created.append(sid)

                for _ in range(2):
                    assert (
                        await client.post(f"/api/sessions/{sid}/end", headers=owner)
                    ).status_code == 202
                    await _drain(app)
                blocked_end = await client.post(f"/api/sessions/{sid}/end", headers=owner)
                assert blocked_end.status_code == 429
                assert blocked_end.json()["error"]["code"] == "rate_limited"

                for _ in range(2):
                    assert (
                        await client.post(f"/api/sessions/{sid}/report/retry", headers=owner)
                    ).status_code == 202
                    await _drain(app)
                blocked_retry = await client.post(
                    f"/api/sessions/{sid}/report/retry", headers=owner
                )
                assert blocked_retry.status_code == 429
                assert blocked_retry.json()["error"]["code"] == "rate_limited"

                # Another caller is not affected.
                other_ip = {**owner, "CF-Connecting-IP": "198.51.100.77"}
                assert (
                    await client.post(f"/api/sessions/{sid}/end", headers=other_ip)
                ).status_code == 202
                await _drain(app)
        finally:
            await _cleanup(factory, created)


async def test_report_retry_only_reruns_a_failed_or_quota_parked_report() -> None:
    created: list[str] = []
    calls = 0

    class _Assessor:
        async def assess(self, plan: InterviewPlan, turns: list[TurnRecord]) -> ReportSchema:
            nonlocal calls
            calls += 1
            return _report()

    async with neon_session_factory() as (_, factory):
        settings = make_test_settings()
        ledger = _FlagRecordingLedger()
        app = create_app(
            settings,
            session_factory=factory,
            ledger=ledger,
            report_jobs=ReportJobRunner(
                factory, settings, ledger=ledger, assessor_factory=lambda: _Assessor()
            ),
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
                owner = {"X-Owner-Key": f"owner-retry-{uuid.uuid4()}"}
                sample = await client.post("/api/sessions/sample", headers=owner)
                sid = sample.json()["id"]
                created.append(sid)
                retry = f"/api/sessions/{sid}/report/retry"

                # The interview has not ended, so there is no report to retry.
                early = await client.post(retry, headers=owner)
                assert early.status_code == 409
                await _drain(app)
                assert calls == 0

                assert (
                    await client.post(f"/api/sessions/{sid}/end", headers=owner)
                ).status_code == 202
                await _drain(app)
                assert calls == 1

                # A ready report is not assessed again.
                assert (await client.post(retry, headers=owner)).status_code == 202
                await _drain(app)
                assert calls == 1

                async with factory() as db, db.begin():
                    await db.execute(
                        update(Report)
                        .where(Report.session_id == uuid.UUID(sid))
                        .values(status="failed", error="assessment_failed")
                    )
                assert (await client.post(retry, headers=owner)).status_code == 202
                await _drain(app)
                assert calls == 2
        finally:
            await _cleanup(factory, created)


async def test_ending_an_ended_interview_again_does_not_rerun_its_report() -> None:
    created: list[str] = []
    calls = 0

    class _Assessor:
        async def assess(self, plan: InterviewPlan, turns: list[TurnRecord]) -> ReportSchema:
            nonlocal calls
            calls += 1
            return _report()

    async with neon_session_factory() as (_, factory):
        settings = make_test_settings()
        ledger = _FlagRecordingLedger()
        app = create_app(
            settings,
            session_factory=factory,
            ledger=ledger,
            report_jobs=ReportJobRunner(
                factory, settings, ledger=ledger, assessor_factory=lambda: _Assessor()
            ),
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
                owner = {"X-Owner-Key": f"owner-reend-{uuid.uuid4()}"}
                sample = await client.post("/api/sessions/sample", headers=owner)
                sid = sample.json()["id"]
                created.append(sid)
                end = f"/api/sessions/{sid}/end"
                assert (await client.post(end, headers=owner)).status_code == 202
                await _drain(app)
                assert calls == 1

                async with factory() as db, db.begin():
                    await db.execute(
                        update(Report)
                        .where(Report.session_id == uuid.UUID(sid))
                        .values(status="failed", error="assessment_failed")
                    )
                # Re-running a report is Retry's job, with its own limit.
                assert (await client.post(end, headers=owner)).status_code == 202
                await _drain(app)
                assert calls == 1

                retry = f"/api/sessions/{sid}/report/retry"
                assert (await client.post(retry, headers=owner)).status_code == 202
                await _drain(app)
                assert calls == 2
        finally:
            await _cleanup(factory, created)


async def test_session_creation_has_a_global_hourly_ceiling() -> None:
    created: list[str] = []

    async def fake_build_plan(
        resume: str, jd: str, prefs: dict, *, ledger: Any = None
    ) -> InterviewPlan:
        return make_sample_plan()

    async with neon_session_factory() as (_, factory):
        app = create_app(
            make_test_settings(),
            session_factory=factory,
            ledger=_FlagRecordingLedger(),
            offline=OfflineAdapters(build_plan=fake_build_plan),
            rate_limiter=IpRateLimiter(session_per_hour=5, session_global_per_hour=2),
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
                owner = {"X-Owner-Key": f"owner-global-own-{uuid.uuid4()}"}
                form = {
                    "resume_text": "Python dev",
                    "jd_text": "Backend role",
                    "data_consent": "v1",
                }
                # A request turned away for bad input uses no shared slot.
                no_jd = await client.post(
                    "/api/sessions",
                    headers={**owner, "CF-Connecting-IP": "198.51.100.30"},
                    data={**form, "jd_text": ""},
                )
                assert no_jd.status_code == 400
                for ip in ("198.51.100.31", "198.51.100.32"):
                    ok = await client.post(
                        "/api/sessions", headers={**owner, "CF-Connecting-IP": ip}, data=form
                    )
                    assert ok.status_code == 201
                    created.append(ok.json()["id"])
                await _drain(app)
                third = await client.post(
                    "/api/sessions",
                    headers={**owner, "CF-Connecting-IP": "198.51.100.33"},
                    data=form,
                )
                assert third.status_code == 429
                assert third.json()["error"]["code"] == "rate_limited"
        finally:
            await _cleanup(factory, created)


async def test_sample_creation_has_a_global_hourly_ceiling() -> None:
    created: list[str] = []
    async with neon_session_factory() as (_, factory):
        app = create_app(
            make_test_settings(),
            session_factory=factory,
            rate_limiter=IpRateLimiter(sample_per_hour=5, sample_global_per_hour=2),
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
                owner = {"X-Owner-Key": f"owner-global-{uuid.uuid4()}"}
                for ip in ("198.51.100.21", "198.51.100.22"):
                    ok = await client.post(
                        "/api/sessions/sample", headers={**owner, "CF-Connecting-IP": ip}
                    )
                    assert ok.status_code == 201
                    created.append(ok.json()["id"])
                third = await client.post(
                    "/api/sessions/sample", headers={**owner, "CF-Connecting-IP": "198.51.100.23"}
                )
                assert third.status_code == 429
                assert third.json()["error"]["code"] == "rate_limited"
        finally:
            await _cleanup(factory, created)


async def test_session_creation_limits_count_an_ipv6_48_as_one_caller() -> None:
    created: list[str] = []
    async with neon_session_factory() as (_, factory):
        app = create_app(
            make_test_settings(),
            session_factory=factory,
            rate_limiter=IpRateLimiter(sample_per_hour=1),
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
                owner = {"X-Owner-Key": f"owner-v6-{uuid.uuid4()}"}
                ok = await client.post(
                    "/api/sessions/sample", headers={**owner, "CF-Connecting-IP": "2001:db8:1:2::1"}
                )
                assert ok.status_code == 201
                created.append(ok.json()["id"])
                # A /48 holds 65,536 /64s, so per-/64 keys would be free to rotate.
                same_48 = await client.post(
                    "/api/sessions/sample", headers={**owner, "CF-Connecting-IP": "2001:db8:1:3::1"}
                )
                assert same_48.status_code == 429
        finally:
            await _cleanup(factory, created)


async def test_only_the_sample_interview_may_spend_the_demo_reserve() -> None:
    created: list[str] = []
    planner_flags: list[bool] = []
    assessor_flags: dict[str, bool] = {}

    async def fake_build_plan(
        resume: str, jd: str, prefs: dict, *, ledger: Any = None
    ) -> InterviewPlan:
        planner_flags.append(reserve_excluded.get())
        return make_sample_plan().model_copy(update={"source": "llm"})

    class _Assessor:
        async def assess(self, plan: InterviewPlan, turns: list[TurnRecord]) -> ReportSchema:
            assessor_flags[plan.source] = reserve_excluded.get()
            return _report()

    async with neon_session_factory() as (_, factory):
        settings = make_test_settings()
        ledger = _FlagRecordingLedger()
        app = create_app(
            settings,
            session_factory=factory,
            ledger=ledger,
            offline=OfflineAdapters(build_plan=fake_build_plan),
            report_jobs=ReportJobRunner(
                factory, settings, ledger=ledger, assessor_factory=lambda: _Assessor()
            ),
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
                owner = {"X-Owner-Key": f"owner-reserve-{uuid.uuid4()}"}
                own = await client.post(
                    "/api/sessions",
                    headers=owner,
                    data={
                        "resume_text": "Python engineer",
                        "jd_text": "Backend role",
                        "data_consent": "v1",
                    },
                )
                assert own.status_code == 201
                own_id = own.json()["id"]
                created.append(own_id)
                await _drain(app)
                assert planner_flags == [True]
                assert ledger.flags == [("has_budget_for_any", True)]

                sample = await client.post("/api/sessions/sample", headers=owner)
                assert sample.status_code == 201
                created.append(sample.json()["id"])

                for sid in (own_id, sample.json()["id"]):
                    assert (
                        await client.post(f"/api/sessions/{sid}/end", headers=owner)
                    ).status_code == 202
                    await _drain(app)
                assert assessor_flags == {"llm": True, "sample": False}
        finally:
            await _cleanup(factory, created)


async def test_oversized_upload_is_turned_away_before_the_route_runs() -> None:
    created: list[str] = []

    async def fake_build_plan(
        resume: str, jd: str, prefs: dict, *, ledger: Any = None
    ) -> InterviewPlan:
        return make_sample_plan()

    async with neon_session_factory() as (_, factory):
        app = create_app(
            make_test_settings(),
            session_factory=factory,
            ledger=_FlagRecordingLedger(),
            offline=OfflineAdapters(build_plan=fake_build_plan),
            rate_limiter=IpRateLimiter(session_per_hour=1),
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
                owner = {"X-Owner-Key": f"owner-upload-{uuid.uuid4()}"}
                form = {"jd_text": "Backend role", "data_consent": "v1"}
                huge = await client.post(
                    "/api/sessions",
                    headers={**owner, "Origin": "http://localhost:3000"},
                    data=form,
                    files={"resume_file": ("resume.txt", b"a" * (4 * 1024 * 1024), "text/plain")},
                )
                assert huge.status_code == 413
                assert huge.json()["error"]["code"] == "too_large"
                # The browser can only read the 413 if CORS wraps the body cap.
                assert huge.headers["access-control-allow-origin"] == "http://localhost:3000"

                big_json = await client.post(
                    f"/api/sessions/{uuid.uuid4()}/consent",
                    headers={"Origin": "http://localhost:3000", "Content-Type": "application/json"},
                    content=b'{"notice_version": "' + b"a" * (128 * 1024) + b'"}',
                )
                assert big_json.status_code == 413
                assert big_json.headers["access-control-allow-origin"] == "http://localhost:3000"

                # The rejected upload never reached the route, so it used no rate-limit slot.
                ok = await client.post(
                    "/api/sessions", headers=owner, data={**form, "resume_text": "Python dev"}
                )
                assert ok.status_code == 201
                created.append(ok.json()["id"])
                await _drain(app)

                nested_prefs = await client.post(
                    "/api/sessions",
                    headers={**owner, "CF-Connecting-IP": "203.0.113.9"},
                    data={**form, "resume_text": "Python dev", "prefs": "[" * 5000 + "]" * 5000},
                )
                assert nested_prefs.status_code == 400
        finally:
            await _cleanup(factory, created)


async def test_parse_timeout_stops_the_parser_thread(monkeypatch: Any) -> None:
    import threading

    from app.interview import documents
    from app.routes import sessions as sessions_routes

    stopped = threading.Event()
    seen: dict[str, Any] = {}

    def slow_extract(data: bytes, filename: str, *, cancel: Any = None) -> Any:
        seen["cancel_given"] = cancel is not None
        if cancel is not None and cancel.wait(5.0):
            stopped.set()
        raise documents.ExtractionCancelledError("stopped")

    monkeypatch.setattr(documents, "extract_text", slow_extract)
    monkeypatch.setattr(sessions_routes, "EXTRACT_TIMEOUT_SECONDS", 0.2)

    async with neon_session_factory() as (_, factory):
        app = create_app(
            make_test_settings(),
            session_factory=factory,
            ledger=_FlagRecordingLedger(),
            preimport=False,
            enable_purge_loop=False,
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            res = await client.post(
                "/api/sessions",
                headers={"X-Owner-Key": f"owner-timeout-{uuid.uuid4()}"},
                data={"jd_text": "Backend role", "data_consent": "v1"},
                files={"resume_file": ("resume.pdf", b"%PDF-1.4 slow", "application/pdf")},
            )
            assert res.status_code == 400
            assert res.json()["error"]["code"] == "invalid_file"
            assert await asyncio.to_thread(stopped.wait, 2.0)
            assert seen["cancel_given"] is True


async def test_uploaded_files_are_read_in_a_child_process(monkeypatch: Any) -> None:
    from pathlib import Path

    from app.interview import documents

    def not_here(data: bytes, filename: str, *, cancel: Any = None) -> Any:
        raise AssertionError("the API process itself parsed the upload")

    monkeypatch.setattr(documents, "extract_text", not_here)

    async def fake_build_plan(
        resume: str, jd: str, prefs: dict, *, ledger: Any = None
    ) -> InterviewPlan:
        return make_sample_plan()

    created: list[str] = []
    sample_pdf = Path(__file__).resolve().parents[3] / "samples" / "sample-resume.pdf"
    async with neon_session_factory() as (_, factory):
        app = create_app(
            make_test_settings(resume_parse_isolated=True),
            session_factory=factory,
            ledger=_FlagRecordingLedger(),
            offline=OfflineAdapters(build_plan=fake_build_plan),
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
                res = await client.post(
                    "/api/sessions",
                    headers={"X-Owner-Key": f"owner-child-{uuid.uuid4()}"},
                    data={"jd_text": "Backend role", "data_consent": "v1"},
                    files={
                        "resume_file": ("resume.pdf", sample_pdf.read_bytes(), "application/pdf")
                    },
                )
                assert res.status_code == 201
                created.append(res.json()["id"])
                await _drain(app)
        finally:
            await _cleanup(factory, created)


async def test_only_one_resume_is_parsed_at_a_time(monkeypatch: Any) -> None:
    import threading

    from app.interview import documents

    running = threading.Event()
    release = threading.Event()

    def slow_extract(data: bytes, filename: str, *, cancel: Any = None) -> Any:
        running.set()
        release.wait(5.0)
        raise documents.InvalidDocumentError("Could not read PDF file.")

    monkeypatch.setattr(documents, "extract_text", slow_extract)

    async with neon_session_factory() as (_, factory):
        app = create_app(
            make_test_settings(),
            session_factory=factory,
            ledger=_FlagRecordingLedger(),
            rate_limiter=IpRateLimiter(session_per_hour=1),
            preimport=False,
            enable_purge_loop=False,
        )
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as client,
        ):
            form = {"jd_text": "Backend role", "data_consent": "v1"}

            def upload(ip: str) -> Any:
                return client.post(
                    "/api/sessions",
                    headers={"X-Owner-Key": f"owner-slot-{uuid.uuid4()}", "CF-Connecting-IP": ip},
                    data=form,
                    files={"resume_file": ("resume.pdf", b"%PDF-1.4 slow", "application/pdf")},
                )

            first = asyncio.create_task(upload("198.51.100.41"))
            try:
                assert await asyncio.to_thread(running.wait, 2.0)
                busy = await upload("198.51.100.42")
                assert busy.status_code == 429
                assert "paste" in busy.json()["error"]["message"]
            finally:
                release.set()
            assert (await first).status_code == 400
            # The slot is free again once that parse has finished, and being told to retry
            # did not use up that caller's hourly allowance.
            assert (await upload("198.51.100.42")).status_code == 400

            # A parse that ends within a few seconds is waited for, not refused.
            running.clear()
            release.clear()
            first = asyncio.create_task(upload("198.51.100.44"))
            assert await asyncio.to_thread(running.wait, 2.0)
            asyncio.get_running_loop().call_later(0.5, release.set)
            assert (await upload("198.51.100.45")).status_code == 400
            assert (await first).status_code == 400


async def _cleanup(factory: Any, sids: list[str]) -> None:
    if not sids:
        return
    async with factory() as db, db.begin():
        await db.execute(delete(Session).where(Session.id.in_([uuid.UUID(s) for s in sids])))
