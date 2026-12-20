"""Groq OpenAI-compatible Pydantic AI model builder, budget guard, and quota-ledger runner."""

from __future__ import annotations

import asyncio
import logging
import math
import re
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from typing import cast

import httpx
from openai import AsyncOpenAI
from pydantic_ai import Agent, ModelAPIError, ModelHTTPError, UnexpectedModelBehavior
from pydantic_ai.exceptions import ModelTimeoutError
from pydantic_ai.models import Model
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.profiles.openai import OpenAIModelProfile, openai_model_profile
from pydantic_ai.providers.openai import OpenAIProvider
from pydantic_ai.usage import RunUsage

from app.config import Settings, get_settings
from app.core.ports import LlmUnavailable, Provider, QuotaLedger

logger = logging.getLogger(__name__)

GROQ_BASE_URL = "https://api.groq.com/openai/v1"
MAX_OFFLINE_REQUEST_TOKENS = 5_800  # Stress-test M2 budget incl. schema, reasoning & completion
MIN_COMPLETION_TOKENS = 512

GROQ_MODEL_IDS: dict[str, str] = {
    "groq-gpt-oss-120b": "openai/gpt-oss-120b",
    "groq-gpt-oss-20b": "openai/gpt-oss-20b",
    "groq-qwen": "qwen/qwen3.8-27b",
}

ModelFactory = Callable[
    [str, int, float, dict[str, str]],
    AbstractAsyncContextManager[Model],
]


class PayloadTooLargeError(LlmUnavailable):
    """Raised when offline requests exceed the provider size/token limit (HTTP 413)."""

    def __init__(self) -> None:
        super().__init__("error")


@dataclass(frozen=True, slots=True)
class OfflineCallResult[OutputT]:
    output: OutputT
    provider: str
    model_id: str
    usage: RunUsage
    rate_limit_headers: dict[str, str] = field(default_factory=dict)
    shrunk: bool = False


def resolve_groq_model_id(provider_name: str) -> str:
    """Map an internal Gyan provider slug to its Groq OpenAI-compatible model ID."""
    if provider_name in GROQ_MODEL_IDS:
        return GROQ_MODEL_IDS[provider_name]
    if "/" in provider_name:
        return provider_name
    raise ValueError(f"Unsupported offline Groq provider: {provider_name!r}")


def estimate_tokens(text: str) -> int:
    """Conservative token estimate (chars / 3.5) to protect Groq's 8K TPM cap."""
    if not text:
        return 0
    return math.ceil(len(text) / 3.5)


def _extract_rate_limit_headers(headers: httpx.Headers) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in headers.items():
        lower = key.lower()
        if lower.startswith("x-ratelimit-") or lower == "retry-after":
            out[lower] = value
    return out


def _make_groq_http_client(
    rate_limit_headers: dict[str, str] | None = None,
) -> httpx.AsyncClient:
    async def _on_response(response: httpx.Response) -> None:
        if rate_limit_headers is not None:
            rate_limit_headers.clear()
            rate_limit_headers.update(_extract_rate_limit_headers(response.headers))

    hooks = {"response": [_on_response]} if rate_limit_headers is not None else None
    return httpx.AsyncClient(
        verify=ssl.create_default_context(),
        timeout=httpx.Timeout(60.0, connect=10.0),
        event_hooks=hooks,
    )


def build_groq_model(
    provider_name: str,
    *,
    settings: Settings | None = None,
    max_tokens: int = 1800,
    temperature: float = 0.2,
    http_client: httpx.AsyncClient | None = None,
    rate_limit_headers: dict[str, str] | None = None,
) -> OpenAIChatModel:
    """Build a Pydantic AI OpenAIChatModel pointed at Groq with strict native JSON schema."""
    cfg = settings or get_settings()
    api_key = cfg.groq_api_key.get_secret_value().strip()
    if not api_key:
        raise LlmUnavailable("error")

    model_id = resolve_groq_model_id(provider_name)
    client_http = http_client or _make_groq_http_client(rate_limit_headers)
    openai_client = AsyncOpenAI(
        base_url=GROQ_BASE_URL,
        api_key=api_key,
        http_client=client_http,  # type: ignore[arg-type]
        max_retries=0,
    )
    provider = OpenAIProvider(openai_client=openai_client)
    profile: OpenAIModelProfile = {
        **openai_model_profile(model_id),
        "default_structured_output_mode": "native",
        "supports_json_schema_output": True,
        "openai_chat_supports_max_completion_tokens": True,
    }
    model_settings = OpenAIChatModelSettings(
        openai_reasoning_effort="low",
        max_tokens=max_tokens,
        temperature=temperature,
    )
    return OpenAIChatModel(
        model_id,
        provider=provider,
        profile=profile,
        settings=model_settings,
    )


