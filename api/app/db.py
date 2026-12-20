"""Async database engine, session factory, and Neon URL normalization."""

from __future__ import annotations

import asyncio
import logging
import ssl
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from alembic.config import Config as AlembicConfig
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

logger = logging.getLogger(__name__)

_API_DIR = Path(__file__).resolve().parent.parent

_SUPPORTED_DRIVERS = frozenset({"postgresql", "postgres", "postgresql+asyncpg"})
_IGNORED_QUERY_KEYS = frozenset(
    {"channel_binding", "statement_cache_size", "prepared_statement_cache_size"}
)
_SERVER_SETTING_QUERY_KEYS = frozenset({"application_name", "options"})
_VALID_SSLMODES = frozenset({"disable", "allow", "prefer", "require", "verify-ca", "verify-full"})


@dataclass(frozen=True, slots=True)
class AsyncPgConnectionConfig:
    """Normalized asyncpg SQLAlchemy URL and connect_args (password masked in repr)."""

    url: str
    connect_args: dict[str, Any]

    def __repr__(self) -> str:
        safe_url = make_url(self.url).render_as_string(hide_password=True)
        return f"AsyncPgConnectionConfig(url={safe_url!r}, connect_args={self.connect_args!r})"


def _resolve_ssl_connect_arg(sslmode: str | None) -> bool | str | ssl.SSLContext:
    if sslmode is None:
        return True
    mode = sslmode.strip().lower()
    if mode not in _VALID_SSLMODES:
        raise ValueError(f"Unsupported sslmode value: {mode!r}")
    if mode == "disable":
        return False
    if mode in {"require", "verify-full"}:
        # asyncpg treats ssl=True as ssl.create_default_context() (OS CA trust + hostname check).
        return True
    if mode == "verify-ca":
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        return ctx
    return mode


def derive_unpooled_url(database_url: str, database_url_unpooled: str = "") -> str:
    """Return an explicit unpooled URL or derive Neon's direct host by dropping '-pooler'."""
    explicit = database_url_unpooled.strip()
    if explicit:
        return explicit

    raw = database_url.strip()
    if not raw:
        raise ValueError("DATABASE_URL must be a non-empty PostgreSQL URL.")

    try:
        parsed = make_url(raw)
    except Exception:
        raise ValueError("DATABASE_URL could not be parsed as a valid URL.") from None

    if parsed.drivername not in _SUPPORTED_DRIVERS:
        raise ValueError(f"Unsupported database driver: {parsed.drivername!r}")
    if not parsed.host:
        raise ValueError("DATABASE_URL must include a hostname.")

    host = parsed.host
    if "-pooler." in host:
        direct_host = host.replace("-pooler.", ".", 1)
    elif host.endswith("-pooler"):
        direct_host = host.removesuffix("-pooler")
    elif "-pooler" in host:
        direct_host = host.replace("-pooler", "", 1)
    else:
        return raw

    return parsed.set(host=direct_host).render_as_string(hide_password=False)


