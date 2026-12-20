"""Session lifecycle, consent, report, and transcript REST endpoints."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import threading
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, Request, Response, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.protocol import NOTICE_VERSION
from app.core.types import InterviewPlan
from app.models import Event, Report, Session, Turn
from app.services.errors import ApiError
from app.services.offline_seam import OfflineAdapters
from app.services.owner import require_owner_key
from app.services.purge import (
    PurgeScheduler,
    default_expires_at,
    not_expired_clause,
    session_ttl_days,
)
from app.services.quota import excluded_from_demo_reserve
from app.services.ratelimit import IpRateLimiter, RateLimitBucket, extract_client_ip

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 3 * 1024 * 1024
# Room for the JD text and multipart framing next to a maximum-size résumé file.
MAX_CREATE_BODY_BYTES = MAX_UPLOAD_BYTES + 256 * 1024
EXTRACT_TIMEOUT_SECONDS = 10.0
# Creating sessions is what a lockout script would repeat, and a /48 holds 65,536 /64s.
CREATE_IPV6_PREFIX = 48
PARSE_SLOT_WAIT_STEPS = 30  # x 0.1 s
ALLOWED_DURATIONS = frozenset({3, 5, 8, 10})


class _ParseSlot:
    """One résumé parse per process at a time. A parser thread we stopped waiting for keeps
    the CPU until it sees the cancel flag, so a burst of uploads must not stack them up."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._busy = False

    def try_take(self) -> bool:
        with self._lock:
            if self._busy:
                return False
            self._busy = True
            return True

    def give_back(self) -> None:
        with self._lock:
            self._busy = False


