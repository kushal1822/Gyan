import asyncio
import time

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.main import create_app


def _fake_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "_env_file": None,
        "gnani_api_key": SecretStr("fake-gnani-key-xyz"),
        "groq_api_key": SecretStr("fake-groq-key-xyz"),
        "database_url": SecretStr(""),
        "ticket_secret": SecretStr("fake-ticket-secret-xyz"),
        "status_token": SecretStr("fake-status-token-xyz"),
        "allowed_origins": ["http://localhost:3000", "https://gyan.example.invalid"],
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def test_app_info_logs_reach_the_host_log_but_library_info_logs_do_not() -> None:
    import logging

    create_app(Settings(_env_file=None), preimport=False, enable_purge_loop=False)
    app_logger = logging.getLogger("app")
    # The deploy check reads the parser's INFO "ready" line in the Render log.
    assert app_logger.handlers and app_logger.getEffectiveLevel() <= logging.INFO
    assert not logging.getLogger().handlers or logging.getLogger().level > logging.INFO


async def test_healthz_always_returns_200_liveness_without_leaking_secrets() -> None:
    app = create_app(_fake_settings(), preimport=False, enable_purge_loop=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/healthz")

    assert response.status_code == 200
    assert response.json() == {"status": "ok"}
    assert response.headers.get("cache-control") == "no-store"
    for secret in (
        "fake-gnani-key-xyz",
        "fake-groq-key-xyz",
        "fake-ticket-secret-xyz",
        "fake-status-token-xyz",
    ):
        assert secret not in response.text
        assert secret not in str(response.headers)


async def test_readyz_returns_200_when_db_and_schema_are_ok() -> None:
    async def ok_check() -> bool:
        return True

    app = create_app(
        _fake_settings(),
        db_health_check=ok_check,
        schema_check=ok_check,
        preimport=False,
        enable_purge_loop=False,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/readyz")

    assert response.status_code == 200
    assert response.json() == {"db": "ok", "schema": "ok"}
    assert response.headers.get("cache-control") == "no-store"


async def test_readyz_returns_503_when_db_fails_unconfigured_or_schema_outdated() -> None:
    async def failing_check() -> bool:
        raise RuntimeError("fake connection error with fake-db-secret")

    async def ok_check() -> bool:
        return True

    async def bad_schema() -> bool:
        return False

    app_fail_db = create_app(
        _fake_settings(),
        db_health_check=failing_check,
        schema_check=ok_check,
        preimport=False,
        enable_purge_loop=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_fail_db), base_url="http://test"
    ) as client:
        res = await client.get("/readyz")
    assert res.status_code == 503
    assert res.json() == {"db": "down", "schema": "down"}
    assert "fake-db-secret" not in res.text

    app_outdated = create_app(
        _fake_settings(),
        db_health_check=ok_check,
        schema_check=bad_schema,
        preimport=False,
        enable_purge_loop=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_outdated), base_url="http://test"
    ) as client:
        res_out = await client.get("/readyz")
    assert res_out.status_code == 503
    assert res_out.json() == {"db": "ok", "schema": "outdated"}

    app_no_db = create_app(
        _fake_settings(database_url=SecretStr("")),
        preimport=False,
        enable_purge_loop=False,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app_no_db), base_url="http://test"
    ) as client:
        res_no_db = await client.get("/readyz")
    assert res_no_db.status_code == 503
    assert res_no_db.json() == {"db": "down", "schema": "down"}


async def test_readyz_enforces_two_second_db_timeout() -> None:
    async def hanging_check() -> bool:
        await asyncio.sleep(10.0)
        return True

    app = create_app(
        _fake_settings(),
        db_health_check=hanging_check,
        schema_check=hanging_check,
        preimport=False,
        enable_purge_loop=False,
    )
    transport = httpx.ASGITransport(app=app)

    started = time.monotonic()
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get("/readyz")
    elapsed = time.monotonic() - started

    assert response.status_code == 503
    assert response.json() == {"db": "down", "schema": "down"}
    assert response.headers.get("cache-control") == "no-store"
    assert 1.8 <= elapsed < 3.5


async def test_cors_allows_configured_origins_and_rejects_unlisted_origins() -> None:
    app = create_app(_fake_settings(), preimport=False, enable_purge_loop=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        allowed = await client.get(
            "/healthz",
            headers={"Origin": "https://gyan.example.invalid"},
        )
        blocked = await client.get(
            "/healthz",
            headers={"Origin": "https://evil.example.invalid"},
        )

    assert allowed.headers.get("access-control-allow-origin") == "https://gyan.example.invalid"
    assert "access-control-allow-credentials" not in allowed.headers
    assert "access-control-allow-origin" not in blocked.headers


@pytest.mark.parametrize("method", ["OPTIONS"])
async def test_cors_preflight_for_allowed_origin(method: str) -> None:
    app = create_app(_fake_settings(), preimport=False, enable_purge_loop=False)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.request(
            method,
            "/healthz",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "X-Owner-Key",
            },
        )

    assert response.status_code == 200
    assert response.headers.get("access-control-allow-origin") == "http://localhost:3000"


