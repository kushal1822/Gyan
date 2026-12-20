from __future__ import annotations

import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.engine import make_url

from app.db import derive_unpooled_url


def _load_alembic_env_module():
    env_path = Path(__file__).resolve().parent.parent.parent / "alembic" / "env.py"
    spec = importlib.util.spec_from_file_location("gyan_alembic_env_under_test", env_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_derive_unpooled_url_prefers_explicit_unpooled() -> None:
    pooled = "postgresql://u:p@ep-demo-pooler.ap-southeast-1.aws.neon.tech/neondb?sslmode=require"
    explicit = "postgresql://u:p@ep-custom.ap-southeast-1.aws.neon.tech/neondb?sslmode=require"

    assert derive_unpooled_url(pooled, explicit) == explicit


def test_derive_unpooled_url_drops_pooler_suffix_from_host() -> None:
    pooled = (
        "postgresql://u:p@ep-cool-123-pooler.ap-southeast-1.aws.neon.tech:5432/neondb"
        "?sslmode=require&channel_binding=require"
    )
    direct = derive_unpooled_url(pooled, "")
    parsed = make_url(direct)
    assert parsed.host == "ep-cool-123.ap-southeast-1.aws.neon.tech"
    assert parsed.port == 5432
    assert parsed.database == "neondb"
    assert dict(parsed.query) == {"sslmode": "require", "channel_binding": "require"}


def test_derive_unpooled_url_leaves_direct_host_unchanged() -> None:
    direct = "postgresql://u:p@db.example.invalid:5432/gyan?sslmode=require"
    assert derive_unpooled_url(direct, "") == direct


def test_derive_unpooled_url_rejects_empty_and_masks_credentials() -> None:
    with pytest.raises(ValueError):
        derive_unpooled_url("", "")

    with pytest.raises(ValueError) as exc_info:
        derive_unpooled_url("not-a-valid-url-secret_pw_xyz", "")
    assert "secret_pw_xyz" not in str(exc_info.value)


def test_alembic_resolve_url_works_in_production_without_app_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENV", "production")
    monkeypatch.delenv("TICKET_SECRET", raising=False)
    monkeypatch.delenv("STATUS_TOKEN", raising=False)
    monkeypatch.delenv("DATABASE_URL_UNPOOLED", raising=False)
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://u:p@ep-prod-pooler.ap-southeast-1.aws.neon.tech/gyan?sslmode=require",
    )

    module = _load_alembic_env_module()
    cfg = module.load_migration_connection_config()
    assert "ep-prod.ap-southeast-1.aws.neon.tech" in cfg.url
    assert "-pooler" not in cfg.url


async def test_alembic_connect_with_retry_retries_three_times_for_neon_wake(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://u:p@ep-wake-pooler.ap-southeast-1.aws.neon.tech/gyan?sslmode=require",
    )
    module = _load_alembic_env_module()

    attempts = 0
    ran = AsyncMock()
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    class _FakeConnCtx:
        async def __aenter__(self):
            nonlocal attempts
            attempts += 1
            if attempts < 3:
                raise TimeoutError("Neon cold start")
            return self

        async def __aexit__(self, *args):
            return False

        async def run_sync(self, fn):
            await ran(fn)

    class _FakeEngine:
        def connect(self):
            return _FakeConnCtx()

        async def dispose(self):
            return None

    await module.run_migrations_with_retry(
        _FakeEngine(),
        max_attempts=3,
        backoff_base_s=0.5,
        sleep_fn=fake_sleep,
    )

    assert attempts == 3
    assert sleeps == [0.5, 1.0]
    assert ran.await_count == 1