@asynccontextmanager
async def open_groq_model(
    provider_name: str,
    *,
    settings: Settings | None = None,
    max_tokens: int = 1800,
    temperature: float = 0.2,
    rate_limit_headers: dict[str, str] | None = None,
) -> AsyncIterator[OpenAIChatModel]:
    """Context manager that creates and cleanly closes a Groq-backed OpenAIChatModel."""
    http_client = _make_groq_http_client(rate_limit_headers)
    try:
        yield build_groq_model(
            provider_name,
            settings=settings,
            max_tokens=max_tokens,
            temperature=temperature,
            http_client=http_client,
        )
    finally:
        await http_client.aclose()


_DURATION_RE = re.compile(r"(?:(\d+(?:\.\d+)?)m)?(?:(\d+(?:\.\d+)?)s)?(?:(\d+(?:\.\d+)?)ms)?")


def parse_reset_seconds(raw: str | None) -> float:
    """Parse Groq duration header strings such as '1m12.5s', '4.2s', or '800ms'."""
    if not raw:
        return 0.0
    text = raw.strip().lower()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    match = _DURATION_RE.fullmatch(text)
    if not match:
        return 0.0
    mins, secs, millis = match.groups()
    total = 0.0
    if mins:
        total += float(mins) * 60.0
    if secs:
        total += float(secs)
    if millis:
        total += float(millis) / 1000.0
    return total