def build_asyncpg_config(raw_url: str) -> AsyncPgConnectionConfig:
    """Convert a Postgres/Neon URL into an asyncpg SQLAlchemy URL + connect_args.

    Strips libpq-only query parameters (`sslmode`, `channel_binding`), maps SSL
    settings to asyncpg's `ssl` connect argument, and disables both asyncpg and
    SQLAlchemy prepared-statement caches for PgBouncer transaction pooling.
    """
    if not raw_url or not raw_url.strip():
        raise ValueError("DATABASE_URL must be a non-empty PostgreSQL URL.")

    try:
        parsed = make_url(raw_url.strip())
    except Exception:
        raise ValueError("DATABASE_URL could not be parsed as a valid URL.") from None

    if parsed.drivername not in _SUPPORTED_DRIVERS:
        raise ValueError(f"Unsupported database driver: {parsed.drivername!r}")
    if not parsed.host:
        raise ValueError("DATABASE_URL must include a hostname.")

    sslmode_value: str | None = None
    server_settings: dict[str, str] = {}
    extra_connect_args: dict[str, Any] = {}

    for key, value in parsed.query.items():
        scalar = value[-1] if isinstance(value, tuple) else value
        lowered = key.lower()
        if lowered == "sslmode":
            sslmode_value = scalar
        elif lowered in _IGNORED_QUERY_KEYS:
            continue
        elif lowered in _SERVER_SETTING_QUERY_KEYS:
            server_settings[lowered] = scalar
        elif lowered == "connect_timeout":
            try:
                parsed_timeout = float(scalar)
            except ValueError:
                raise ValueError("connect_timeout must be a positive number.") from None
            if parsed_timeout <= 0:
                raise ValueError("connect_timeout must be a positive number.")
            extra_connect_args["timeout"] = parsed_timeout
        elif lowered == "target_session_attrs":
            extra_connect_args["target_session_attrs"] = scalar
        else:
            raise ValueError(f"Unsupported database URL query parameter: {key!r}")

    normalized = parsed.set(drivername="postgresql+asyncpg", query={})
    connect_args: dict[str, Any] = {
        "ssl": _resolve_ssl_connect_arg(sslmode_value),
        "statement_cache_size": 0,
        "prepared_statement_cache_size": 0,
        **extra_connect_args,
    }
    if server_settings:
        connect_args["server_settings"] = server_settings
    return AsyncPgConnectionConfig(
        url=normalized.render_as_string(hide_password=False),
        connect_args=connect_args,
    )


def create_db_engine(
    raw_url: str,
    *,
    pool_size: int = 3,
    max_overflow: int = 2,
    pool_timeout: float = 5.0,
    pool_recycle: int = 300,
    connect_timeout: float = 5.0,
    command_timeout: float = 15.0,
) -> AsyncEngine:
    """Create a configured asyncpg SQLAlchemy engine suited for Neon pooled endpoints."""
    cfg = build_asyncpg_config(raw_url)
    connect_args = {
        "timeout": connect_timeout,
        "command_timeout": command_timeout,
        **cfg.connect_args,
    }
    return create_async_engine(
        cfg.url,
        connect_args=connect_args,
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_timeout=pool_timeout,
        pool_recycle=pool_recycle,
        # SQL errors land in logs; bound values can be transcript or résumé text.
        hide_parameters=True,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Create the async ORM session factory bound to the given engine."""
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def check_db_health(engine: AsyncEngine | None, *, timeout_seconds: float = 2.0) -> bool:
    """Return True if the database answers SELECT 1 within timeout_seconds."""
    if engine is None:
        return False
    try:
        async with asyncio.timeout(timeout_seconds), engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
        return True
    except Exception as exc:
        logger.warning("Database health check failed (%s)", type(exc).__name__)
        return False


@lru_cache(maxsize=1)
def get_alembic_head_revisions() -> frozenset[str]:
    """Return the expected Alembic head revision ID(s) from local migration scripts."""
    cfg = AlembicConfig(str(_API_DIR / "alembic.ini"))
    cfg.set_main_option("script_location", str(_API_DIR / "alembic"))
    script = ScriptDirectory.from_config(cfg)
    return frozenset(script.get_heads())


async def check_schema_head(
    engine: AsyncEngine | None,
    *,
    expected_heads: frozenset[str] | None = None,
    timeout_seconds: float = 2.0,
) -> bool:
    """Return True if alembic_version in the DB matches the local Alembic head revision(s)."""
    if engine is None:
        return False
    heads = expected_heads if expected_heads is not None else get_alembic_head_revisions()
    if not heads:
        return False
    try:
        async with asyncio.timeout(timeout_seconds), engine.connect() as conn:
            rows = await conn.execute(text("SELECT version_num FROM alembic_version"))
            applied = frozenset(row[0] for row in rows.fetchall())
        return applied == heads
    except Exception as exc:
        logger.warning("Schema head check failed (%s)", type(exc).__name__)
        return False
