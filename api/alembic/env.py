"""Alembic async migration environment reading Neon direct URL without app Settings."""

from __future__ import annotations

import asyncio
import logging
import os
from collections.abc import Awaitable, Callable
from logging.config import fileConfig
from pathlib import Path

from dotenv import dotenv_values
from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from alembic import context
from app.db import AsyncPgConnectionConfig, build_asyncpg_config, derive_unpooled_url
from app.models import Base

logger = logging.getLogger(__name__)

_API_DIR = Path(__file__).resolve().parent.parent
_DEFAULT_MAX_ATTEMPTS = 3
_DEFAULT_BACKOFF_BASE_S = 2.0

target_metadata = Base.metadata


def _read_database_urls() -> tuple[str, str]:
    """Read DATABASE_URL and DATABASE_URL_UNPOOLED directly without constructing Settings()."""
    env_unpooled = os.environ.get("DATABASE_URL_UNPOOLED", "").strip()
    env_pooled = os.environ.get("DATABASE_URL", "").strip()
    if env_unpooled or env_pooled:
        return env_pooled, env_unpooled

    env_file = _API_DIR / ".env"
    if env_file.is_file():
        values = dotenv_values(env_file)
        file_pooled = (values.get("DATABASE_URL") or "").strip()
        file_unpooled = (values.get("DATABASE_URL_UNPOOLED") or "").strip()
        return file_pooled, file_unpooled

    return "", ""


def load_migration_connection_config() -> AsyncPgConnectionConfig:
    """Resolve the direct (unpooled) asyncpg connection config for schema migrations."""
    pooled, unpooled = _read_database_urls()
    direct_url = derive_unpooled_url(pooled, unpooled)
    return build_asyncpg_config(direct_url)


def run_migrations_offline() -> None:
    """Run migrations in 'offline' mode."""
    conn_cfg = load_migration_connection_config()
    context.configure(
        url=conn_cfg.url,
        target_metadata=target_metadata,
        literal_binds=True,
        compare_type=True,
        dialect_opts={"paramstyle": "named"},
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_migrations_with_retry(
    connectable: AsyncEngine,
    *,
    max_attempts: int = _DEFAULT_MAX_ATTEMPTS,
    backoff_base_s: float = _DEFAULT_BACKOFF_BASE_S,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Connect with exponential backoff to survive Neon cold wake, then run migrations."""
    last_exc: Exception | None = None
    for attempt in range(1, max_attempts + 1):
        try:
            async with connectable.connect() as connection:
                await connection.run_sync(do_run_migrations)
                return
        except (OSError, TimeoutError, SQLAlchemyError) as exc:
            last_exc = exc
            if attempt >= max_attempts:
                raise
            delay = backoff_base_s * (2 ** (attempt - 1))
            logger.warning(
                "Migration connect attempt %d/%d failed (%s); retrying in %.1fs",
                attempt,
                max_attempts,
                type(exc).__name__,
                delay,
            )
            await sleep_fn(delay)
    if last_exc is not None:
        raise last_exc


async def run_async_migrations() -> None:
    """Create an asyncpg NullPool engine on Neon's direct host and run migrations."""
    conn_cfg = load_migration_connection_config()
    connectable = create_async_engine(
        conn_cfg.url,
        connect_args={**conn_cfg.connect_args, "timeout": 15.0},
        poolclass=pool.NullPool,
    )

    try:
        await run_migrations_with_retry(connectable)
    finally:
        await connectable.dispose()


def run_migrations_online() -> None:
    """Run migrations in 'online' mode."""
    asyncio.run(run_async_migrations())


if hasattr(context, "config"):
    config = context.config
    if config.config_file_name is not None:
        fileConfig(config.config_file_name)
    if context.is_offline_mode():
        run_migrations_offline()
    else:
        run_migrations_online()
