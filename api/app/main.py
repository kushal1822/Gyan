"""FastAPI application factory for the Gyan backend."""

from __future__ import annotations

import os

# Set before anything imports pydantic_ai: the first agent run would otherwise print its banner.
os.environ.setdefault("PYDANTIC_AI_NO_BANNER", "1")

import asyncio
import contextlib
import importlib
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings, get_settings
from app.db import create_db_engine, create_session_factory
from app.routes import health, history, sessions, stats
from app.services.admission import SessionAdmission
from app.services.body_limit import MAX_OTHER_BODY_BYTES, BodySizeLimitMiddleware
from app.services.errors import ApiError
from app.services.journal import PostgresJournal
from app.services.offline_seam import OfflineAdapters
from app.services.purge import STARTUP_PURGE_DELAY_S, PurgeScheduler
from app.services.quota import PostgresLedger
from app.services.ratelimit import IpRateLimiter
from app.services.report_jobs import ReportJobRunner

logger = logging.getLogger(__name__)

DbHealthChecker = Callable[[], Awaitable[bool]]

_PREIMPORT_MODULES = ("pydantic_ai", "pypdf", "docx")


def _preimport_heavy_modules() -> None:
    """Import heavy offline dependencies at startup to avoid 0.1 vCPU first-use jitter."""
    for mod_name in _PREIMPORT_MODULES:
        try:
            importlib.import_module(mod_name)
        except Exception as exc:
            logger.warning("Startup pre-import failed for %s (%s)", mod_name, type(exc).__name__)


def _configure_app_logging() -> None:
    """Show this app's INFO lines in the host log (uvicorn configures only its own loggers).
    Library loggers stay at Python's default WARNING: some log request URLs at INFO."""
    app_logger = logging.getLogger("app")
    if not app_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
        app_logger.addHandler(handler)
        app_logger.setLevel(logging.INFO)


def _try_load_ws_router() -> Any | None:
    try:
        from app.routes import ws as ws_routes
    except ModuleNotFoundError as exc:
        if exc.name not in {"app.routes.ws", "ws"}:
            raise
        return None
    return getattr(ws_routes, "router", None)


