"""Aggregate latency telemetry endpoint (/api/stats/latency) — never returns text."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from sqlalchemy import exists, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.models import Event, Session, Turn
from app.services.purge import not_expired_clause

_NO_STORE = {"Cache-Control": "no-store"}

router = APIRouter(prefix="/api/stats")


def _extract_latency_ms(latency: Any) -> float | None:
    if not isinstance(latency, dict):
        return None
    for key in ("ear_to_ear_ms", "server_total_ms"):
        val = latency.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and val >= 0:
            return float(val)
    return None


def _percentile(sorted_values: list[float], fraction: float) -> float:
    if len(sorted_values) == 1:
        return round(sorted_values[0], 1)
    pos = fraction * (len(sorted_values) - 1)
    low = int(pos)
    high = min(low + 1, len(sorted_values) - 1)
    weight = pos - low
    interpolated = sorted_values[low] + weight * (sorted_values[high] - sorted_values[low])
    return round(interpolated, 1)


@router.get("/latency")
async def get_latency_stats(request: Request) -> JSONResponse:
    """Return env-scoped aggregate latency stats from turns.latency (never text or IDs)."""
    settings: Settings = request.app.state.settings
    target_env = "prod" if settings.env == "production" else "local"
    session_factory: async_sessionmaker[AsyncSession] | None = getattr(
        request.app.state, "session_factory", None
    )

    if session_factory is None:
        return JSONResponse(
            status_code=200,
            content={
                "env": target_env,
                "n": 0,
                "p50_ms": None,
                "p90_ms": None,
                "max_ms": None,
                "updated_at": datetime.now(UTC).isoformat(),
            },
            headers=_NO_STORE,
        )

    now = datetime.now(UTC)
    has_prod_event = exists(
        select(1).where(Event.session_id == Turn.session_id, Event.env == "prod")
    )
    is_prod_turn = or_(
        has_prod_event,
        func.coalesce(Turn.latency["env"].astext, "") == "prod",
    )
    env_filter = is_prod_turn if target_env == "prod" else not_(is_prod_turn)

    # Select ONLY latency JSONB and timestamp — never turn text or identifiers.
    stmt = (
        select(Turn.latency, Turn.created_at)
        .join(Session, Session.id == Turn.session_id)
        .where(
            Turn.latency.is_not(None),
            not_expired_clause(now),
            env_filter,
        )
    )

    async with session_factory() as db:
        rows = (await db.execute(stmt)).all()

    samples: list[float] = []
    latest: datetime | None = None
    for latency_json, created_at in rows:
        ms = _extract_latency_ms(latency_json)
        if ms is None:
            continue
        samples.append(ms)
        if created_at is not None and (latest is None or created_at > latest):
            latest = created_at

    if not samples:
        return JSONResponse(
            status_code=200,
            content={
                "env": target_env,
                "n": 0,
                "p50_ms": None,
                "p90_ms": None,
                "max_ms": None,
                "updated_at": datetime.now(UTC).isoformat(),
            },
            headers=_NO_STORE,
        )

    samples.sort()
    return JSONResponse(
        status_code=200,
        content={
            "env": target_env,
            "n": len(samples),
            "p50_ms": _percentile(samples, 0.50),
            "p90_ms": _percentile(samples, 0.90),
            "max_ms": round(samples[-1], 1),
            "updated_at": (latest or now).isoformat(),
        },
        headers=_NO_STORE,
    )