class _ParseTicket:
    """Decides who frees the slot: the parser thread if it starts, else the request."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._claimed = False

    def claim(self) -> bool:
        with self._lock:
            if self._claimed:
                return False
            self._claimed = True
            return True


_PARSE_SLOT = _ParseSlot()
_NO_STORE = {"Cache-Control": "no-store"}

router = APIRouter(prefix="/api/sessions")


class ConsentBody(BaseModel):
    notice_version: str = ""
    echo_mode: str = ""


def _parse_uuid_or_404(raw_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(raw_id)
    except (ValueError, TypeError) as exc:
        raise ApiError(404, "not_found", "Session not found.") from exc


def _require_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory = getattr(request.app.state, "session_factory", None)
    if factory is None:
        raise ApiError(503, "capacity", "Database is not ready.")
    return factory


def _parse_prefs(raw_prefs: str | None) -> dict[str, Any]:
    if not raw_prefs or not raw_prefs.strip():
        return {"duration_min": 5, "focus": []}
    try:
        parsed = json.loads(raw_prefs)
    except (ValueError, RecursionError) as exc:
        raise ApiError(400, "invalid_file", "prefs must be valid JSON.") from exc
    if not isinstance(parsed, dict):
        raise ApiError(400, "invalid_file", "prefs must be a JSON object.")

    raw_dur = parsed.get("duration_min", 5)
    try:
        duration_min = int(raw_dur)
    except (TypeError, ValueError) as exc:
        raise ApiError(400, "invalid_file", "duration_min must be 3, 5, 8, or 10.") from exc
    if duration_min not in ALLOWED_DURATIONS:
        raise ApiError(400, "invalid_file", "duration_min must be 3, 5, 8, or 10.")

    raw_focus = parsed.get("focus", [])
    if not isinstance(raw_focus, list) or not all(isinstance(x, str) for x in raw_focus):
        raise ApiError(400, "invalid_file", "focus must be a list of strings.")
    focus = [item.strip() for item in raw_focus if item.strip()][:10]
    return {"duration_min": duration_min, "focus": focus}


def build_plan_preview(plan_data: dict[str, Any] | None) -> dict[str, Any] | None:
    """Project InterviewPlan into topic names + evidence-based one-line 'why' (never questions)."""
    if not plan_data:
        return None
    plan = InterviewPlan.model_validate(plan_data)
    req_by_id = {req.id: req for req in plan.requirements}
    ev_by_req = {ev.req_id: ev for ev in plan.evidence_map}

    topics_preview: list[dict[str, str]] = []
    for topic in plan.topics:
        why = _summarize_topic_why(topic.name, topic.requirement_ids, req_by_id, ev_by_req)
        topics_preview.append({"name": topic.name, "why": why})

    reqs_preview = [{"text": r.text, "priority": r.priority} for r in plan.requirements]
    return {"topics": topics_preview, "requirements": reqs_preview}


def _summarize_topic_why(
    topic_name: str,
    requirement_ids: list[str],
    req_by_id: dict[str, Any],
    ev_by_req: dict[str, Any],
) -> str:
    missing: list[str] = []
    weak: list[str] = []
    strong: list[str] = []
    for req_id in requirement_ids:
        req = req_by_id.get(req_id)
        label = req.text if req is not None else req_id
        ev = ev_by_req.get(req_id)
        status = ev.status if ev is not None else "not_in_resume"
        if status == "not_in_resume":
            missing.append(label)
        elif status == "weak_claim":
            weak.append(label)
        else:
            strong.append(label)

    if missing:
        return f"JD asks for {missing[0]}; not shown on résumé, so we'll explore it."
    if weak:
        return f"Résumé mentions {weak[0]} briefly; we'll probe for depth and outcomes."
    if strong:
        return f"Strong résumé match on {strong[0]}; we'll verify ownership and trade-offs."
    return f"Covers {topic_name} from the job description."


def _classify_extract_error(exc: Exception) -> ApiError:
    # Match subclass names so lazy/injected offline errors map cleanly without hard imports.
    mro_names = {cls.__name__ for cls in type(exc).__mro__}
    if "DocumentTooLargeError" in mro_names:
        return ApiError(413, "too_large", str(exc) or "Uploaded file exceeds size or page limits.")
    if "ScannedDocumentError" in mro_names:
        return ApiError(
            422,
            "scanned_pdf",
            str(exc) or "This document looks scanned. Please paste your résumé text instead.",
        )
    if "InvalidDocumentError" in mro_names or "DocumentError" in mro_names:
        return ApiError(400, "invalid_file", str(exc) or "Could not read the uploaded file.")
    return ApiError(400, "invalid_file", "Could not read the uploaded file.")


async def _load_owned_session(
    db: AsyncSession,
    sid: uuid.UUID,
    owner_hash: str,
    *,
    now: datetime | None = None,
) -> Session:
    row = (
        await db.execute(
            select(Session).where(
                Session.id == sid,
                Session.owner_key_hash == owner_hash,
                not_expired_clause(now),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise ApiError(404, "not_found", "Session not found.")
    return row


def _rate_limit(request: Request, bucket: RateLimitBucket) -> None:
    rate_limiter: IpRateLimiter = request.app.state.rate_limiter
    if not rate_limiter.allow(bucket, extract_client_ip(request)):
        raise ApiError(429, "rate_limited", "Too many requests. Please try again later.")


async def _run_background_planning(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    offline: OfflineAdapters,
    settings: Settings,
    ledger: Any,
    session_id: uuid.UUID,
    resume_text: str,
    jd_text: str,
    prefs: dict[str, Any],
    env_tag: str,
) -> None:
    try:
        with excluded_from_demo_reserve():
            plan = await offline.plan(
                resume_text,
                jd_text,
                prefs,
                ledger=ledger,
                settings=settings,
            )
        now = datetime.now(UTC)
        async with session_factory() as db, db.begin():
            await db.execute(
                update(Session)
                .where(Session.id == session_id, Session.status == "draft")
                .values(
                    status="planned",
                    role_title=plan.role_title,
                    plan=plan.model_dump(mode="json"),
                    keyterms=list(plan.keyterms),
                    updated_at=now,
                )
            )
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.warning("Background planning failed (%s)", type(exc).__name__)
        now = datetime.now(UTC)
        try:
            async with session_factory() as db, db.begin():
                await db.execute(
                    update(Session)
                    .where(Session.id == session_id, Session.status == "draft")
                    .values(
                        status="failed",
                        end_reason="planning_failed",
                        updated_at=now,
                    )
                )
                db.add(
                    Event(
                        session_id=session_id,
                        type="planning_failed",
                        payload={"error_type": type(exc).__name__},
                        env=env_tag,
                    )
                )
        except Exception as db_exc:
            logger.warning("Failed to record planning failure (%s)", type(db_exc).__name__)


@router.post("")
async def create_session(
    request: Request,
    owner_hash: Annotated[str, Depends(require_owner_key)],
    resume_file: Annotated[UploadFile | None, File()] = None,
    resume_text: Annotated[str | None, Form()] = None,
    jd_text: Annotated[str | None, Form()] = None,
    prefs: Annotated[str | None, Form()] = None,
    data_consent: Annotated[str | None, Form()] = None,
) -> JSONResponse:
    """Create a draft session after verifying consent, limits, and inputs; plan in background."""
    # M9: consent MUST be verified before any file/LLM processing.
    if (data_consent or "").strip() != NOTICE_VERSION:
        raise ApiError(
            400,
            "consent_required",
            "Data processing consent (v1) is required before creating a session.",
        )

    rate_limiter: IpRateLimiter = request.app.state.rate_limiter
    client_ip = extract_client_ip(request, ipv6_prefix=CREATE_IPV6_PREFIX)
    if not rate_limiter.allow("session_create", client_ip):
        raise ApiError(429, "rate_limited", "Too many session requests. Please try again later.")

    settings: Settings = request.app.state.settings
    offline: OfflineAdapters = request.app.state.offline
    session_factory = _require_session_factory(request)
    ledger = getattr(request.app.state, "ledger", None)

    normalized_prefs = _parse_prefs(prefs)

    raw_jd = (jd_text or "").strip()
    if not raw_jd:
        raise ApiError(400, "invalid_file", "Job description text is required.")

    raw_resume = ""
    if resume_file is not None and (resume_file.filename or "").strip():
        data = await resume_file.read(MAX_UPLOAD_BYTES + 1)
        if len(data) > MAX_UPLOAD_BYTES:
            raise ApiError(413, "too_large", "Resume file must be 3 MB or smaller.")
        if data:
            # Most parses take well under a second: wait briefly rather than refuse.
            for _ in range(PARSE_SLOT_WAIT_STEPS):
                if _PARSE_SLOT.try_take():
                    break
                await asyncio.sleep(0.1)
            else:
                rate_limiter.refund("session_create", client_ip)
                raise ApiError(
                    429,
                    "rate_limited",
                    "Another résumé is being read right now. Please try again in a few seconds, "
                    "or paste your résumé text instead.",
                )
            cancel_parse = threading.Event()
            ticket = _ParseTicket()
            filename = resume_file.filename or ""
            resume_parser = getattr(request.app.state, "resume_parser", None)

            def parse() -> Any:
                if not ticket.claim():
                    raise TimeoutError  # The request gave up before this thread started.
                try:
                    if resume_parser is not None and offline.extract_text is None:
                        return resume_parser.extract(data, filename, cancel_parse)
                    return offline.extract(data, filename, cancel_parse)
                finally:
                    _PARSE_SLOT.give_back()

            try:
                extracted = await asyncio.wait_for(
                    asyncio.to_thread(parse), timeout=EXTRACT_TIMEOUT_SECONDS
                )
            except TimeoutError as exc:
                raise ApiError(
                    400,
                    "invalid_file",
                    "Document took too long to parse. Please paste your résumé text instead.",
                ) from exc
            except Exception as exc:
                raise _classify_extract_error(exc) from exc
            finally:
                # Stops a parser thread we are no longer waiting for (timeout or disconnect).
                cancel_parse.set()
                if ticket.claim():
                    _PARSE_SLOT.give_back()  # The thread never started, so it never will.
            raw_resume = (extracted.text if hasattr(extracted, "text") else str(extracted)).strip()
        elif resume_text and resume_text.strip():
            raw_resume = resume_text.strip()
        else:
            raise ApiError(400, "invalid_file", "Uploaded résumé file is empty.")
    elif resume_text and resume_text.strip():
        raw_resume = resume_text.strip()
    else:
        raise ApiError(400, "invalid_file", "Provide either resume_file or resume_text.")

    if not raw_resume:
        raise ApiError(400, "invalid_file", "Provide either resume_file or resume_text.")

    prepared_resume, prepared_jd, raw_trimmed = offline.prepare(raw_resume, raw_jd, settings)
    trimmed = {
        "resume": bool(
            raw_trimmed["resume"] if isinstance(raw_trimmed, dict) else raw_trimmed.resume
        ),
        "jd": bool(raw_trimmed["jd"] if isinstance(raw_trimmed, dict) else raw_trimmed.jd),
    }

    # M3 / M10: durable global daily budget in Neon is the primary guard.
    if ledger is not None and hasattr(ledger, "has_budget_for_any"):
        with excluded_from_demo_reserve():
            has_budget = await ledger.has_budget_for_any(settings.llm_offline_order)
        if not has_budget:
            raise ApiError(
                429,
                "daily_budget",
                "Demo capacity has been reached for today. Please try again tomorrow.",
            )

    # Every new session runs the planner, so all callers together get a ceiling too. Taken
    # last, so requests turned away for bad input don't use up everyone's slots.
    if not rate_limiter.allow("session_create_global", "*"):
        raise ApiError(429, "rate_limited", "Too many session requests. Please try again later.")

    now = datetime.now(UTC)
    sid = uuid.uuid4()
    env_tag = "prod" if settings.env == "production" else "local"

    async with session_factory() as db, db.begin():
        db.add(
            Session(
                id=sid,
                owner_key_hash=owner_hash,
                status="draft",
                resume_text=prepared_resume,
                jd_text=prepared_jd,
                jd_sha256=hashlib.sha256(prepared_jd.encode("utf-8")).hexdigest(),
                prefs=normalized_prefs,
                consent={
                    "data_processing": {
                        "version": NOTICE_VERSION,
                        "accepted_at": now.isoformat(),
                        "processors": ["Gnani", "Groq"],
                    },
                    "recording": False,
                },
                expires_at=default_expires_at(now),
            )
        )
        db.add(
            Event(
                session_id=sid,
                type="session_created",
                payload={"sample": False, "trimmed": trimmed},
                env=env_tag,
            )
        )

    bg_tasks: set[asyncio.Task[Any]] = request.app.state.background_tasks
    task = asyncio.create_task(
        _run_background_planning(
            session_factory=session_factory,
            offline=offline,
            settings=settings,
            ledger=ledger,
            session_id=sid,
            resume_text=prepared_resume,
            jd_text=prepared_jd,
            prefs=normalized_prefs,
            env_tag=env_tag,
        )
    )
    bg_tasks.add(task)
    task.add_done_callback(bg_tasks.discard)
    PurgeScheduler.kick_from(request.app.state)

    return JSONResponse(
        status_code=201,
        content={"id": str(sid), "status": "draft", "trimmed": trimmed},
        headers=_NO_STORE,
    )


@router.post("/sample")
async def create_sample_session(
    request: Request,
    owner_hash: str = Depends(require_owner_key),
) -> JSONResponse:
    """Create a pre-planned sample session without making any LLM planner call."""
    rate_limiter: IpRateLimiter = request.app.state.rate_limiter
    client_ip = extract_client_ip(request, ipv6_prefix=CREATE_IPV6_PREFIX)
    if not rate_limiter.allow("sample_create", client_ip):
        raise ApiError(429, "rate_limited", "Too many sample requests. Please try again later.")
    # Every sample spends the shared demo reserve, so all callers together get a ceiling too.
    if not rate_limiter.allow("sample_create_global", "*"):
        raise ApiError(429, "rate_limited", "Too many sample requests. Please try again later.")

    settings: Settings = request.app.state.settings
    offline: OfflineAdapters = request.app.state.offline
    session_factory = _require_session_factory(request)

    resume_text, jd_text, plan = offline.sample()
    now = datetime.now(UTC)
    sid = uuid.uuid4()
    env_tag = "prod" if settings.env == "production" else "local"

    async with session_factory() as db, db.begin():
        db.add(
            Session(
                id=sid,
                owner_key_hash=owner_hash,
                status="planned",
                role_title=plan.role_title,
                resume_text=resume_text,
                jd_text=jd_text,
                jd_sha256=hashlib.sha256(jd_text.encode("utf-8")).hexdigest(),
                prefs={"duration_min": 5, "focus": []},
                plan=plan.model_dump(mode="json"),
                keyterms=list(plan.keyterms),
                consent={
                    "data_processing": {
                        "version": NOTICE_VERSION,
                        "accepted_at": now.isoformat(),
                        "sample": True,
                    },
                    "recording": False,
                },
                expires_at=default_expires_at(now),
            )
        )
        db.add(
            Event(
                session_id=sid,
                type="session_created",
                payload={"sample": True},
                env=env_tag,
            )
        )

    return JSONResponse(
        status_code=201,
        content={"id": str(sid), "status": "planned"},
        headers=_NO_STORE,
    )


@router.get("/{session_id}")
async def get_session(
    session_id: str,
    request: Request,
    owner_hash: str = Depends(require_owner_key),
) -> JSONResponse:
    """Return session status, safe plan preview (no exact questions), consent, and limits."""
    sid = _parse_uuid_or_404(session_id)
    session_factory = _require_session_factory(request)
    settings: Settings = request.app.state.settings

    async with session_factory() as db:
        row = await _load_owned_session(db, sid, owner_hash)

    prefs = dict(row.prefs or {"duration_min": 5, "focus": []})
    raw_duration = int(prefs.get("duration_min") or 5)
    duration_limit = min(max(raw_duration, 1), settings.max_session_minutes)

    return JSONResponse(
        status_code=200,
        content={
            "id": str(row.id),
            "status": row.status,
            "role_title": row.role_title,
            "prefs": prefs,
            "plan_preview": build_plan_preview(row.plan),
            "recording_consent": bool((row.consent or {}).get("recording")),
            "error": row.end_reason if row.status == "failed" else None,
            "limits": {"duration_min": duration_limit},
        },
        headers=_NO_STORE,
    )


@router.post("/{session_id}/consent")
async def record_consent(
    session_id: str,
    body: ConsentBody,
    request: Request,
    owner_hash: str = Depends(require_owner_key),
) -> Response:
    """Record AI-disclosure / recording consent and echo_mode, advancing planned -> consented."""
    if body.notice_version.strip() != NOTICE_VERSION:
        raise ApiError(400, "consent_required", "notice_version must be 'v1'.")
    if body.echo_mode not in {"headset", "speakers"}:
        raise ApiError(400, "invalid_file", "echo_mode must be 'headset' or 'speakers'.")

    sid = _parse_uuid_or_404(session_id)
    session_factory = _require_session_factory(request)
    settings: Settings = request.app.state.settings
    env_tag = "prod" if settings.env == "production" else "local"
    now = datetime.now(UTC)

    async with session_factory() as db, db.begin():
        row = await _load_owned_session(db, sid, owner_hash, now=now)
        if row.status in {"draft", "failed", "abandoned", "analyzing", "ready"}:
            raise ApiError(
                409,
                "consent_required",
                f"Cannot record consent while session is in status '{row.status}'.",
            )
        merged_consent = dict(row.consent or {})
        merged_consent.update(
            {
                "recording": True,
                "recording_version": NOTICE_VERSION,
                "recording_accepted_at": now.isoformat(),
                "audio_stored": False,
                "retention_days": session_ttl_days(),
            }
        )
        row.consent = merged_consent
        row.echo_mode = body.echo_mode
        if row.status == "planned":
            row.status = "consented"
        row.updated_at = now
        db.add(
            Event(
                session_id=sid,
                type="consent_recorded",
                payload={"notice_version": NOTICE_VERSION, "echo_mode": body.echo_mode},
                env=env_tag,
            )
        )

    return Response(status_code=204, headers=_NO_STORE)


@router.post("/{session_id}/end")
async def end_session(
    session_id: str,
    request: Request,
    owner_hash: str = Depends(require_owner_key),
) -> JSONResponse:
    """End an interview session and enqueue its background assessment report."""
    sid = _parse_uuid_or_404(session_id)
    _rate_limit(request, "session_end")
    session_factory = _require_session_factory(request)
    now = datetime.now(UTC)

    async with session_factory() as db, db.begin():
        row = await _load_owned_session(db, sid, owner_hash, now=now)
        has_report = False
        if row.status in {"analyzing", "ready"}:
            # Re-running an existing report is Retry's job, under its own limit.
            has_report = (
                await db.execute(select(Report.session_id).where(Report.session_id == sid))
            ).first() is not None
        else:
            await db.execute(
                update(Session)
                .where(Session.id == sid)
                .values(
                    status="analyzing",
                    ended_at=func.coalesce(Session.ended_at, now),
                    end_reason=func.coalesce(Session.end_reason, "candidate_ended"),
                    # Supersedes any live connection so its later writes are fenced off.
                    connection_epoch=Session.connection_epoch + 1,
                    updated_at=now,
                )
            )

    admission = getattr(request.app.state, "admission", None)
    if admission is not None:
        admission.release(str(sid))

    if not has_report:
        await request.app.state.report_jobs.enqueue(str(sid))

    return JSONResponse(
        status_code=202,
        content={"id": str(sid), "status": "analyzing"},
        headers=_NO_STORE,
    )


@router.get("/{session_id}/report")
async def get_report(
    session_id: str,
    request: Request,
    owner_hash: str = Depends(require_owner_key),
) -> JSONResponse:
    """Return report status and payload; restarts expired leases automatically."""
    sid = _parse_uuid_or_404(session_id)
    session_factory = _require_session_factory(request)

    async with session_factory() as db:
        await _load_owned_session(db, sid, owner_hash)

    report_jobs = request.app.state.report_jobs
    payload = await report_jobs.get_or_restart(str(sid))
    return JSONResponse(status_code=200, content=payload, headers=_NO_STORE)


@router.post("/{session_id}/report/retry")
async def retry_report(
    session_id: str,
    request: Request,
    owner_hash: str = Depends(require_owner_key),
) -> JSONResponse:
    """Re-run a failed or quota-parked report; a ready or in-flight report is left alone."""
    sid = _parse_uuid_or_404(session_id)
    _rate_limit(request, "report_retry")
    session_factory = _require_session_factory(request)

    async with session_factory() as db:
        row = await _load_owned_session(db, sid, owner_hash)
        if row.status not in ("analyzing", "ready"):
            raise ApiError(409, "not_ended", "The interview has not ended yet.")
        rep = (
            await db.execute(select(Report).where(Report.session_id == sid))
        ).scalar_one_or_none()

    report_jobs = request.app.state.report_jobs
    if rep is None:
        await report_jobs.enqueue(str(sid))
    elif rep.status == "failed" or (rep.status == "pending" and rep.error is not None):
        await report_jobs.enqueue(str(sid), retry=True)
    return JSONResponse(
        status_code=202,
        content={"id": str(sid), "status": "pending"},
        headers=_NO_STORE,
    )


@router.get("/{session_id}/transcript")
async def get_transcript(
    session_id: str,
    request: Request,
    owner_hash: str = Depends(require_owner_key),
) -> JSONResponse:
    """Return ordered TurnViews with candidate text, interviewer spoken_text, and decision."""
    sid = _parse_uuid_or_404(session_id)
    session_factory = _require_session_factory(request)

    async with session_factory() as db:
        await _load_owned_session(db, sid, owner_hash)
        rows = (
            (await db.execute(select(Turn).where(Turn.session_id == sid).order_by(Turn.seq.asc())))
            .scalars()
            .all()
        )

    turns = [
        {
            "seq": t.seq,
            "role": t.role,
            "text": (
                t.text
                if t.role == "candidate"
                else (t.spoken_text if t.spoken_text is not None else t.text)
            ),
            "spoken_text": t.spoken_text,
            "interrupted": t.interrupted,
            "topic_id": t.topic_id,
            "decision": t.decision,
            "created_at": t.created_at.isoformat() if t.created_at is not None else None,
        }
        for t in rows
    ]
    return JSONResponse(status_code=200, content={"turns": turns}, headers=_NO_STORE)
