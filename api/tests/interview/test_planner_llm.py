"""Tests for offline_llm: Groq model builder, 5.8K budget, quota ledger, 413/429 shrink+fallback."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from pydantic import BaseModel, SecretStr
from pydantic_ai import Agent, ModelHTTPError
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.openai import OpenAIChatModel

from app.config import Settings
from app.core.ports import LlmUnavailable, Provider
from app.interview.offline_llm import (
    GROQ_BASE_URL,
    MAX_OFFLINE_REQUEST_TOKENS,
    PayloadTooLargeError,
    build_groq_model,
    estimate_tokens,
    resolve_groq_model_id,
    run_offline_agent,
)


class _DummyOut(BaseModel):
    value: str


class _FakeLedger:
    def __init__(self, allowed: dict[str, int] | None = None) -> None:
        self.allowed = (
            allowed if allowed is not None else {"groq-gpt-oss-120b": 5, "groq-gpt-oss-20b": 5}
        )
        self.reserved: list[tuple[str, int, int]] = []
        self.recorded: list[tuple[str, int, int, int]] = []

    async def try_reserve(self, provider: Provider, *, requests: int = 1, tokens: int = 0) -> bool:
        self.reserved.append((provider, requests, tokens))
        rem = self.allowed.get(provider, 0)
        if rem < requests:
            return False
        self.allowed[provider] = rem - requests
        return True

    async def record(
        self, provider: Provider, *, requests: int = 0, tokens: int = 0, units: int = 0
    ) -> None:
        self.recorded.append((provider, requests, tokens, units))


def test_build_groq_model_configures_base_url_ssl_retries_and_reasoning_effort() -> None:
    settings = Settings(
        _env_file=None,
        groq_api_key=SecretStr("test-groq-key-never-logged"),
        ticket_secret=SecretStr("dev-ticket"),
        status_token=SecretStr("dev-status"),
    )
    model = build_groq_model("groq-gpt-oss-120b", settings=settings, max_tokens=1600)
    assert isinstance(model, OpenAIChatModel)
    assert model.model_name == "openai/gpt-oss-120b"
    assert resolve_groq_model_id("groq-gpt-oss-20b") == "openai/gpt-oss-20b"
    assert str(model.client.base_url).rstrip("/") == GROQ_BASE_URL
    assert model.client.max_retries == 0
    assert model.settings is not None
    assert model.settings.get("openai_reasoning_effort") == "low"
    assert model.settings.get("max_tokens") == 1600
    assert model.profile.get("default_structured_output_mode") == "native"


@pytest.mark.asyncio
async def test_run_offline_agent_429_shrinks_once_then_falls_back() -> None:
    settings = Settings(
        _env_file=None,
        groq_api_key=SecretStr("test-key"),
        llm_offline_order=["groq-gpt-oss-120b", "groq-gpt-oss-20b"],
        ticket_secret=SecretStr("dev-ticket"),
        status_token=SecretStr("dev-status"),
    )
    agent: Agent[None, _DummyOut] = Agent(output_type=_DummyOut)
    ledger = _FakeLedger()
    calls: list[tuple[str, bool, str]] = []

    def make_model(provider: str) -> FunctionModel:
        def handler(messages: Any, info: AgentInfo) -> ModelResponse:
            prompt_text = str(messages[-1].parts[0].content)
            shrunk = "[SHRUNK]" in prompt_text
            calls.append((provider, shrunk, prompt_text))
            if provider == "groq-gpt-oss-120b":
                raise ModelHTTPError(status_code=429, model_name=provider, body="rate limit")
            tool_name = info.output_tools[0].name
            return ModelResponse(
                parts=[ToolCallPart(tool_name=tool_name, args={"value": "ok-20b"})]
            )

        return FunctionModel(handler)

    @asynccontextmanager
    async def factory(
        provider: str, max_tokens: int, temperature: float, headers: dict[str, str]
    ) -> AsyncIterator[FunctionModel]:
        headers["x-ratelimit-remaining-tokens"] = "5000"
        yield make_model(provider)

    async def no_sleep(_s: float) -> None:
        return None

    res = await run_offline_agent(
        agent,
        lambda shrunk: (("[SHRUNK] short" if shrunk else "full prompt"), None),
        max_tokens=1500,
        shrunk_max_tokens=1000,
        settings=settings,
        ledger=ledger,
        model_factory=factory,
        sleep_fn=no_sleep,
    )

    assert res.output.value == "ok-20b"
    assert res.provider == "groq-gpt-oss-20b"
    # 120b tried full -> 429 -> tried shrunk -> 429 -> fell back to 20b
    assert [(c[0], c[1]) for c in calls] == [
        ("groq-gpt-oss-120b", False),
        ("groq-gpt-oss-120b", True),
        ("groq-gpt-oss-20b", False),
    ]
    assert len(ledger.reserved) == 3
    assert len(ledger.recorded) == 1
    assert ledger.recorded[0][0] == "groq-gpt-oss-20b"


@pytest.mark.asyncio
async def test_run_offline_agent_413_all_models_raises_payload_too_large() -> None:
    settings = Settings(
        _env_file=None,
        groq_api_key=SecretStr("test-key"),
        llm_offline_order=["groq-gpt-oss-120b", "groq-gpt-oss-20b"],
        ticket_secret=SecretStr("dev-ticket"),
        status_token=SecretStr("dev-status"),
    )
    agent: Agent[None, _DummyOut] = Agent(output_type=_DummyOut)

    @asynccontextmanager
    async def factory(
        provider: str, max_tokens: int, temperature: float, headers: dict[str, str]
    ) -> AsyncIterator[FunctionModel]:
        def handler(messages: Any, info: AgentInfo) -> ModelResponse:
            raise ModelHTTPError(status_code=413, model_name=provider, body="too large")

        yield FunctionModel(handler)

    with pytest.raises(PayloadTooLargeError):
        await run_offline_agent(
            agent,
            lambda shrunk: ("prompt", None),
            max_tokens=1500,
            settings=settings,
            model_factory=factory,
        )


@pytest.mark.asyncio
async def test_run_offline_agent_quota_exhausted_raises_llm_unavailable_quota() -> None:
    settings = Settings(
        _env_file=None,
        groq_api_key=SecretStr("test-key"),
        llm_offline_order=["groq-gpt-oss-120b", "groq-gpt-oss-20b"],
        ticket_secret=SecretStr("dev-ticket"),
        status_token=SecretStr("dev-status"),
    )
    agent: Agent[None, _DummyOut] = Agent(output_type=_DummyOut)
    ledger = _FakeLedger(allowed={"groq-gpt-oss-120b": 0, "groq-gpt-oss-20b": 0})

    with pytest.raises(LlmUnavailable) as exc_info:
        await run_offline_agent(
            agent,
            lambda shrunk: ("prompt", None),
            max_tokens=1500,
            settings=settings,
            ledger=ledger,
        )
    assert exc_info.value.reason == "quota"


@pytest.mark.asyncio
async def test_run_offline_agent_auto_shrinks_when_over_5800_token_budget() -> None:
    settings = Settings(
        _env_file=None,
        groq_api_key=SecretStr("test-key"),
        llm_offline_order=["groq-gpt-oss-120b"],
        ticket_secret=SecretStr("dev-ticket"),
        status_token=SecretStr("dev-status"),
    )
    agent: Agent[None, _DummyOut] = Agent(output_type=_DummyOut)
    seen_shrunk: list[bool] = []
    seen_max_tokens: list[int] = []

    @asynccontextmanager
    async def factory(
        provider: str, max_tokens: int, temperature: float, headers: dict[str, str]
    ) -> AsyncIterator[FunctionModel]:
        seen_max_tokens.append(max_tokens)

        def handler(messages: Any, info: AgentInfo) -> ModelResponse:
            text = str(messages[-1].parts[0].content)
            seen_shrunk.append(text.startswith("SHRUNK"))
            tool_name = info.output_tools[0].name
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={"value": "ok"})])

        yield FunctionModel(handler)

    huge_prompt = "token " * 3500  # ~21k chars -> > 5800 tokens
    assert estimate_tokens(huge_prompt) > MAX_OFFLINE_REQUEST_TOKENS

    res = await run_offline_agent(
        agent,
        lambda shrunk: (("SHRUNK compact prompt" if shrunk else huge_prompt), None),
        max_tokens=1800,
        shrunk_max_tokens=1400,
        settings=settings,
        model_factory=factory,
    )
    assert res.shrunk is True
    assert seen_shrunk == [True]
    assert seen_max_tokens == [1400]


@pytest.mark.asyncio
async def test_run_offline_agent_timeout_fails_over_and_records_failed_retry_usage() -> None:
    from pydantic_ai import ModelRetry, RunContext
    from pydantic_ai.exceptions import ModelTimeoutError

    settings = Settings(
        _env_file=None,
        groq_api_key=SecretStr("test-key"),
        llm_offline_order=["groq-gpt-oss-120b", "groq-gpt-oss-20b"],
        ticket_secret=SecretStr("dev-ticket"),
        status_token=SecretStr("dev-status"),
    )
    ledger = _FakeLedger()

    # 1. ModelTimeoutError on primary fails over to secondary
    agent1: Agent[None, _DummyOut] = Agent(output_type=_DummyOut)

    @asynccontextmanager
    async def timeout_factory(
        provider: str, max_tokens: int, temperature: float, headers: dict[str, str]
    ) -> AsyncIterator[FunctionModel]:
        def handler(messages: Any, info: AgentInfo) -> ModelResponse:
            if provider == "groq-gpt-oss-120b":
                raise ModelTimeoutError(provider, "read timeout")
            tool_name = info.output_tools[0].name
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={"value": "ok"})])

        yield FunctionModel(handler)

    res = await run_offline_agent(
        agent1,
        lambda shrunk: ("prompt", None),
        max_tokens=1000,
        settings=settings,
        ledger=ledger,
        model_factory=timeout_factory,
    )
    assert res.provider == "groq-gpt-oss-20b"

    # 2. Failed ModelRetry still records the extra retry request and tokens in ledger
    ledger2 = _FakeLedger()
    agent2: Agent[None, _DummyOut] = Agent(output_type=_DummyOut, retries=1)

    @agent2.output_validator
    def _always_reject(ctx: RunContext[None], out: _DummyOut) -> _DummyOut:
        raise ModelRetry("always invalid")

    @asynccontextmanager
    async def reject_factory(
        provider: str, max_tokens: int, temperature: float, headers: dict[str, str]
    ) -> AsyncIterator[FunctionModel]:
        def handler(messages: Any, info: AgentInfo) -> ModelResponse:
            tool_name = info.output_tools[0].name
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args={"value": "bad"})])

        yield FunctionModel(handler)

    with pytest.raises(LlmUnavailable):
        await run_offline_agent(
            agent2,
            lambda shrunk: ("prompt", None),
            max_tokens=1000,
            settings=settings,
            ledger=ledger2,
            model_factory=reject_factory,
        )
    # Both providers ran 2 requests each (1 initial + 1 retry): extra_requests=1 recorded for each
    assert sum(req for _, req, _ in ledger2.reserved) == 2
    assert sum(req for _, req, _, _ in ledger2.recorded) == 2
