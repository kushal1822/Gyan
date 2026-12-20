"""Owner-scoped session history and deletion endpoints."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from fastapi import APIRouter, Depends, Request, Response
from fastapi.responses import JSONResponse
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models import Report, Session
from app.services.errors import ApiError
from app.services.owner import require_owner_key
from app.services.purge import PurgeScheduler, not_expired_clause

_NO_STORE = {"Cache-Control": "no-store"}

router = APIRouter()


def _require_session_factory(request: Request) -> async_sessionmaker[AsyncSession]:
    factory = getattr(request.app.state, "session_factory", None)
    if factory is None:
        raise ApiError(503, "capacity", "Database is not ready.")
    return factory


@router.get("/api/history")
async def list_history(
    request: Request,
    owner_hash: str = Depends(require_owner_key),
) -> JSONResponse:
    """List this owner's non-expired sessions newest first with optional report headline."""
    session_factory = _require_session_factory(request)
    now = datetime.now(UTC)

    async with session_factory() as db:
        rows = (
            await db.execute(
                select(Session, Report)
                .outerjoin(Report, Report.session_id == Session.id)
                .where(
                    Session.owner_key_hash == owner_hash,
                    not_expired_clause(now),
                )
                .order_by(Session.created_at.desc())
            )
        ).all()

    items = []
    for sess, rep in rows:
        headline = None
        if rep is not None and rep.status == "ready" and isinstance(rep.result, dict):
            headline = rep.result.get("headline")
        items.append(
            {
                "id": str(sess.id),
                "role_title": sess.role_title,
                "created_at": sess.created_at.isoformat(),
                "duration_s": sess.active_seconds,
                "status": sess.status,
                "headline": headline,
            }
        )

    PurgeScheduler.kick_from(request.app.state)
    return JSONResponse(status_code=200, content={"sessions": items}, headers=_NO_STORE)


@router.delete("/api/sessions/{session_id}")
async def delete_session(
    session_id: str,
    request: Request,
    owner_hash: str = Depends(require_owner_key),
) -> Response:
    """Delete one owned session (cascades turns, turn_segments, reports, events)."""
    try:
        sid = uuid.UUID(session_id)
    except (ValueError, TypeError) as exc:
        raise ApiError(404, "not_found", "Session not found.") from exc

    session_factory = _require_session_factory(request)
    now = datetime.now(UTC)

    async with session_factory() as db, db.begin():
        res = await db.execute(
            delete(Session).where(
                Session.id == sid,
                Session.owner_key_hash == owner_hash,
                not_expired_clause(now),
            )
        )
        if (res.rowcount or 0) == 0:
            raise ApiError(404, "not_found", "Session not found.")

    admission = getattr(request.app.state, "admission", None)
    if admission is not None:
        admission.release(str(sid))

    return Response(status_code=204, headers=_NO_STORE)


@router.delete("/api/history")
async def delete_all_history(
    request: Request,
    owner_hash: str = Depends(require_owner_key),
) -> Response:
    """Delete all sessions belonging to this owner (cascade)."""
    session_factory = _require_session_factory(request)

    async with session_factory() as db, db.begin():
        deleted_ids = (
            (
                await db.execute(
                    delete(Session)
                    .where(Session.owner_key_hash == owner_hash)
                    .returning(Session.id)
                )
            )
            .scalars()
            .all()
        )

    admission = getattr(request.app.state, "admission", None)
    if admission is not None:
        for sid in deleted_ids:
            admission.release(str(sid))

    return Response(status_code=204, headers=_NO_STORE)
