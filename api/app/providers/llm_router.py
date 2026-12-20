"""Sequential live LLM router with first-token deadline, single failover, and Evon slot guard."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, cast

import httpx

from app.config import Settings
from app.core.ports import LlmUnavailable, Provider, QuotaLedger

logger = logging.getLogger(__name__)

GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
EVON_URL = "https://api.vachana.ai/v1/chat/completions"
EVON_PREWARM_URL = "https://api.vachana.ai"
GROQ_HOST = "api.groq.com"
EVON_HOST = "api.vachana.ai"
GUARDRAIL_RETRY_DELAY_S = 0.2
STREAM_CHUNK_TIMEOUT_S = 25.0
PREWARM_TIMEOUT_S = 4.0
MAX_RETRY_AFTER_S = 60.0
DEFAULT_TEMPERATURE = 0.6

ClockFn = Callable[[], float]
SleepFn = Callable[[float], Awaitable[None]]
TransportFactoryFn = Callable[[], httpx.AsyncBaseTransport]


@dataclass(frozen=True, slots=True)
class _ProviderSpec:
    name: Provider
    host: str
    url: str
    model: str
    reasoning_effort: str
    uses_max_completion_tokens: bool
    min_completion_tokens: int


_PROVIDER_SPECS: dict[str, _ProviderSpec] = {
    "groq-qwen": _ProviderSpec(
        name="groq-qwen",
        host=GROQ_HOST,
        url=GROQ_URL,
        model="qwen/qwen3.8-27b",
        reasoning_effort="none",
        uses_max_completion_tokens=True,
        min_completion_tokens=1,
    ),
    "evon": _ProviderSpec(
        name="evon",
        host=EVON_HOST,
        url=EVON_URL,
        model="evon-v3.5",
        reasoning_effort="none",
        uses_max_completion_tokens=False,
        min_completion_tokens=1,
    ),
    "groq-gpt-oss-20b": _ProviderSpec(
        name="groq-gpt-oss-20b",
        host=GROQ_HOST,
        url=GROQ_URL,
        model="openai/gpt-oss-20b",
        reasoning_effort="low",
        uses_max_completion_tokens=True,
        min_completion_tokens=350,
    ),
}


class _RetryableProviderError(Exception):
    def __init__(self, reason: Literal["quota", "timeout", "error"]) -> None:
        super().__init__(reason)
        self.reason: Literal["quota", "timeout", "error"] = reason


class _GuardrailUnavailableError(Exception):
    """503 guardrail_unavailable: retry once on same provider, never fail over."""


def normalize_messages(messages: Sequence[Mapping[str, Any]]) -> list[dict[str, str]]:
    """Map role 'developer' -> 'system' and strip all non-standard message fields."""
    cleaned: list[dict[str, str]] = []
    for msg in messages:
        role = str(msg.get("role") or "user").strip()
        if role == "developer":
            role = "system"
        elif role not in ("system", "user", "assistant"):
            role = "user"
        content = str(msg.get("content") or "")
        cleaned.append({"role": role, "content": content})
    return cleaned


def _parse_retry_after(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        val = float(raw.strip())
    except ValueError:
        return None
    if val <= 0:
        return None
    return min(val, MAX_RETRY_AFTER_S)


def _body_contains_code(body_text: str, target: str) -> bool:
    lower = body_text.lower()
    if target in lower:
        return True
    try:
        parsed = json.loads(body_text)
    except json.JSONDecodeError:
        return False
    err = parsed.get("error")
    if isinstance(err, dict):
        for field in ("code", "type", "message"):
            val = err.get(field)
            if isinstance(val, str) and target in val.lower():
                return True
    return False


def _estimate_prompt_tokens(messages: Sequence[dict[str, str]]) -> int:
    chars = sum(len(m["content"]) for m in messages)
    return max(32, chars // 4)


class LiveLlmRouter:
    """Implements ports.LlmRouter with raw httpx SSE streaming and strict failover rules."""

    def __init__(
        self,
        *,
        settings: Settings,
        ledger: QuotaLedger | None = None,
        http_client: httpx.AsyncClient | None = None,
        transport_factory: TransportFactoryFn | None = None,
        clock: ClockFn = time.monotonic,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        self._settings = settings
        self._ledger = ledger
        self._external_client = http_client
        self._transport_factory = transport_factory
        self._clients_by_host: dict[str, httpx.AsyncClient] = {}
        self._clock = clock
        self._sleep = sleep
        self._ssl_ctx = ssl.create_default_context()

        self._evon_sem = asyncio.Semaphore(1)
        self._evon_cooldown_s = settings.evon_cooldown_ms / 1000.0
        self._evon_cooldown_until = 0.0
        self._first_token_deadline_s = settings.llm_first_token_deadline_ms / 1000.0
        self._provider_backoff_until: dict[str, float] = {}

        self.last_provider: Provider | None = None
        self.last_failed_over: bool = False

    def _get_client_for_host(self, host: str) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        client = self._clients_by_host.get(host)
        if client is None or client.is_closed:
            kwargs: dict[str, Any] = {
                "http2": False,
                "timeout": httpx.Timeout(
                    connect=10.0, read=STREAM_CHUNK_TIMEOUT_S, write=10.0, pool=5.0
                ),
                "limits": httpx.Limits(
                    max_keepalive_connections=4,
                    max_connections=8,
                    keepalive_expiry=120.0,
                ),
            }
            if self._transport_factory is not None:
                kwargs["transport"] = self._transport_factory()
            else:
                kwargs["verify"] = self._ssl_ctx
            client = httpx.AsyncClient(**kwargs)
            self._clients_by_host[host] = client
        return client

    def client_for_provider(self, provider: str) -> httpx.AsyncClient:
        """Return the long-lived keep-alive AsyncClient for a provider's host."""
        spec = _PROVIDER_SPECS[provider]
        return self._get_client_for_host(spec.host)

    async def prewarm(self) -> None:
        """Pre-warm TLS + keep-alive TCP sockets for configured live hosts without chat quota."""
        hosts: list[str] = []
        for provider_name in self._settings.llm_live_order:
            spec = _PROVIDER_SPECS.get(provider_name)
            if spec is not None and spec.host not in hosts:
                hosts.append(spec.host)

        async def _warm_host(host: str) -> None:
            client = self._get_client_for_host(host)
            try:
                if host == GROQ_HOST:
                    groq_key = self._settings.groq_api_key.get_secret_value().strip()
                    headers = {"Authorization": f"Bearer {groq_key}"} if groq_key else {}
                    await client.get(GROQ_MODELS_URL, headers=headers, timeout=PREWARM_TIMEOUT_S)
                elif host == EVON_HOST:
                    await client.head(EVON_PREWARM_URL, timeout=PREWARM_TIMEOUT_S)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.debug("LLM TLS prewarm skipped host=%s (%s)", host, type(exc).__name__)

        if hosts:
            await asyncio.gather(*(_warm_host(h) for h in hosts), return_exceptions=True)

    async def aclose(self) -> None:
        clients = list(self._clients_by_host.values())
        self._clients_by_host.clear()
        for client in clients:
            with contextlib.suppress(Exception):
                await client.aclose()

    def _headers_for(self, spec: _ProviderSpec) -> dict[str, str]:
        if spec.name == "evon":
            key = self._settings.gnani_api_key.get_secret_value().strip()
            return {"X-API-Key-ID": key}
        key = self._settings.groq_api_key.get_secret_value().strip()
        return {"Authorization": f"Bearer {key}"}

    def _body_for(
        self, spec: _ProviderSpec, messages: list[dict[str, str]], max_tokens: int
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": spec.model,
            "messages": messages,
            "stream": True,
            "stream_options": {"include_usage": True},
            "temperature": DEFAULT_TEMPERATURE,
            "reasoning_effort": spec.reasoning_effort,
        }
        tokens = max(max_tokens, spec.min_completion_tokens)
        if spec.uses_max_completion_tokens:
            body["max_completion_tokens"] = tokens
        else:
            body["max_tokens"] = tokens
        return body

    async def stream_reply(
        self, messages: list[dict[str, str]], *, max_tokens: int = 150
    ) -> AsyncIterator[str]:
        """Yield content deltas; fail over at most once and only before the first yielded token."""
        cleaned = normalize_messages(messages)
        order = [p for p in self._settings.llm_live_order if p in _PROVIDER_SPECS]
        if not order:
            raise LlmUnavailable("error")

        self.last_provider = None
        self.last_failed_over = False

        failovers_used = 0
        attempted_any = False
        last_reason: Literal["quota", "timeout", "error"] = "error"
        saw_quota = False

        for provider_name in order:
            spec = _PROVIDER_SPECS[provider_name]

            # Respect active Retry-After backoff if another provider can serve.
            backoff_until = self._provider_backoff_until.get(spec.name, 0.0)
            if self._clock() < backoff_until:
                last_reason = "quota"
                saw_quota = True
                continue

            if attempted_any and failovers_used >= 1:
                break

            if self._ledger is not None:
                reserved = await self._ledger.try_reserve(spec.name, requests=1)
                if not reserved:
                    last_reason = "quota"
                    saw_quota = True
                    continue

            if attempted_any:
                failovers_used += 1
                self.last_failed_over = True
            attempted_any = True

            yielded_any = False
            guardrail_retries = 0
            saw_guardrail_error = False
            while True:
                try:
                    async for delta in self._stream_one_provider(spec, cleaned, max_tokens):
                        if not yielded_any:
                            self.last_provider = spec.name
                            yielded_any = True
                        yield delta
                    return
                except LlmUnavailable:
                    raise
                except _GuardrailUnavailableError:
                    saw_guardrail_error = True
                    if guardrail_retries < 1:
                        guardrail_retries += 1
                        await self._sleep(GUARDRAIL_RETRY_DELAY_S)
                        continue
                    # Never send unscreened text to another provider after 503 guardrail error.
                    raise LlmUnavailable("error") from None
                except _RetryableProviderError as exc:
                    last_reason = exc.reason
                    if yielded_any or saw_guardrail_error:
                        # Never fail over after first token or after a guardrail 503 retry.
                        raise LlmUnavailable(exc.reason) from None
                    break

        if not attempted_any and saw_quota:
            raise LlmUnavailable("quota")
        raise LlmUnavailable(last_reason)

    async def _stream_one_provider(
        self,
        spec: _ProviderSpec,
        messages: list[dict[str, str]],
        max_tokens: int,
    ) -> AsyncIterator[str]:
        client = self._get_client_for_host(spec.host)
        headers = self._headers_for(spec)
        body = self._body_for(spec, messages, max_tokens)

        deadline_budget = self._first_token_deadline_s
        acquired_evon = False
        stream_opened = False
        completed_normally = False
        yielded_any = False
        usage_tokens: int | None = None

        try:
            if spec.name == "evon":
                try:
                    async with asyncio.timeout(deadline_budget):
                        await self._evon_sem.acquire()
                    acquired_evon = True
                except TimeoutError:
                    raise _RetryableProviderError("timeout") from None

                cooldown_rem = self._evon_cooldown_until - self._clock()
                if cooldown_rem > 0:
                    if cooldown_rem >= deadline_budget:
                        raise _RetryableProviderError("timeout")
                    await self._sleep(cooldown_rem)
                    deadline_budget = max(0.05, deadline_budget - cooldown_rem)

            loop = asyncio.get_running_loop()
            first_token_at = loop.time() + deadline_budget

            stream_cm = client.stream("POST", spec.url, headers=headers, json=body)
            try:
                async with asyncio.timeout(max(0.01, first_token_at - loop.time())):
                    resp = await stream_cm.__aenter__()
            except TimeoutError:
                raise _RetryableProviderError("timeout") from None
            except httpx.HTTPError as exc:
                logger.warning("LLM connect failed provider=%s (%s)", spec.name, type(exc).__name__)
                raise _RetryableProviderError("error") from None

            stream_opened = True
            try:
                if resp.status_code != 200:
                    err_bytes = await resp.aread()
                    err_text = err_bytes.decode("utf-8", errors="replace")[:500]
                    logger.warning("LLM non-200 provider=%s status=%d", spec.name, resp.status_code)
                    completed_normally = True  # No streaming slot left open on HTTP error.
                    if resp.status_code == 400 and _body_contains_code(err_text, "content_filter"):
                        raise LlmUnavailable("content_filter")
                    if resp.status_code == 503 and _body_contains_code(
                        err_text, "guardrail_unavailable"
                    ):
                        raise _GuardrailUnavailableError()
                    if resp.status_code == 429:
                        retry_after = _parse_retry_after(resp.headers.get("retry-after"))
                        if retry_after is not None:
                            self._provider_backoff_until[spec.name] = self._clock() + retry_after
                        raise _RetryableProviderError("quota")
                    raise _RetryableProviderError("error")

                line_iter = resp.aiter_lines().__aiter__()
                while True:
                    if not yielded_any:
                        rem = first_token_at - loop.time()
                        if rem <= 0:
                            raise _RetryableProviderError("timeout")
                        next_timeout = rem
                    else:
                        next_timeout = STREAM_CHUNK_TIMEOUT_S

                    try:
                        async with asyncio.timeout(next_timeout):
                            line = await line_iter.__anext__()
                    except StopAsyncIteration:
                        break
                    except TimeoutError:
                        raise _RetryableProviderError("timeout") from None
                    except httpx.HTTPError as exc:
                        logger.warning(
                            "LLM stream read error provider=%s (%s)",
                            spec.name,
                            type(exc).__name__,
                        )
                        raise _RetryableProviderError("error") from None

                    if not line.startswith("data: "):
                        continue
                    data = line[6:].strip()
                    if not data:
                        continue
                    if data == "[DONE]":
                        completed_normally = True
                        break

                    try:
                        chunk = json.loads(data)
                    except json.JSONDecodeError:
                        continue

                    if "error" in chunk and chunk["error"]:
                        err_str = json.dumps(chunk["error"])
                        if _body_contains_code(err_str, "content_filter"):
                            completed_normally = True
                            raise LlmUnavailable("content_filter")
                        raise _RetryableProviderError("error")

                    usage = chunk.get("usage")
                    if isinstance(usage, dict):
                        total = usage.get("total_tokens")
                        if isinstance(total, int) and total >= 0:
                            usage_tokens = total
                        else:
                            pt = int(usage.get("prompt_tokens") or 0)
                            ct = int(usage.get("completion_tokens") or 0)
                            if pt + ct > 0:
                                usage_tokens = pt + ct

                    choices = chunk.get("choices") or []
                    if not choices:
                        continue
                    first = choices[0]
                    finish = first.get("finish_reason")
                    if finish == "content_filter" and not yielded_any:
                        completed_normally = True
                        raise LlmUnavailable("content_filter")

                    delta = first.get("delta") or {}
                    piece = delta.get("content")
                    if piece:
                        yielded_any = True
                        yield cast(str, piece)

                if not yielded_any:
                    raise _RetryableProviderError("error")
                completed_normally = True
            finally:
                with contextlib.suppress(Exception):
                    await stream_cm.__aexit__(None, None, None)
        finally:
            if spec.name == "evon" and acquired_evon:
                if stream_opened and not completed_normally and self._evon_cooldown_s > 0:
                    self._evon_cooldown_until = self._clock() + self._evon_cooldown_s
                self._evon_sem.release()

            if self._ledger is not None and stream_opened:
                tokens_to_record = usage_tokens
                if tokens_to_record is None and (yielded_any or not completed_normally):
                    tokens_to_record = _estimate_prompt_tokens(messages) + max_tokens // 2
                if tokens_to_record is not None and tokens_to_record > 0:
                    try:
                        await self._ledger.record(spec.name, requests=0, tokens=tokens_to_record)
                    except BaseException:  # noqa: BLE001
                        logger.warning("Failed to record LLM usage for %s", spec.name)
