"""Application configuration loaded from api/.env and environment variables."""

from __future__ import annotations

import logging
import secrets
from functools import lru_cache
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import Field, SecretStr, ValidationInfo, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict

logger = logging.getLogger(__name__)

_API_DIR = Path(__file__).resolve().parent.parent
_DEV_PROCESS_SECRETS: dict[str, str] = {}


def _get_dev_process_secret(field_name: str) -> str:
    secret = _DEV_PROCESS_SECRETS.get(field_name)
    if secret is None:
        secret = secrets.token_urlsafe(32)
        _DEV_PROCESS_SECRETS[field_name] = secret
    return secret


def _split_csv(value: Any, *, strip_trailing_slash: bool = False) -> list[str]:
    if isinstance(value, str):
        raw_items = value.split(",")
    elif isinstance(value, (list, tuple)):
        raw_items = [str(item) for item in value]
    else:
        raise ValueError("Expected a comma-separated string or list of strings.")

    items: list[str] = []
    for raw in raw_items:
        cleaned = raw.strip()
        if strip_trailing_slash and cleaned != "*":
            cleaned = cleaned.rstrip("/")
        if cleaned:
            items.append(cleaned)
    return items


class Settings(BaseSettings):
    """Typed runtime settings for the Gyan API."""

    model_config = SettingsConfigDict(
        env_file=_API_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
        hide_input_in_errors=True,
    )

    env: Literal["development", "production"] = "development"

    # External service credentials and database URL (never log)
    gnani_api_key: SecretStr = Field(default=SecretStr(""))
    groq_api_key: SecretStr = Field(default=SecretStr(""))
    database_url: SecretStr = Field(default=SecretStr(""))

    # Security & CORS
    allowed_origins: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["http://localhost:3000"]
    )
    ticket_secret: SecretStr = Field(default=SecretStr(""), validate_default=True)
    status_token: SecretStr = Field(default=SecretStr(""), validate_default=True)

    # LLM routing order (spike 18 Dec: Qwen TTFT p50 284 ms, Evon 388 ms, gpt-oss-20b 532 ms).
    # Sequential failover at most once and only before audio; no hedging (stress-test M1).
    llm_live_order: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["groq-qwen", "evon", "groq-gpt-oss-20b"]
    )
    llm_offline_order: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["groq-gpt-oss-120b", "groq-gpt-oss-20b"]
    )
    # Planner: 120B rejects the strict PlanDraft schema (json_validate_failed, 18 Dec); 20B passes.
    llm_planner_order: Annotated[list[str], NoDecode] = Field(
        default_factory=lambda: ["groq-gpt-oss-20b", "groq-gpt-oss-120b"]
    )
    llm_first_token_deadline_ms: int = Field(default=1500, ge=200)
    evon_cooldown_ms: int = Field(default=1500, ge=0)

    # Concurrency & voice turn-taking tuning
    max_live_sessions: int = Field(default=1, ge=1)
    gnani_socket_budget: int = Field(default=18, ge=1)
    gnani_min_request_interval_ms: int = Field(default=1100, ge=0)
    stt_min_silence_ms: int = Field(default=600, ge=100, le=2000)
    stt_vad_threshold: float = Field(default=0.6, ge=0.0, le=1.0)
    stt_commit_after_silence_ms: int = Field(default=0, ge=0)  # 0 = off; Done/Space always commits
    turn_gate_short_ms: int = Field(default=700, ge=0)
    turn_gate_open_brief_ms: int = Field(
        default=1600, ge=0
    )  # OPEN question, <30 words or <8 s so far
    turn_gate_open_long_ms: int = Field(default=900, ge=0)
    turn_gate_closing_ms: int = Field(default=600, ge=0)  # "that's it", "so yeah"
    # Re-check interval while the candidate may still be speaking (browser VAD or open Gnani
    # utterance); 0 would spin
    turn_gate_vad_speaking_ms: int = Field(default=4000, ge=500)
    # Close the turn anyway this long after the last transcript (or Gyan's last line)
    turn_gate_vad_speaking_max_ms: int = Field(default=20000, ge=0)
    barge_in_duck_ms: int = Field(default=100, ge=0)
    barge_in_stop_ms: int = Field(default=375, ge=0)
    barge_in_ignore_initial_ms: int = Field(default=300, ge=0)
    echo_overlap: float = Field(default=0.6, ge=0.0, le=1.0)
    echo_window_s: float = Field(default=3.0, ge=0.0)

    # Session limits
    max_session_minutes: int = Field(default=12, ge=1)
    ws_max_lifetime_s: int = Field(default=1200, ge=60)
    # Live LLM calls one interview may start across reconnects (speculative ones included)
    # before it wraps up
    live_llm_calls_max: int = Field(default=60, ge=1)
    live_llm_calls_max_sample: int = Field(default=40, ge=1)  # samples spend the demo reserve
    # Read uploaded résumé files in a child process that can be killed and memory-capped.
    resume_parse_isolated: bool = True
    resume_max_chars: int = Field(default=6000, ge=500)
    jd_max_chars: int = Field(default=3500, ge=300)

    # Daily provider budgets, persisted in Neon (stress-test M3). Caps sit under the free quotas.
    groq_daily_request_cap: int = Field(default=95, ge=1)  # per Groq model (free: 100 RPD)
    evon_daily_token_cap: int = Field(default=95_000, ge=1)  # free: 100K/day, resets 00:00 IST
    demo_reserve_groq_requests: int = Field(default=30, ge=0)
    demo_reserve_evon_tokens: int = Field(default=30_000, ge=0)
    daily_llm_token_cap: int = Field(default=300_000, ge=1)
    daily_tts_char_cap: int = Field(default=150_000, ge=1)
    daily_stt_seconds_cap: int = Field(default=7_200, ge=1)

    # Migrations use Neon's direct (unpooled) host; derived from DATABASE_URL when unset.
    database_url_unpooled: SecretStr = Field(default=SecretStr(""))

    @field_validator("allowed_origins", mode="before")
    @classmethod
    def _parse_allowed_origins(cls, value: Any) -> list[str]:
        return _split_csv(value, strip_trailing_slash=True)

    @model_validator(mode="after")
    def _no_wildcard_origin_in_production(self) -> Settings:
        if self.env == "production" and "*" in self.allowed_origins:
            raise ValueError(
                "ALLOWED_ORIGINS must list exact origins (no '*') when ENV=production."
            )
        if self.env == "production" and not self.resume_parse_isolated:
            # A crafted upload could exhaust the API process's memory.
            raise ValueError("RESUME_PARSE_ISOLATED must stay on when ENV=production.")
        return self

    @field_validator("llm_live_order", "llm_offline_order", "llm_planner_order", mode="before")
    @classmethod
    def _parse_llm_order(cls, value: Any) -> list[str]:
        items = _split_csv(value)
        if not items:
            raise ValueError("LLM model order must include at least one entry.")
        return items

    @field_validator("ticket_secret", "status_token", mode="after")
    @classmethod
    def _ensure_runtime_secret(cls, value: SecretStr, info: ValidationInfo) -> SecretStr:
        env = info.data.get("env")
        if env is None:
            return value
        field_name = info.field_name or ""
        env_name = field_name.upper()
        current = value.get_secret_value().strip()
        is_placeholder = current.lower().startswith("replace-with-")

        if current and not (env == "production" and is_placeholder):
            return value

        if env == "production":
            raise ValueError(
                f"{env_name} must be set to a non-placeholder value when ENV=production."
            )

        logger.warning(
            "%s is unset in development; using an ephemeral per-process secret.",
            env_name,
        )
        return SecretStr(_get_dev_process_secret(field_name))


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Return cached runtime settings loaded from api/.env and the environment."""
    return Settings()