def create_app(
    settings: Settings | None = None,
    *,
    db_health_check: DbHealthChecker | None = None,
    schema_check: DbHealthChecker | None = None,
    session_factory: async_sessionmaker[AsyncSession] | None = None,
    journal: Any | None = None,
    ledger: Any | None = None,
    admission: SessionAdmission | None = None,
    report_jobs: ReportJobRunner | None = None,
    rate_limiter: IpRateLimiter | None = None,
    offline: OfflineAdapters | None = None,
    enable_purge_loop: bool = True,
    purge_startup_delay_s: float = STARTUP_PURGE_DELAY_S,
    preimport: bool = True,
) -> FastAPI:
    """Build and configure the FastAPI application."""
    _configure_app_logging()
    resolved_settings = settings if settings is not None else get_settings()
    resolved_rate_limiter = rate_limiter if rate_limiter is not None else IpRateLimiter.from_env()
    resolved_offline = offline if offline is not None else OfflineAdapters()

    def _wire_services(
        fastapi_app: FastAPI,
        factory: async_sessionmaker[AsyncSession] | None,
    ) -> None:
        resolved_ledger = (
            ledger
            if ledger is not None
            else (PostgresLedger(factory, resolved_settings) if factory is not None else None)
        )
        resolved_journal = (
            journal
            if journal is not None
            else (PostgresJournal(factory, resolved_settings) if factory is not None else None)
        )
        resolved_admission = (
            admission
            if admission is not None
            else SessionAdmission(
                max_live_sessions=resolved_settings.max_live_sessions,
                session_factory=factory,
            )
        )
        resolved_report_jobs = (
            report_jobs
            if report_jobs is not None
            else (
                ReportJobRunner(factory, resolved_settings, ledger=resolved_ledger)
                if factory is not None
                else None
            )
        )
        fastapi_app.state.ledger = resolved_ledger
        fastapi_app.state.journal = resolved_journal
        fastapi_app.state.admission = resolved_admission
        fastapi_app.state.report_jobs = resolved_report_jobs

    @asynccontextmanager
    async def lifespan(fastapi_app: FastAPI) -> AsyncIterator[None]:
        if preimport:
            _preimport_heavy_modules()

        fastapi_app.state.settings = resolved_settings
        fastapi_app.state.rate_limiter = resolved_rate_limiter
        fastapi_app.state.offline = resolved_offline
        fastapi_app.state.db_health_check = db_health_check
        fastapi_app.state.schema_check = schema_check
        fastapi_app.state.background_tasks = set()
        resume_parser: Any = None
        if resolved_settings.resume_parse_isolated:
            from app.interview.isolated_parse import IsolatedParser  # noqa: PLC0415

            resume_parser = IsolatedParser()
            if preimport:
                try:
                    await asyncio.to_thread(resume_parser.start)
                except Exception as exc:  # noqa: BLE001
                    # Uploads will try again; the API must not fail to start over it.
                    logger.warning("Résumé parser process failed to start (%s)", type(exc).__name__)
        fastapi_app.state.resume_parser = resume_parser

        owned_engine = None
        active_factory = session_factory

        if active_factory is None:
            raw_db_url = resolved_settings.database_url.get_secret_value().strip()
            if db_health_check is None and raw_db_url:
                owned_engine = create_db_engine(raw_db_url)
                active_factory = create_session_factory(owned_engine)

        fastapi_app.state.engine = owned_engine
        fastapi_app.state.session_factory = active_factory
        _wire_services(fastapi_app, active_factory)

        active_ledger = getattr(fastapi_app.state, "ledger", None)
        if active_ledger is not None and hasattr(active_ledger, "start"):
            await active_ledger.start()

        purge_task: asyncio.Task[None] | None = None
        fastapi_app.state.purger = None
        if enable_purge_loop and active_factory is not None:
            purger = PurgeScheduler(active_factory)
            fastapi_app.state.purger = purger
            purge_task = asyncio.create_task(purger.run_loop(initial_delay_s=purge_startup_delay_s))

        try:
            yield
        finally:
            if purge_task is not None:
                purge_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await purge_task

            bg_tasks: set[asyncio.Task[Any]] = getattr(fastapi_app.state, "background_tasks", set())
            for task in list(bg_tasks):
                task.cancel()
            if bg_tasks:
                await asyncio.gather(*list(bg_tasks), return_exceptions=True)
            bg_tasks.clear()

            active_report_jobs = getattr(fastapi_app.state, "report_jobs", None)
            if active_report_jobs is not None and hasattr(active_report_jobs, "shutdown"):
                await active_report_jobs.shutdown()

            if active_ledger is not None and hasattr(active_ledger, "shutdown"):
                await active_ledger.shutdown()

            if owned_engine is not None:
                await owned_engine.dispose()

            if resume_parser is not None:
                await asyncio.to_thread(resume_parser.close)

    fastapi_app = FastAPI(
        title="Gyan API",
        version="0.1.0",
        lifespan=lifespan,
    )
    fastapi_app.state.settings = resolved_settings
    fastapi_app.state.engine = None
    fastapi_app.state.session_factory = session_factory
    fastapi_app.state.rate_limiter = resolved_rate_limiter
    fastapi_app.state.offline = resolved_offline
    fastapi_app.state.db_health_check = db_health_check
    fastapi_app.state.schema_check = schema_check
    fastapi_app.state.background_tasks = set()
    fastapi_app.state.purger = None
    fastapi_app.state.resume_parser = None
    _wire_services(fastapi_app, session_factory)

    # Added before CORS so CORS wraps it and browsers can read the 413.
    fastapi_app.add_middleware(
        BodySizeLimitMiddleware,
        max_bytes=sessions.MAX_CREATE_BODY_BYTES,
        paths=frozenset({"/api/sessions"}),
        default_max_bytes=MAX_OTHER_BODY_BYTES,
    )
    fastapi_app.add_middleware(
        CORSMiddleware,
        allow_origins=resolved_settings.allowed_origins,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    @fastapi_app.exception_handler(ApiError)
    async def _handle_api_error(_request: Request, exc: ApiError) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_payload(),
            headers={"Cache-Control": "no-store"},
        )

    @fastapi_app.exception_handler(RequestValidationError)
    async def _handle_validation_error(
        _request: Request, _exc: RequestValidationError
    ) -> JSONResponse:
        return JSONResponse(
            status_code=400,
            content={
                "error": {
                    "code": "invalid_file",
                    "message": "Request payload is invalid.",
                }
            },
            headers={"Cache-Control": "no-store"},
        )

    fastapi_app.include_router(health.router)
    fastapi_app.include_router(sessions.router)
    fastapi_app.include_router(history.router)
    fastapi_app.include_router(stats.router)

    ws_router = _try_load_ws_router()
    if ws_router is not None:
        fastapi_app.include_router(ws_router)

    return fastapi_app


_default_app: FastAPI | None = None


def __getattr__(name: str) -> FastAPI:
    """Lazily construct the default ASGI app for `uvicorn app.main:app`."""
    global _default_app
    if name == "app":
        if _default_app is None:
            _default_app = create_app()
        return _default_app
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
