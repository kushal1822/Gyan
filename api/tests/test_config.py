import logging
from pathlib import Path

import pytest
from pydantic import SecretStr, ValidationError

from app.config import Settings

ENV_KEYS = (
    "ENV",
    "GNANI_API_KEY",
    "GROQ_API_KEY",
    "DATABASE_URL",
    "ALLOWED_ORIGINS",
    "TICKET_SECRET",
    "STATUS_TOKEN",
    "LLM_LIVE_ORDER",
    "LLM_OFFLINE_ORDER",
    "MAX_LIVE_SESSIONS",
    "GNANI_SOCKET_BUDGET",
    "STT_MIN_SILENCE_MS",
    "STT_VAD_THRESHOLD",
    "BARGE_IN_DUCK_MS",
    "BARGE_IN_STOP_MS",
    "ECHO_OVERLAP",
    "DAILY_LLM_TOKEN_CAP",
    "DAILY_TTS_CHAR_CAP",
    "DAILY_STT_SECONDS_CAP",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ENV_KEYS:
        monkeypatch.delenv(key, raising=False)


def test_defaults_and_comma_list_parsing() -> None:
    settings = Settings(
        _env_file=None,
        ticket_secret=SecretStr("dev-ticket"),
        status_token=SecretStr("dev-status"),
    )

    assert settings.env == "development"
    assert settings.allowed_origins == ["http://localhost:3000"]
    assert settings.llm_live_order == ["groq-qwen", "evon", "groq-gpt-oss-20b"]
    assert settings.llm_offline_order == ["groq-gpt-oss-120b", "groq-gpt-oss-20b"]
    assert settings.max_live_sessions == 1
    assert settings.gnani_socket_budget == 18
    assert settings.stt_min_silence_ms == 600
    assert settings.stt_vad_threshold == 0.6
    assert settings.barge_in_duck_ms == 100
    assert settings.barge_in_stop_ms == 375
    assert settings.echo_overlap == 0.6
    assert settings.groq_daily_request_cap < 100
    assert settings.evon_daily_token_cap < 100_000
    assert settings.daily_llm_token_cap > 0
    assert settings.daily_tts_char_cap > 0
    assert settings.daily_stt_seconds_cap > 0


def test_vad_speaking_fallback_gate_cannot_be_zero() -> None:
    # 0 ms would re-fire the gate in a busy loop while the candidate seems to be speaking.
    with pytest.raises(ValidationError):
        Settings(_env_file=None, turn_gate_vad_speaking_ms=0)


def test_reads_comma_lists_from_env_vars(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "ALLOWED_ORIGINS",
        " http://localhost:3000 , https://gyan.example.invalid , ",
    )
    monkeypatch.setenv("LLM_LIVE_ORDER", "groq-qwen, evon")
    monkeypatch.setenv("LLM_OFFLINE_ORDER", "groq-gpt-oss-20b")
    monkeypatch.setenv("TICKET_SECRET", "fake-ticket")
    monkeypatch.setenv("STATUS_TOKEN", "fake-status")

    settings = Settings(_env_file=None)

    assert settings.allowed_origins == [
        "http://localhost:3000",
        "https://gyan.example.invalid",
    ]
    assert settings.llm_live_order == ["groq-qwen", "evon"]
    assert settings.llm_offline_order == ["groq-gpt-oss-20b"]


def test_dev_generates_per_process_ephemeral_secrets_and_warns_without_leaking(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="app.config"):
        first = Settings(_env_file=None)
        second = Settings(_env_file=None)

    ticket_val = first.ticket_secret.get_secret_value()
    status_val = first.status_token.get_secret_value()

    assert len(ticket_val) >= 32
    assert len(status_val) >= 32
    assert ticket_val != status_val
    assert second.ticket_secret.get_secret_value() == ticket_val
    assert second.status_token.get_secret_value() == status_val

    log_text = caplog.text
    assert "TICKET_SECRET" in log_text
    assert "STATUS_TOKEN" in log_text
    assert ticket_val not in log_text
    assert status_val not in log_text


def test_production_requires_ticket_secret_and_status_token() -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, env="production")

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            env="production",
            ticket_secret=SecretStr("prod-ticket-only"),
        )

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            env="production",
            status_token=SecretStr("prod-status-only"),
        )

    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            env="production",
            ticket_secret=SecretStr("replace-with-random-secret"),
            status_token=SecretStr("prod-status-token"),
        )

    prod = Settings(
        _env_file=None,
        env="production",
        ticket_secret=SecretStr("prod-ticket-secret"),
        status_token=SecretStr("prod-status-token"),
    )
    assert prod.env == "production"
    assert prod.ticket_secret.get_secret_value() == "prod-ticket-secret"
    assert prod.status_token.get_secret_value() == "prod-status-token"


def test_production_refuses_a_wildcard_allowed_origin() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            env="production",
            ticket_secret=SecretStr("prod-ticket-secret"),
            status_token=SecretStr("prod-status-token"),
            allowed_origins="https://gyan.example.app, *",
        )
    dev = Settings(_env_file=None, allowed_origins="*")
    assert dev.allowed_origins == ["*"]


def test_production_refuses_to_read_uploads_in_the_api_process() -> None:
    with pytest.raises(ValidationError):
        Settings(
            _env_file=None,
            env="production",
            ticket_secret=SecretStr("prod-ticket-secret"),
            status_token=SecretStr("prod-status-token"),
            allowed_origins="https://gyan.example.app",
            resume_parse_isolated=False,
        )
    assert Settings(_env_file=None, resume_parse_isolated=False).resume_parse_isolated is False


def test_validation_error_never_leaks_secret_input_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("GNANI_API_KEY", "fake-gnani-leak-check")
    monkeypatch.setenv("GROQ_API_KEY", "fake-groq-leak-check")
    monkeypatch.setenv(
        "DATABASE_URL",
        "postgresql://u:fake-db-leak-check@db.example.invalid/gyan",
    )
    monkeypatch.setenv("STATUS_TOKEN", "fake-status-leak-check")

    with pytest.raises(ValidationError) as exc_info:
        Settings(_env_file=None)

    rendered = f"{exc_info.value}\n{exc_info.value.errors()!r}\n{exc_info.value.json()}"
    for secret in (
        "fake-gnani-leak-check",
        "fake-groq-leak-check",
        "fake-db-leak-check",
        "fake-status-leak-check",
    ):
        assert secret not in rendered


def test_secrets_are_secretstr_and_masked_in_repr_and_json() -> None:
    settings = Settings(
        _env_file=None,
        gnani_api_key=SecretStr("fake-gnani-secret"),
        groq_api_key=SecretStr("fake-groq-secret"),
        database_url=SecretStr("postgresql://u:fake-db-secret@db.example.invalid/gyan"),
        ticket_secret=SecretStr("fake-ticket-secret"),
        status_token=SecretStr("fake-status-secret"),
    )

    for secret_value in (
        "fake-gnani-secret",
        "fake-groq-secret",
        "fake-db-secret",
        "fake-ticket-secret",
        "fake-status-secret",
    ):
        assert secret_value not in repr(settings)
        assert secret_value not in str(settings.model_dump(mode="json"))


def test_env_example_documents_every_setting() -> None:
    env_example = Path(__file__).resolve().parent.parent / ".env.example"
    lines = env_example.read_text(encoding="utf-8").splitlines()
    documented_keys = {
        line.split("=", 1)[0].strip()
        for line in lines
        if line.strip() and not line.strip().startswith("#") and "=" in line
    }
    expected_keys = {field.upper() for field in Settings.model_fields}
    assert expected_keys <= documented_keys
