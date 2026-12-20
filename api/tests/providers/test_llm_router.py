"""Contract tests for LiveLlmRouter (failover, content_filter, 503 retry, Evon sem+cooldown)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from app.config import Settings
from app.core.ports import LlmUnavailable, Provider
from app.providers.llm_router import LiveLlmRouter, normalize_messages


class FakeClock:
    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        if delay > 0:
            self.now += delay
        await asyncio.sleep(0)


class RecordingLedger:
    def __init__(self, deny: set[str] | None = None) -> None:
        self.deny = deny or set()
        self.reserved: list[tuple[str, int, int]] = []
        self.recorded: list[tuple[str, int, int, int]] = []

    async def try_reserve(self, provider: Provider, *, requests: int = 1, tokens: int = 0) -> bool:
        self.reserved.append((provider, requests, tokens))
        return provider not in self.deny

    async def record(
        self, provider: Provider, *, requests: int = 0, tokens: int = 0, units: int = 0
    ) -> None:
        self.recorded.append((provider, requests, tokens, units))


def _sse_lines(
    deltas: list[str],
    *,
    usage: dict[str, int] | None = None,
    finish_reason: str = "stop",
) -> list[bytes]:
    lines: list[bytes] = []
    for delta in deltas:
        chunk = {"choices": [{"delta": {"content": delta}, "finish_reason": None}]}
        lines.append(f"data: {json.dumps(chunk)}\n\n".encode())
    final_chunk = {"choices": [{"delta": {}, "finish_reason": finish_reason}]}
    lines.append(f"data: {json.dumps(final_chunk)}\n\n".encode())
    if usage is not None:
        lines.append(f"data: {json.dumps({'choices': [], 'usage': usage})}\n\n".encode())
    lines.append(b"data: [DONE]\n\n")
    return lines


class ScriptedByteStream(httpx.AsyncByteStream):
    def __init__(
        self,
        agen_factory: Callable[[], AsyncIterator[bytes]],
        *,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self._agen_factory = agen_factory
        self._on_close = on_close
        self._agen: AsyncIterator[bytes] | None = None

    async def __aiter__(self) -> AsyncIterator[bytes]:
        self._agen = self._agen_factory()
        async for chunk in self._agen:
            yield chunk

    async def aclose(self) -> None:
        if self._agen is not None and hasattr(self._agen, "aclose"):
            await self._agen.aclose()
        if self._on_close is not None:
            self._on_close()


class ScriptedTransport(httpx.AsyncBaseTransport):
    def __init__(
        self, handler: Callable[[httpx.Request], httpx.Response | AsyncIterator[bytes]]
    ) -> None:
        self._handler = handler
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else {}
        self.requests.append((str(request.url), dict(request.headers), body))
        result = self._handler(request)
        if isinstance(result, httpx.Response):
            return result
        return httpx.Response(200, stream=ScriptedByteStream(lambda: result))


def _make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "_env_file": None,
        "gnani_api_key": SecretStr("fake-gnani-key"),
        "groq_api_key": SecretStr("fake-groq-key"),
        "llm_live_order": ["groq-qwen", "evon", "groq-gpt-oss-20b"],
        "llm_first_token_deadline_ms": 500,
        "evon_cooldown_ms": 1500,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def test_normalize_messages_maps_developer_to_system_and_strips_extra_fields() -> None:
    raw = [
        {"role": "developer", "content": "State line", "extra": 123, "name": "sys"},
        {"role": "user", "content": "Hello", "turn_seq": 4},
        {"role": "assistant", "content": "Hi", "spoken_only": True},
    ]
    cleaned = normalize_messages(raw)
    assert cleaned == [
        {"role": "system", "content": "State line"},
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi"},
    ]


async def test_router_streams_primary_payload_and_records_usage() -> None:
    ledger = RecordingLedger()

    def handler(req: httpx.Request) -> httpx.Response:
        async def gen() -> AsyncIterator[bytes]:
            for line in _sse_lines(
                ["[PROBE:result] ", "What changed?"], usage={"total_tokens": 92}
            ):
                yield line

        return httpx.Response(200, stream=ScriptedByteStream(gen))

    transport = ScriptedTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        router = LiveLlmRouter(
            settings=_make_settings(),
            ledger=ledger,
            http_client=client,
        )
        tokens = [
            tok
            async for tok in router.stream_reply(
                [
                    {"role": "developer", "content": "System prompt", "foo": "bar"},
                    {"role": "user", "content": "We reduced latency."},
                ],
                max_tokens=150,
            )
        ]

    assert "".join(tokens) == "[PROBE:result] What changed?"
    assert router.last_provider == "groq-qwen"
    assert len(transport.requests) == 1
    url, headers, body = transport.requests[0]
    assert url == "https://api.groq.com/openai/v1/chat/completions"
    assert headers["authorization"] == "Bearer fake-groq-key"
    assert body["model"] == "qwen/qwen3.8-27b"
    assert body["reasoning_effort"] == "none"
    assert body["max_completion_tokens"] == 150
    assert body["stream"] is True
    assert body["stream_options"] == {"include_usage": True}
    assert body["messages"][0] == {"role": "system", "content": "System prompt"}
    assert ledger.reserved == [("groq-qwen", 1, 0)]
    assert ledger.recorded == [("groq-qwen", 0, 92, 0)]


async def test_router_fails_over_at_most_once_before_first_token() -> None:
    ledger = RecordingLedger()
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append(body["model"])
        if body["model"] == "qwen/qwen3.8-27b":
            return httpx.Response(429, headers={"Retry-After": "10"}, json={"error": "rate_limit"})
        if body["model"] == "evon-v3.5":
            return httpx.Response(500, json={"error": "boom"})

        async def gen() -> AsyncIterator[bytes]:
            for line in _sse_lines(["Should not be reached"]):
                yield line

        return httpx.Response(200, stream=ScriptedByteStream(gen))

    transport = ScriptedTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        router = LiveLlmRouter(settings=_make_settings(), ledger=ledger, http_client=client)
        with pytest.raises(LlmUnavailable) as exc_info:
            _ = [t async for t in router.stream_reply([{"role": "user", "content": "Hi"}])]

    # Tried primary (groq-qwen) + 1 failover (evon), did NOT try 3rd provider!
    assert calls == ["qwen/qwen3.8-27b", "evon-v3.5"]
    assert exc_info.value.reason == "error"
    # ...and never reserved quota for the provider it did not call.
    assert [p for p, _, _ in ledger.reserved] == ["groq-qwen", "evon"]


async def test_router_fails_over_on_first_token_timeout_to_evon() -> None:
    ledger = RecordingLedger()
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append(body["model"])
        if body["model"] == "qwen/qwen3.8-27b":

            async def slow_gen() -> AsyncIterator[bytes]:
                await asyncio.sleep(5.0)
                yield b"data: [DONE]\n\n"

            return httpx.Response(200, stream=ScriptedByteStream(slow_gen))

        async def evon_gen() -> AsyncIterator[bytes]:
            for line in _sse_lines(["[NEXT] ", "Got it."], usage={"total_tokens": 55}):
                yield line

        return httpx.Response(200, stream=ScriptedByteStream(evon_gen))

    transport = ScriptedTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        router = LiveLlmRouter(
            settings=_make_settings(llm_first_token_deadline_ms=200),
            ledger=ledger,
            http_client=client,
        )
        out = [t async for t in router.stream_reply([{"role": "user", "content": "Hi"}])]

    assert "".join(out) == "[NEXT] Got it."
    assert calls == ["qwen/qwen3.8-27b", "evon-v3.5"]
    assert router.last_provider == "evon"
    # Verify Evon payload shape
    evon_url, evon_headers, evon_body = transport.requests[1]
    assert evon_url == "https://api.vachana.ai/v1/chat/completions"
    assert evon_headers["x-api-key-id"] == "fake-gnani-key"
    assert evon_body["max_tokens"] == 150
    assert "max_completion_tokens" not in evon_body
    assert evon_body["reasoning_effort"] == "none"


async def test_router_never_fails_over_after_first_yielded_token() -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append(body["model"])

        async def broken_after_one() -> AsyncIterator[bytes]:
            yield (
                f"data: {json.dumps({'choices': [{'delta': {'content': 'Hello '}}]})}\n\n".encode()
            )
            raise httpx.ReadError("mid-stream disconnect")

        return httpx.Response(200, stream=ScriptedByteStream(broken_after_one))

    transport = ScriptedTransport(handler)
    yielded: list[str] = []
    async with httpx.AsyncClient(transport=transport) as client:
        router = LiveLlmRouter(settings=_make_settings(), http_client=client)
        with pytest.raises(LlmUnavailable) as exc_info:
            async for tok in router.stream_reply([{"role": "user", "content": "Hi"}]):
                yielded.append(tok)

    assert yielded == ["Hello "]
    assert calls == ["qwen/qwen3.8-27b"]  # NO failover after first token!
    assert exc_info.value.reason == "error"


async def test_router_content_filter_raises_without_failover() -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append(body["model"])
        return httpx.Response(
            400,
            json={"error": {"code": "content_filter", "message": "Input rejected"}},
        )

    transport = ScriptedTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        router = LiveLlmRouter(
            settings=_make_settings(llm_live_order=["evon", "groq-qwen"]),
            http_client=client,
        )
        with pytest.raises(LlmUnavailable) as exc_info:
            _ = [t async for t in router.stream_reply([{"role": "user", "content": "blocked"}])]

    assert exc_info.value.reason == "content_filter"
    assert calls == ["evon-v3.5"]  # NO failover!


async def test_router_503_guardrail_unavailable_retries_once_then_unavailable_no_failover() -> None:
    clock = FakeClock()
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append(body["model"])
        return httpx.Response(
            503,
            json={"error": {"code": "guardrail_unavailable", "message": "Retry later"}},
        )

    transport = ScriptedTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        router = LiveLlmRouter(
            settings=_make_settings(llm_live_order=["evon", "groq-qwen"]),
            http_client=client,
            clock=clock,
            sleep=clock.sleep,
        )
        with pytest.raises(LlmUnavailable) as exc_info:
            _ = [t async for t in router.stream_reply([{"role": "user", "content": "Hi"}])]

    # Retried Evon once, did NOT fail over to unscreened Groq.
    assert calls == ["evon-v3.5", "evon-v3.5"]
    assert len(clock.sleeps) == 1
    assert exc_info.value.reason == "error"


async def test_router_503_guardrail_then_500_does_not_fail_over_to_unscreened_provider() -> None:
    clock = FakeClock()
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content)
        calls.append(body["model"])
        if len(calls) == 1:
            return httpx.Response(
                503,
                json={"error": {"code": "guardrail_unavailable", "message": "Retry later"}},
            )
        return httpx.Response(500, json={"error": "server_error"})

    transport = ScriptedTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        router = LiveLlmRouter(
            settings=_make_settings(llm_live_order=["evon", "groq-qwen"]),
            http_client=client,
            clock=clock,
            sleep=clock.sleep,
        )
        with pytest.raises(LlmUnavailable) as exc_info:
            _ = [t async for t in router.stream_reply([{"role": "user", "content": "Hi"}])]

    assert calls == ["evon-v3.5", "evon-v3.5"]
    assert exc_info.value.reason == "error"


async def test_router_evon_semaphore_and_cancel_cooldown() -> None:
    clock = FakeClock(start=10.0)
    in_flight = 0
    max_in_flight = 0
    evon_request_times: list[float] = []
    first_stream_gate = asyncio.Event()
    first_chunk_sent = asyncio.Event()
    call_num = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal call_num
        call_num += 1
        idx = call_num

        async def gen() -> AsyncIterator[bytes]:
            nonlocal in_flight, max_in_flight
            evon_request_times.append(clock.now)
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                if idx == 1:
                    first_chunk_sent.set()
                    part_chunk = {"choices": [{"delta": {"content": "part1"}}]}
                    yield f"data: {json.dumps(part_chunk)}\n\n".encode()
                    await first_stream_gate.wait()
                else:
                    for line in _sse_lines(["ok"]):
                        yield line
            finally:
                in_flight -= 1

        return httpx.Response(200, stream=ScriptedByteStream(gen))

    transport = ScriptedTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        router = LiveLlmRouter(
            settings=_make_settings(
                llm_live_order=["evon"],
                evon_cooldown_ms=1500,
                llm_first_token_deadline_ms=3000,
            ),
            http_client=client,
            clock=clock,
            sleep=clock.sleep,
        )

        # Start request 1 and cancel it mid-stream (before [DONE]).
        stream1 = router.stream_reply([{"role": "user", "content": "one"}])
        first_tok = await anext(stream1)
        assert first_tok == "part1"
        assert first_chunk_sent.is_set()
        await stream1.aclose()

        # Request 2 immediately after cancel MUST wait for evon_cooldown_ms (1.5 s).
        out2 = [t async for t in router.stream_reply([{"role": "user", "content": "two"}])]
        assert out2 == ["ok"]
        assert max_in_flight == 1
        assert len(evon_request_times) == 2
        assert evon_request_times[1] - evon_request_times[0] >= 1.5 - 1e-6


async def test_router_evon_semaphore_serializes_concurrent_calls() -> None:
    in_flight = 0
    max_in_flight = 0
    gate = asyncio.Event()
    started_first = asyncio.Event()
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        idx = calls

        async def gen() -> AsyncIterator[bytes]:
            nonlocal in_flight, max_in_flight
            in_flight += 1
            max_in_flight = max(max_in_flight, in_flight)
            try:
                if idx == 1:
                    started_first.set()
                    await gate.wait()
                for line in _sse_lines([f"reply-{idx}"]):
                    yield line
            finally:
                in_flight -= 1

        return httpx.Response(200, stream=ScriptedByteStream(gen))

    transport = ScriptedTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        router = LiveLlmRouter(
            settings=_make_settings(llm_live_order=["evon"], llm_first_token_deadline_ms=2000),
            http_client=client,
        )

        async def call(msg: str) -> str:
            return "".join(
                [t async for t in router.stream_reply([{"role": "user", "content": msg}])]
            )

        t1 = asyncio.create_task(call("a"))
        await started_first.wait()
        t2 = asyncio.create_task(call("b"))
        await asyncio.sleep(0.02)
        assert max_in_flight == 1
        gate.set()
        r1, r2 = await asyncio.gather(t1, t2)

    assert r1 == "reply-1"
    assert r2 == "reply-2"
    assert max_in_flight == 1


async def test_router_gpt_oss_20b_payload_and_all_quota_denied() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        async def gen() -> AsyncIterator[bytes]:
            for line in _sse_lines(["[PROBE:result] ", "How fast was it?"]):
                yield line

        return httpx.Response(200, stream=ScriptedByteStream(gen))

    transport = ScriptedTransport(handler)
    async with httpx.AsyncClient(transport=transport) as client:
        router = LiveLlmRouter(
            settings=_make_settings(llm_live_order=["groq-gpt-oss-20b"]),
            http_client=client,
        )
        out = [
            t
            async for t in router.stream_reply([{"role": "user", "content": "Hi"}], max_tokens=150)
        ]

    assert "".join(out) == "[PROBE:result] How fast was it?"
    _, _, body = transport.requests[0]
    assert body["model"] == "openai/gpt-oss-20b"
    assert body["reasoning_effort"] == "low"
    assert body["max_completion_tokens"] >= 350

    denied_ledger = RecordingLedger(deny={"groq-qwen", "evon", "groq-gpt-oss-20b"})
    async with httpx.AsyncClient(transport=transport) as client:
        router_denied = LiveLlmRouter(
            settings=_make_settings(),
            ledger=denied_ledger,
            http_client=client,
        )
        with pytest.raises(LlmUnavailable) as exc_info:
            _ = [t async for t in router_denied.stream_reply([{"role": "user", "content": "Hi"}])]
        assert exc_info.value.reason == "quota"


async def test_router_reuses_one_client_per_host_and_prewarms_tls_without_chat_quota() -> None:
    ledger = RecordingLedger()
    seen: list[tuple[str, str, dict[str, str]]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append((req.method, str(req.url), dict(req.headers)))
        if str(req.url).endswith("/models"):
            return httpx.Response(200, json={"data": []})
        # Evon root HEAD may return 404/405 — prewarm must ignore status and keep connection warm.
        return httpx.Response(404)

    transport = ScriptedTransport(handler)
    router = LiveLlmRouter(
        settings=_make_settings(llm_live_order=["groq-qwen", "evon", "groq-gpt-oss-20b"]),
        ledger=ledger,
        transport_factory=lambda: transport,
    )
    try:
        await router.prewarm()

        # One client per host (api.groq.com shared by qwen & 20b; api.vachana.ai for evon).
        c_qwen = router.client_for_provider("groq-qwen")
        c_oss = router.client_for_provider("groq-gpt-oss-20b")
        c_evon = router.client_for_provider("evon")
        assert c_qwen is c_oss
        assert c_qwen is not c_evon
        # Subsequent lookups reuse the exact same AsyncClient instances.
        assert router.client_for_provider("groq-qwen") is c_qwen
        assert router.client_for_provider("evon") is c_evon

        methods_urls = {(m, u) for m, u, _ in seen}
        assert ("GET", "https://api.groq.com/openai/v1/models") in methods_urls
        assert ("HEAD", "https://api.vachana.ai") in methods_urls
        # Pre-warm must NOT spend chat quota!
        assert ledger.reserved == []
        assert ledger.recorded == []
    finally:
        await router.aclose()
        assert c_qwen.is_closed
        assert c_evon.is_closed
