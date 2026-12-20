"""Contract tests for GnaniTtsLink (2nd complete quirk, cancel/drain, idle reopen, pacing)."""

from __future__ import annotations

import asyncio
import base64
import json
import ssl
from typing import Any

import pytest
from pydantic import SecretStr

from app.config import Settings
from app.providers.gnani_tts import INTERVIEWER_VOICE, GnaniTtsLink, TtsError
from app.providers.pacing import GnaniPacer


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


class FakeTtsSocket:
    def __init__(self, responses_by_request: list[list[dict[str, Any] | str]]) -> None:
        self._responses_by_request = list(responses_by_request)
        self._incoming: asyncio.Queue[str | None] = asyncio.Queue()
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))
        if self._responses_by_request:
            script = self._responses_by_request.pop(0)
            for item in script:
                if item == "__STALL__":
                    return  # never enqueue second complete
                self._incoming.put_nowait(json.dumps(item))

    async def recv(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise RuntimeError("socket closed")
        return item

    def push_message(self, payload: dict[str, Any]) -> None:
        self._incoming.put_nowait(json.dumps(payload))

    async def close(self) -> None:
        self.closed = True
        self._incoming.put_nowait(None)


def _audio_msg(pcm: bytes, idx: int) -> dict[str, Any]:
    return {
        "type": "audio",
        "data": {
            "chunk_index": idx,
            "audio": base64.b64encode(pcm).decode("ascii"),
            "is_final": False,
        },
    }


def _first_complete(idx: int = 2) -> dict[str, Any]:
    return {"type": "complete", "data": {"chunk_index": idx, "audio": "", "is_final": True}}


def _second_complete(req_id: str = "req-1") -> dict[str, Any]:
    return {"type": "complete", "message": "Streaming completed", "request_id": req_id}


def _make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "_env_file": None,
        "gnani_api_key": SecretStr("fake-gnani-tts-key"),
        "gnani_min_request_interval_ms": 1100,
        "gnani_socket_budget": 18,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def test_tts_validates_voice_at_startup() -> None:
    pacer = GnaniPacer(min_interval_ms=0, socket_budget=18)
    link = GnaniTtsLink(settings=_make_settings(), pacer=pacer)
    assert link.voice == INTERVIEWER_VOICE == "Shivani"

    with pytest.raises(ValueError, match="voice"):
        GnaniTtsLink(settings=_make_settings(), pacer=pacer, voice="Nalini")  # v2.5 voice


async def test_tts_request_ends_only_on_second_complete_and_keeps_next_request_in_sync() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=1100, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    chunk1 = b"\x01\x02" * 40
    chunk2 = b"\x03\x04" * 40
    chunk3 = b"\x05\x06" * 40
    sock = FakeTtsSocket(
        [
            [
                {"type": "start", "request_id": "r1"},
                _audio_msg(chunk1, 1),
                _first_complete(2),
                _audio_msg(chunk2, 3),  # even if any trailing frame precedes 2nd complete
                _second_complete("r1"),
            ],
            [
                {"type": "start", "request_id": "r1"},
                _audio_msg(chunk3, 1),
                _first_complete(2),
                _second_complete("r1"),
            ],
        ]
    )
    connect_calls: list[dict[str, Any]] = []

    async def fake_connect(url: str, **kwargs: Any) -> FakeTtsSocket:
        connect_calls.append({"url": url, **kwargs})
        return sock

    link = GnaniTtsLink(
        settings=_make_settings(),
        pacer=pacer,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    try:
        out1 = [c async for c in link.synthesize(gen=1, text="First clause.")]
        out2 = [c async for c in link.synthesize(gen=1, text="Second clause.")]

        # Reused the same single socket.
        assert len(connect_calls) == 1
        call = connect_calls[0]
        assert call["url"] == "wss://api.vachana.ai/api/v1/tts"
        assert call["compression"] is None
        assert isinstance(call["ssl"], ssl.SSLContext)
        assert call["additional_headers"]["X-API-Key-ID"] == "fake-gnani-tts-key"

        # Request payload shape.
        req0 = sock.sent[0]
        assert req0["voice"] == "Shivani"
        assert req0["model"] == "timbre-v3.0"
        assert req0["language"] == "en-IN"
        assert req0["audio_config"] == {
            "sample_rate": 24000,
            "container": "raw",
            "encoding": "linear_pcm",
        }

        assert out1 == [chunk1, chunk2]
        assert out2 == [chunk3]
        # Synthesis messages on an already-open socket are NOT paced (no 1.1 s gap between clauses).
        assert clock.now == pytest.approx(0.0)
        assert clock.sleeps == []
    finally:
        await link.close()
    assert pacer.active_sockets == 0


async def test_tts_handshake_is_still_paced_while_synthesis_messages_are_not() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=1100, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    # Simulate STT handshake taking the first pacer slot at t=0.0.
    await pacer.wait_request_slot()
    assert clock.now == pytest.approx(0.0)

    sock1 = FakeTtsSocket(
        [
            [{"type": "start"}, _audio_msg(b"C1", 1), _first_complete(2), _second_complete()],
            [{"type": "start"}, _audio_msg(b"C2", 1), _first_complete(2), _second_complete()],
        ]
    )
    sock2 = FakeTtsSocket(
        [
            [{"type": "start"}, _audio_msg(b"C3", 1), _first_complete(2), _second_complete()],
        ]
    )
    sockets = iter([sock1, sock2])
    connect_times: list[float] = []

    async def fake_connect(url: str, **kwargs: Any) -> FakeTtsSocket:
        connect_times.append(clock.now)
        return next(sockets)

    link = GnaniTtsLink(
        settings=_make_settings(),
        pacer=pacer,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    try:
        # First TTS handshake MUST wait 1.1 s after STT handshake.
        out1 = [c async for c in link.synthesize(gen=1, text="Clause one.")]
        assert out1 == [b"C1"]
        assert connect_times == [pytest.approx(1.1)]

        # Second clause on the warm socket MUST NOT wait on the pacer.
        t_before = clock.now
        out2 = [c async for c in link.synthesize(gen=1, text="Clause two.")]
        assert out2 == [b"C2"]
        assert clock.now == pytest.approx(t_before)

        # Drop socket; immediate reopen MUST still be paced (>= 1.1 s after handshake 1).
        await link._drop_socket()
        out3 = [c async for c in link.synthesize(gen=2, text="After reopen.")]
        assert out3 == [b"C3"]
        assert len(connect_times) == 2
        assert connect_times[1] - connect_times[0] >= 1.1 - 1e-6
    finally:
        await link.close()


async def test_tts_retries_once_after_interval_on_synthesis_error_then_succeeds() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=1100, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    sock = FakeTtsSocket(
        [
            [{"type": "error", "message": "Rate limit exceeded (429)"}],
            [
                {"type": "start"},
                _audio_msg(b"OK_RETRY", 1),
                _first_complete(2),
                _second_complete(),
            ],
        ]
    )

    async def fake_connect(url: str, **kwargs: Any) -> FakeTtsSocket:
        return sock

    link = GnaniTtsLink(
        settings=_make_settings(gnani_min_request_interval_ms=1100),
        pacer=pacer,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    try:
        out = [c async for c in link.synthesize(gen=1, text="Retry me once.")]
        assert out == [b"OK_RETRY"]
        assert len(sock.sent) == 2
        assert clock.sleeps == [pytest.approx(1.1)]
        assert clock.now == pytest.approx(1.1)
    finally:
        await link.close()


async def test_tts_cancel_discards_remaining_chunks_and_keeps_warm_socket() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    sock = FakeTtsSocket([])
    connects = 0

    async def fake_connect(url: str, **kwargs: Any) -> FakeTtsSocket:
        nonlocal connects
        connects += 1
        return sock

    link = GnaniTtsLink(
        settings=_make_settings(),
        pacer=pacer,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    try:
        gen1_chunks: list[bytes] = []

        async def run_gen1() -> None:
            async for chunk in link.synthesize(gen=1, text="Long question to interrupt."):
                gen1_chunks.append(chunk)
                if len(gen1_chunks) == 1:
                    link.cancel(1)

        task = asyncio.create_task(run_gen1())
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        # Feed chunk 1, then after cancel feed chunk 2 + both completes.
        sock.push_message({"type": "start"})
        sock.push_message(_audio_msg(b"AAAA", 1))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sock.push_message(_audio_msg(b"BBBB", 2))
        sock.push_message(_first_complete(3))
        sock.push_message(_second_complete())
        await task

        # Chunk 2 was discarded, socket stayed warm (not closed).
        assert gen1_chunks == [b"AAAA"]
        assert sock.closed is False

        # Next generation reuses the warm socket cleanly.
        sock.push_message({"type": "start"})
        sock.push_message(_audio_msg(b"CCCC", 1))
        sock.push_message(_first_complete(2))
        sock.push_message(_second_complete())
        gen2_chunks = [c async for c in link.synthesize(gen=2, text="Next reply.")]
        assert gen2_chunks == [b"CCCC"]
        assert connects == 1
    finally:
        await link.close()


async def test_tts_cancel_reopens_socket_if_second_complete_times_out() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    sock1 = FakeTtsSocket([])
    sock2 = FakeTtsSocket(
        [
            [
                {"type": "start"},
                _audio_msg(b"FRESH", 1),
                _first_complete(2),
                _second_complete(),
            ]
        ]
    )
    sockets = iter([sock1, sock2])
    connects = 0

    async def fake_connect(url: str, **kwargs: Any) -> FakeTtsSocket:
        nonlocal connects
        connects += 1
        return next(sockets)

    link = GnaniTtsLink(
        settings=_make_settings(),
        pacer=pacer,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
        cancel_drain_timeout_s=0.05,  # fast real timeout for test
    )
    try:
        got: list[bytes] = []

        async def run_gen1() -> None:
            async for chunk in link.synthesize(gen=1, text="Will stall after cancel."):
                got.append(chunk)
                link.cancel(1)

        task = asyncio.create_task(run_gen1())
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        sock1.push_message(_audio_msg(b"PART", 1))
        # Never send second complete on sock1.
        await task

        assert got == [b"PART"]
        assert sock1.closed is True

        # Next synthesis opens sock2.
        got2 = [c async for c in link.synthesize(gen=2, text="Recovered.")]
        assert got2 == [b"FRESH"]
        assert connects == 2
    finally:
        await link.close()


async def test_tts_cancel_during_handshake_sends_no_request() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    handshake_gate = asyncio.Event()
    sock = FakeTtsSocket([])

    async def slow_connect(url: str, **kwargs: Any) -> FakeTtsSocket:
        await handshake_gate.wait()
        return sock

    link = GnaniTtsLink(
        settings=_make_settings(),
        pacer=pacer,
        ws_connect=slow_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    try:

        async def run() -> list[bytes]:
            return [c async for c in link.synthesize(gen=7, text="Should never send.")]

        task = asyncio.create_task(run())
        await asyncio.sleep(0)
        link.cancel(7)
        handshake_gate.set()
        chunks = await task

        assert chunks == []
        assert sock.sent == []
    finally:
        await link.close()


async def test_tts_reopens_socket_after_45s_idle() -> None:
    clock = FakeClock(start=10.0)
    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    sock1 = FakeTtsSocket(
        [[{"type": "start"}, _audio_msg(b"ONE", 1), _first_complete(2), _second_complete()]]
    )
    sock2 = FakeTtsSocket(
        [[{"type": "start"}, _audio_msg(b"TWO", 1), _first_complete(2), _second_complete()]]
    )
    sockets = iter([sock1, sock2])
    connects = 0

    async def fake_connect(url: str, **kwargs: Any) -> FakeTtsSocket:
        nonlocal connects
        connects += 1
        return next(sockets)

    link = GnaniTtsLink(
        settings=_make_settings(),
        pacer=pacer,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    try:
        out1 = [c async for c in link.synthesize(gen=1, text="Hello.")]
        assert out1 == [b"ONE"]
        assert connects == 1

        # Advance past 45 s idle threshold.
        clock.now += 46.0
        out2 = [c async for c in link.synthesize(gen=2, text="Still there?")]
        assert out2 == [b"TWO"]
        assert sock1.closed is True
        assert connects == 2
        assert pacer.active_sockets == 1
    finally:
        await link.close()
    assert pacer.active_sockets == 0


async def test_tts_raises_tts_error_on_server_error_message() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    sock = FakeTtsSocket(
        [
            [{"type": "error", "message": "Invalid voice"}],
            [{"type": "error", "message": "Invalid voice"}],
        ]
    )

    async def fake_connect(url: str, **kwargs: Any) -> FakeTtsSocket:
        return sock

    link = GnaniTtsLink(
        settings=_make_settings(gnani_min_request_interval_ms=1100),
        pacer=pacer,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    try:
        with pytest.raises(TtsError, match="Invalid voice"):
            _ = [c async for c in link.synthesize(gen=1, text="Hi")]
        assert len(sock.sent) == 2
        assert clock.sleeps == [pytest.approx(1.1)]
    finally:
        await link.close()


async def test_tts_yields_first_audio_chunk_before_recording_usage_in_ledger() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    events: list[str] = []

    class OrderLedger:
        async def try_reserve(self, provider: str, *, requests: int = 1, tokens: int = 0) -> bool:
            events.append("reserve")
            return True

        async def record(
            self, provider: str, *, requests: int = 0, tokens: int = 0, units: int = 0
        ) -> None:
            events.append(f"record:{units}")

    sock = FakeTtsSocket(
        [[{"type": "start"}, _audio_msg(b"PCM1", 1), _first_complete(2), _second_complete()]]
    )

    async def fake_connect(url: str, **kwargs: Any) -> FakeTtsSocket:
        return sock

    link = GnaniTtsLink(
        settings=_make_settings(),
        pacer=pacer,
        ledger=OrderLedger(),  # type: ignore[arg-type]
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    try:
        async for chunk in link.synthesize(gen=1, text="Hello"):
            events.append(f"chunk:{len(chunk)}")
    finally:
        await link.close()

    assert events == ["reserve", "chunk:4", "record:5"]
