"""Liveness (/healthz) and readiness (/readyz) endpoints."""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from app.db import check_db_health, check_schema_head

logger = logging.getLogger(__name__)

READYZ_TIMEOUT_SECONDS = 2.0

router = APIRouter()


@router.get("/healthz")
async def healthz() -> JSONResponse:
    """Fast liveness check: always 200 {"status": "ok"}."""
    return JSONResponse(
        status_code=200,
        content={"status": "ok"},
        headers={"Cache-Control": "no-store"},
    )


@router.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    """Readiness check: verifies Neon DB connectivity and Alembic head schema."""
    db_checker = getattr(request.app.state, "db_health_check", None)
    schema_checker = getattr(request.app.state, "schema_check", None)
    engine = getattr(request.app.state, "engine", None)

    db_ok = False
    schema_ok = False

    try:
        async with asyncio.timeout(READYZ_TIMEOUT_SECONDS):
            if db_checker is not None:
                db_ok = bool(await db_checker())
            else:
                db_ok = await check_db_health(engine, timeout_seconds=READYZ_TIMEOUT_SECONDS)

            if db_ok:
                if schema_checker is not None:
                    schema_ok = bool(await schema_checker())
                else:
                    schema_ok = await check_schema_head(
                        engine, timeout_seconds=READYZ_TIMEOUT_SECONDS
                    )
    except Exception as exc:
        logger.warning("Readiness check failed (%s)", type(exc).__name__)
        db_ok = False
        schema_ok = False

    if db_ok and schema_ok:
        return JSONResponse(
            status_code=200,
            content={"db": "ok", "schema": "ok"},
            headers={"Cache-Control": "no-store"},
        )

    schema_status = "down" if not db_ok else "outdated"
    return JSONResponse(
        status_code=503,
        content={"db": "ok" if db_ok else "down", "schema": schema_status},
        headers={"Cache-Control": "no-store"},
    )
