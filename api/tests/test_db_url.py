import ssl

import pytest

from app.db import build_asyncpg_config, create_db_engine


def test_engine_keeps_bound_values_out_of_sql_error_messages() -> None:
    engine = create_db_engine("postgresql://u:p@db.example.invalid/gyan")
    try:
        assert engine.sync_engine.hide_parameters is True
    finally:
        engine.sync_engine.dispose()


def test_converts_neon_pooled_url_to_asyncpg_with_ssl_and_disabled_caches() -> None:
    raw = (
        "postgresql://fake_user:fake_pass@"
        "ep-demo-12345-pooler.ap-southeast-1.aws.neon.tech:5432/gyan_dev"
        "?sslmode=require&channel_binding=require"
    )

    cfg = build_asyncpg_config(raw)

    assert cfg.url == (
        "postgresql+asyncpg://fake_user:fake_pass@"
        "ep-demo-12345-pooler.ap-southeast-1.aws.neon.tech:5432/gyan_dev"
    )
    assert "sslmode" not in cfg.url
    assert "channel_binding" not in cfg.url
    assert cfg.connect_args["ssl"] is True
    assert cfg.connect_args["statement_cache_size"] == 0
    assert cfg.connect_args["prepared_statement_cache_size"] == 0


@pytest.mark.parametrize(
    "scheme",
    ["postgres://", "postgresql://", "postgresql+asyncpg://"],
)
def test_accepts_postgres_schemes_and_normalizes_driver(scheme: str) -> None:
    cfg = build_asyncpg_config(
        f"{scheme}fake_u:fake_p@db.example.invalid/gyan?sslmode=require&channel_binding=require"
    )
    assert cfg.url == "postgresql+asyncpg://fake_u:fake_p@db.example.invalid/gyan"
    assert cfg.connect_args["ssl"] is True


def test_translates_libpq_query_params_into_asyncpg_connect_args() -> None:
    raw = (
        "postgresql://fake_u:p%40ss%3Aword@db.example.invalid:5432/gyan"
        "?SSLMODE=REQUIRE&Channel_Binding=require"
        "&application_name=gyan-api&options=endpoint%3Dep-demo&connect_timeout=7"
    )

    cfg = build_asyncpg_config(raw)

    assert cfg.url == "postgresql+asyncpg://fake_u:p%40ss%3Aword@db.example.invalid:5432/gyan"
    assert "?" not in cfg.url
    assert cfg.connect_args["ssl"] is True
    assert cfg.connect_args["server_settings"] == {
        "application_name": "gyan-api",
        "options": "endpoint=ep-demo",
    }
    assert cfg.connect_args["timeout"] == 7.0
    assert cfg.connect_args["statement_cache_size"] == 0
    assert cfg.connect_args["prepared_statement_cache_size"] == 0


def test_sslmode_variants_map_to_asyncpg_connect_args() -> None:
    disabled = build_asyncpg_config("postgresql://u:p@localhost/gyan?sslmode=disable")
    assert disabled.connect_args["ssl"] is False

    verify_ca = build_asyncpg_config("postgresql://u:p@db.example.invalid/gyan?sslmode=verify-ca")
    ctx = verify_ca.connect_args["ssl"]
    assert isinstance(ctx, ssl.SSLContext)
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is False

    omitted = build_asyncpg_config("postgresql://u:p@db.example.invalid/gyan")
    assert omitted.connect_args["ssl"] is True


def test_repr_masks_password() -> None:
    cfg = build_asyncpg_config(
        "postgresql://fake_u:super_secret_fake_pw@db.example.invalid/gyan?sslmode=require"
    )
    rendered = repr(cfg)
    assert "super_secret_fake_pw" not in rendered
    assert "***" in rendered


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "mysql://fake_u:secret_pw_123@db.example.invalid/gyan",
        "postgresql://fake_u:secret_pw_123@/gyan",
        "postgresql://fake_u:secret_pw_123@db.example.invalid/gyan?sslmode=bogus",
        "postgresql://fake_u:secret_pw_123@db.example.invalid/gyan?connect_timeout=-1",
        "postgresql://fake_u:secret_pw_123@db.example.invalid/gyan?unknown_param=1",
        "not-a-url-with-secret_pw_123",
    ],
)
def test_rejects_invalid_urls_without_leaking_credentials(bad_url: str) -> None:
    with pytest.raises(ValueError) as exc_info:
        build_asyncpg_config(bad_url)
    assert "secret_pw_123" not in str(exc_info.value)
    assert exc_info.value.__cause__ is None