async def test_lifespan_initializes_services_and_disposes_engine_on_unreachable_db() -> None:
    app = create_app(
        _fake_settings(
            database_url=SecretStr(
                "postgresql://fake_u:fake_pw_hidden@127.0.0.1:1/gyan?sslmode=disable&connect_timeout=1"
            )
        ),
        enable_purge_loop=True,
    )

    async with app.router.lifespan_context(app):
        assert app.state.engine is not None
        assert app.state.session_factory is not None
        assert app.state.journal is not None
        assert app.state.ledger is not None
        assert app.state.admission is not None
        assert app.state.report_jobs is not None
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            health = await client.get("/healthz")
            ready = await client.get("/readyz")

    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert ready.status_code == 503
    assert ready.json() == {"db": "down", "schema": "down"}
    assert "fake_pw_hidden" not in ready.text


async def test_lifespan_fails_fast_on_invalid_database_url_without_leaking_password() -> None:
    app = create_app(
        _fake_settings(
            database_url=SecretStr("mysql://fake_u:fake_pw_hidden@db.example.invalid/gyan")
        ),
        preimport=False,
        enable_purge_loop=False,
    )

    with pytest.raises(ValueError) as exc_info:
        async with app.router.lifespan_context(app):
            pass

    assert "fake_pw_hidden" not in str(exc_info.value)


def test_importing_app_main_does_not_eagerly_require_production_secrets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib
    import sys

    from app.config import get_settings

    get_settings.cache_clear()
    monkeypatch.setenv("ENV", "production")
    monkeypatch.delenv("TICKET_SECRET", raising=False)
    monkeypatch.delenv("STATUS_TOKEN", raising=False)

    saved = sys.modules.pop("app.main", None)
    try:
        reloaded = importlib.import_module("app.main")
        assert hasattr(reloaded, "create_app")
    finally:
        get_settings.cache_clear()
        if saved is not None:
            sys.modules["app.main"] = saved


def test_importing_app_main_turns_off_the_pydantic_ai_banner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import importlib
    import os
    import sys

    monkeypatch.delenv("PYDANTIC_AI_NO_BANNER", raising=False)
    saved = sys.modules.pop("app.main", None)
    try:
        importlib.import_module("app.main")
        assert os.environ.get("PYDANTIC_AI_NO_BANNER") == "1"
    finally:
        if saved is not None:
            sys.modules["app.main"] = saved


def test_create_app_wires_ws_router_when_importable() -> None:
    app = create_app(_fake_settings(), preimport=False, enable_purge_loop=False)
    paths: set[str] = set()
    for route in app.routes:
        direct_path = getattr(route, "path", None)
        if isinstance(direct_path, str):
            paths.add(direct_path)
        nested_router = getattr(route, "original_router", None) or getattr(route, "router", None)
        if nested_router is not None:
            inc_ctx = getattr(route, "include_context", None)
            prefix = str(getattr(inc_ctx, "prefix", "") or getattr(route, "prefix", "") or "")
            for sub in getattr(nested_router, "routes", ()):
                sub_path = getattr(sub, "path", None)
                if isinstance(sub_path, str):
                    paths.add(prefix + sub_path)

    assert "/healthz" in paths
    assert "/readyz" in paths
    assert "/api/sessions" in paths
    assert "/api/history" in paths
    assert "/api/stats/latency" in paths
    assert any(p.startswith("/ws/") for p in paths)


def test_render_yaml_and_gitattributes_match_deploy_contract() -> None:
    from pathlib import Path

    import yaml

    repo_root = Path(__file__).resolve().parent.parent.parent
    render_doc = yaml.safe_load((repo_root / "render.yaml").read_text(encoding="utf-8"))
    assert isinstance(render_doc, dict)
    services = render_doc["services"]
    assert len(services) == 1
    svc = services[0]
    assert svc["type"] == "web"
    assert svc["runtime"] == "python"
    assert svc["region"] == "singapore"
    assert svc["plan"] == "free"
    assert svc["rootDir"] == "api"
    assert svc["healthCheckPath"] == "/healthz"
    assert "uv sync --frozen --no-dev" in svc["buildCommand"]
    assert "alembic upgrade head" in svc["buildCommand"]
    assert (
        svc["startCommand"]
        == "uv run uvicorn app.main:app --host 0.0.0.0 --port $PORT --ws-per-message-deflate false"
        " --ws-max-size 32768"
    )

    env_by_key = {entry["key"]: entry for entry in svc["envVars"]}
    py_ver = (repo_root / "api" / ".python-version").read_text(encoding="utf-8").strip()
    assert env_by_key["PYTHON_VERSION"]["value"] == py_ver
    assert py_ver.startswith("3.13.") and len(py_ver.split(".")) == 3
    assert env_by_key["ENV"]["value"] == "production"
    for sync_false_key in (
        "GNANI_API_KEY",
        "GROQ_API_KEY",
        "DATABASE_URL",
        "DATABASE_URL_UNPOOLED",
        "ALLOWED_ORIGINS",
    ):
        assert env_by_key[sync_false_key] == {"key": sync_false_key, "sync": False}
    for gen_key in ("TICKET_SECRET", "STATUS_TOKEN"):
        assert env_by_key[gen_key] == {"key": gen_key, "generateValue": True}

    gitattrs = (repo_root / ".gitattributes").read_text(encoding="utf-8").strip()
    assert "* text=auto eol=lf" in gitattrs


async def test_lifespan_starts_and_shuts_down_ledger_flusher() -> None:
    events: list[str] = []

    class _TrackedLedger:
        async def start(self) -> None:
            events.append("start")

        async def shutdown(self) -> None:
            events.append("shutdown")

    app = create_app(
        _fake_settings(),
        ledger=_TrackedLedger(),
        preimport=False,
        enable_purge_loop=False,
    )
    async with app.router.lifespan_context(app):
        assert events == ["start"]
    assert events == ["start", "shutdown"]