async def pace_from_rate_limit_headers(
    headers: dict[str, str],
    *,
    min_remaining_tokens: int = 3_500,
    max_wait_s: float = 15.0,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> float:
    """Pause briefly before a sequential call when per-minute token headroom is low (M2)."""
    rem_raw = headers.get("x-ratelimit-remaining-tokens")
    if rem_raw is None:
        return 0.0
    try:
        remaining = int(rem_raw)
    except ValueError:
        return 0.0
    if remaining >= min_remaining_tokens:
        return 0.0
    reset_s = parse_reset_seconds(headers.get("x-ratelimit-reset-tokens"))
    wait_s = min(max_wait_s, max(0.5, reset_s if reset_s > 0 else 2.0))
    logger.info(
        "Pacing offline Groq request for %.2fs (remaining_tokens=%d).",
        wait_s,
        remaining,
    )
    await sleep_fn(wait_s)
    return wait_s


def _is_size_400(exc: ModelHTTPError) -> bool:
    if exc.status_code != 400:
        return False
    body = str(exc.body or "").lower()
    return any(
        hint in body
        for hint in (
            "context_length_exceeded",
            "request too large",
            "too many tokens",
            "max tokens",
        )
    )


async def run_offline_agent[DepsT, OutputT](
    agent: Agent[DepsT, OutputT],
    build_prompt: Callable[[bool], tuple[str, DepsT]],
    *,
    max_tokens: int,
    shrunk_max_tokens: int | None = None,
    schema_tokens: int = 450,
    instructions_tokens: int = 450,
    temperature: float = 0.2,
    settings: Settings | None = None,
    provider_order: Sequence[str] | None = None,
    ledger: QuotaLedger | None = None,
    model: Model | None = None,
    model_factory: ModelFactory | None = None,
    rate_limit_sink: dict[str, str] | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> OfflineCallResult[OutputT]:
    """Run an offline agent with 5.8K budget guard, quota ledger, and shrink+fallback."""
    cfg = settings or get_settings()
    eff_shrunk_max = shrunk_max_tokens if shrunk_max_tokens is not None else min(max_tokens, 1400)

    unshrunk_prompt, _ = build_prompt(False)
    est_unshrunk = (
        estimate_tokens(unshrunk_prompt) + schema_tokens + instructions_tokens + max_tokens
    )
    start_shrunk = est_unshrunk > MAX_OFFLINE_REQUEST_TOKENS

    order = list(provider_order) if provider_order is not None else list(cfg.llm_offline_order)
    providers = [order[0] if order else "groq-gpt-oss-120b"] if model is not None else order

    saw_quota_denial = False
    saw_rate_limit = False
    saw_size_error = False
    saw_timeout = False
    any_attempt_ran = False
    last_error: Exception | None = None

    async def _record_usage(provider_slug: str, run_usage: RunUsage) -> None:
        if ledger is None:
            return
        extra_requests = max(0, (run_usage.requests or 0) - 1)
        tokens = run_usage.total_tokens or 0
        if extra_requests > 0 or tokens > 0:
            await ledger.record(
                cast(Provider, provider_slug),
                requests=extra_requests,
                tokens=tokens,
            )

    for provider_name in providers:
        attempts = [True] if start_shrunk else [False, True]
        for shrunk in attempts:
            prompt, deps = build_prompt(shrunk)
            target_completion = eff_shrunk_max if shrunk else max_tokens
            est_input = estimate_tokens(prompt) + schema_tokens + instructions_tokens
            if est_input > MAX_OFFLINE_REQUEST_TOKENS - MIN_COMPLETION_TOKENS:
                saw_size_error = True
                if not shrunk:
                    continue
                break
            if est_input + target_completion > MAX_OFFLINE_REQUEST_TOKENS:
                target_completion = MAX_OFFLINE_REQUEST_TOKENS - est_input

            if ledger is not None:
                allowed = await ledger.try_reserve(
                    cast(Provider, provider_name),
                    requests=1,
                    tokens=0,
                )
                if not allowed:
                    saw_quota_denial = True
                    logger.warning("Offline quota denied for provider=%s.", provider_name)
                    break

            any_attempt_ran = True
            headers: dict[str, str] = {}
            run_usage = RunUsage()
            try:
                if model is not None:
                    result = await agent.run(prompt, deps=deps, model=model, usage=run_usage)
                    model_id = getattr(model, "model_name", provider_name)
                elif model_factory is not None:
                    async with model_factory(
                        provider_name, target_completion, temperature, headers
                    ) as built_model:
                        result = await agent.run(
                            prompt, deps=deps, model=built_model, usage=run_usage
                        )
                        model_id = getattr(built_model, "model_name", provider_name)
                else:
                    async with open_groq_model(
                        provider_name,
                        settings=cfg,
                        max_tokens=target_completion,
                        temperature=temperature,
                        rate_limit_headers=headers,
                    ) as groq_model:
                        result = await agent.run(
                            prompt, deps=deps, model=groq_model, usage=run_usage
                        )
                        model_id = groq_model.model_name
            except ModelHTTPError as exc:
                last_error = exc
                status = exc.status_code
                await _record_usage(provider_name, run_usage)
                if rate_limit_sink is not None and headers:
                    rate_limit_sink.clear()
                    rate_limit_sink.update(headers)
                logger.warning(
                    "Offline LLM HTTP %s (%s) on provider=%s (shrunk=%s, rl=%s).",
                    status,
                    exc.provider_error_code or "unknown",
                    provider_name,
                    shrunk,
                    headers,
                )
                if status == 413 or _is_size_400(exc):
                    saw_size_error = True
                    if not shrunk:
                        continue
                    break
                if status == 429:
                    saw_rate_limit = True
                    if not shrunk:
                        retry_after = exc.retry_after
                        if retry_after is not None and 0 < retry_after <= 2.5:
                            await sleep_fn(retry_after)
                        continue
                    break
                break
            except (
                ModelAPIError,
                UnexpectedModelBehavior,
                httpx.HTTPError,
                OSError,
            ) as exc:
                last_error = exc
                if isinstance(exc, (ModelTimeoutError, httpx.TimeoutException)):
                    saw_timeout = True
                await _record_usage(provider_name, run_usage)
                logger.warning(
                    "Offline LLM failure (%s) on provider=%s (shrunk=%s).",
                    type(exc).__name__,
                    provider_name,
                    shrunk,
                )
                break

            usage = result.usage
            await _record_usage(provider_name, usage)

            if rate_limit_sink is not None and headers:
                rate_limit_sink.clear()
                rate_limit_sink.update(headers)

            return OfflineCallResult(
                output=result.output,
                provider=provider_name,
                model_id=model_id,
                usage=usage,
                rate_limit_headers=dict(headers),
                shrunk=shrunk,
            )

    if saw_quota_denial and not any_attempt_ran:
        raise LlmUnavailable("quota") from last_error
    if saw_rate_limit or saw_quota_denial:
        raise LlmUnavailable("quota") from last_error
    if saw_size_error:
        raise PayloadTooLargeError() from last_error
    if saw_timeout:
        raise LlmUnavailable("timeout") from last_error
    raise LlmUnavailable("error") from last_error
