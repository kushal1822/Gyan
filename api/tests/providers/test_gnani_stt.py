"""Contract tests for GnaniSttLink (headers, 32ms sender, stall recovery, dedupe, reconnect)."""

from __future__ import annotations

import asyncio
import json
import ssl
import struct
from typing import Any

from pydantic import SecretStr
from websockets.exceptions import ConnectionClosedError
from websockets.frames import Close

from app.config import Settings
from app.core.protocol import UPLINK_FRAME_BYTES
from app.providers.gnani_stt import (
    GnaniSttLink,
    SttClosed,
    SttError,
    SttEvent,
    SttSpeechStart,
    SttTranscript,
    is_silence_frame,
    sanitize_keyterms,
    sanitize_text_header,
)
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


class FakeSttSocket:
    def __init__(self, clock: FakeClock, *, initial_messages: list[str] | None = None) -> None:
        self._clock = clock
        self._incoming: asyncio.Queue[str | Exception | None] = asyncio.Queue()
        for msg in initial_messages or [json.dumps({"type": "connected", "request_id": "req-1"})]:
            self._incoming.put_nowait(msg)
        self.sent: list[tuple[float, bytes | str]] = []
        self.closed = False

    def push_server(self, payload: dict[str, Any]) -> None:
        self._incoming.put_nowait(json.dumps(payload))

    def push_exception(self, exc: Exception) -> None:
        self._incoming.put_nowait(exc)

    def push_eof(self) -> None:
        self._incoming.put_nowait(None)

    async def recv(self) -> str:
        item = await self._incoming.get()
        if isinstance(item, Exception):
            raise item
        if item is None:
            raise ConnectionClosedError(Close(1000, "normal"), None)
        return item

    async def send(self, data: bytes | str) -> None:
        if self.closed:
            raise ConnectionClosedError(Close(1006, "closed"), None)
        self.sent.append((self._clock.now, data))

    async def close(self) -> None:
        self.closed = True
        self._incoming.put_nowait(None)

    def __aiter__(self) -> FakeSttSocket:
        return self

    async def __anext__(self) -> str:
        item = await self._incoming.get()
        if item is None:
            raise StopAsyncIteration
        if isinstance(item, Exception):
            raise item
        return item


def _make_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "_env_file": None,
        "gnani_api_key": SecretStr("fake-gnani-stt-key"),
        "stt_min_silence_ms": 600,
        "stt_vad_threshold": 0.6,
        "gnani_min_request_interval_ms": 1100,
        "gnani_socket_budget": 18,
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def _silence_frame() -> bytes:
    return b"\x00" * UPLINK_FRAME_BYTES


def _speech_frame(amplitude: int = 4000) -> bytes:
    # 512 int16 samples = 1024 bytes
    return struct.pack("<512h", *([amplitude, -amplitude] * 256))


def test_strided_silence_check_distinguishes_silence_and_speech() -> None:
    assert is_silence_frame(_silence_frame()) is True
    assert is_silence_frame(_speech_frame(50)) is True
    assert is_silence_frame(_speech_frame(4000)) is False


def test_header_sanitizers_enforce_ascii_no_newlines_and_limits() -> None:
    raw_terms = [
        "Kafka\nInjected",
        "Kubernetes\r\n",
        "  pgBouncer  ",
        "café",
        "日本語",
        "Kafka Injected",  # duplicate after newline -> space normalization
        *[f"term{i}" for i in range(50)],
    ]
    clean = sanitize_keyterms(raw_terms)
    assert len(clean) == 40
    assert all(t.isascii() and "\n" not in t and "\r" not in t for t in clean)
    assert "Kafka Injected" in clean
    assert "pgBouncer" in clean
    assert "caf" in clean  # non-ASCII stripped, ASCII kept
    assert all(t != "" for t in clean)

    topic = sanitize_text_header("Backend\nEngineer — café " + "x" * 250, max_len=200)
    assert len(topic) <= 200
    assert topic.isascii()
    assert "\n" not in topic

    prev = sanitize_text_header("Earlier\r\nsaid " + "y" * 400, max_len=300)
    assert len(prev) <= 300
    assert prev.isascii()
    assert "\r" not in prev and "\n" not in prev


async def test_stt_connect_sets_required_headers_compression_none_and_system_ssl() -> None:
    clock = FakeClock()
    pacer = GnaniPacer(
        min_interval_ms=1100, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    connect_calls: list[dict[str, Any]] = []
    sock = FakeSttSocket(clock)

    async def fake_connect(url: str, **kwargs: Any) -> FakeSttSocket:
        connect_calls.append({"url": url, **kwargs})
        return sock

    events: list[SttEvent] = []
    link = GnaniSttLink(
        settings=_make_settings(),
        pacer=pacer,
        on_event=events.append,
        keyterms=["Kafka", "Redis\nHack", "नमस्ते"],
        topic="Backend\ninterview",
        previous_text=None,  # fresh session -> omitted
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    await link.start()
    try:
        assert len(connect_calls) == 1
        call = connect_calls[0]
        assert call["url"] == "wss://api.vachana.ai/stt/v3/stream"
        assert call["compression"] is None
        assert isinstance(call["ssl"], ssl.SSLContext)
        h = call["additional_headers"]
        assert h["x-api-key-id"] == "fake-gnani-stt-key"
        assert h["model"] == "prisma-v3.0"
        assert h["language_code"] == "en-IN"
        assert h["x-sample-rate"] == "16000"
        assert h["format"] == "transcribe"
        assert h["x-min-silence-ms"] == "600"
        assert h["x-vad-threshold"] == "0.6"
        assert h["x-idle-timeout-sec"] == "900"
        assert h["x-max-speech-s"] == "30"
        assert json.loads(h["keyterms"]) == ["Kafka", "Redis Hack"]
        assert h["topic"] == "Backend interview"
        assert "previous_text" not in h
        assert pacer.active_sockets == 1
    finally:
        await link.close()
    assert pacer.active_sockets == 0


async def test_stt_sender_sends_exact_1024_bytes_at_32ms_cadence_and_never_bursts_speech() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    sock = FakeSttSocket(clock)

    async def fake_connect(url: str, **kwargs: Any) -> FakeSttSocket:
        return sock

    link = GnaniSttLink(
        settings=_make_settings(),
        pacer=pacer,
        on_event=lambda _e: None,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    await link.start()
    try:
        # Push 1 frame: 2-frame jitter buffer holds it until a 2nd frame arrives.
        link.push_audio(_speech_frame(3000))
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        assert len(sock.sent) == 0

        # Push 4 more speech frames (including a short frame that must be padded to 1024 bytes).
        link.push_audio(_speech_frame(3500))
        link.push_audio(_speech_frame(4000))
        link.push_audio(_speech_frame(4500))
        link.push_audio(_speech_frame(5000)[:500])  # partial -> padded to 1024

        # Let sender drain all 5 frames.
        for _ in range(30):
            await asyncio.sleep(0)
            if len(sock.sent) >= 5:
                break

        binary_sends = [(t, d) for t, d in sock.sent if isinstance(d, bytes)]
        assert len(binary_sends) == 5
        assert all(len(d) == UPLINK_FRAME_BYTES for _, d in binary_sends)
        # Verify monotonic 32 ms spacing (never bursted).
        for idx in range(1, len(binary_sends)):
            gap = binary_sends[idx][0] - binary_sends[idx - 1][0]
            assert gap >= 0.032 - 1e-6
    finally:
        await link.close()


async def test_stt_sender_after_stall_drops_silence_only_and_paces_queued_speech() -> None:
    clock = FakeClock(start=0.0)
    stall_gate = asyncio.Event()
    send_count = 0

    class StallingSocket(FakeSttSocket):
        async def send(self, data: bytes | str) -> None:
            nonlocal send_count
            await super().send(data)
            send_count += 1
            if send_count == 1:
                # Simulate a 300ms event-loop / network stall after frame 1
                clock.now += 0.300
                await stall_gate.wait()

    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    sock = StallingSocket(clock)

    async def fake_connect(url: str, **kwargs: Any) -> FakeSttSocket:
        return sock

    link = GnaniSttLink(
        settings=_make_settings(),
        pacer=pacer,
        on_event=lambda _e: None,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    await link.start()
    try:
        # Kick off frame 1 + frame 2 (silence)
        s1 = _speech_frame(2000)
        s2 = _speech_frame(6000)
        s3 = _speech_frame(7000)
        link.push_audio(s1)
        link.push_audio(_silence_frame())
        for _ in range(10):
            await asyncio.sleep(0)
            if send_count == 1:
                break
        assert send_count == 1

        # While stalled, 4 silence frames and 2 speech frames arrive.
        for _ in range(4):
            link.push_audio(_silence_frame())
        link.push_audio(s2)
        link.push_audio(s3)

        # Release stall.
        stall_gate.set()
        for _ in range(40):
            await asyncio.sleep(0)
            if any(d == s3 for _, d in sock.sent):
                break

        binary_sends = [(t, d) for t, d in sock.sent if isinstance(d, bytes)]
        sent_frames = [d for _, d in binary_sends]
        # All 3 speech frames MUST be preserved (never dropped).
        assert s1 in sent_frames
        assert s2 in sent_frames
        assert s3 in sent_frames
        # Excess silence frames during the stall MUST have been dropped.
        silence_sent = sum(1 for d in sent_frames if is_silence_frame(d))
        assert silence_sent < 5
        # Speech frames s2 and s3 MUST NOT burst: at least 32 ms apart.
        idx_s2 = sent_frames.index(s2)
        idx_s3 = sent_frames.index(s3)
        assert binary_sends[idx_s3][0] - binary_sends[idx_s2][0] >= 0.032 - 1e-6
    finally:
        await link.close()


async def test_stt_sender_has_zero_cumulative_drift_under_quantized_timer_jitter() -> None:
    """Simulate Windows 15.6 ms timer ticks: monotonic deadlines must not drift behind real time."""
    tick = 0.015625
    clock = FakeClock(start=0.0)

    async def quantized_sleep(delay: float) -> None:
        if delay > 0:
            ticks = int(delay / tick) + 1
            clock.now += ticks * tick
        await asyncio.sleep(0)

    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=quantized_sleep, jitter_fn=lambda: 0
    )
    sock = FakeSttSocket(clock)

    async def fake_connect(url: str, **kwargs: Any) -> FakeSttSocket:
        return sock

    link = GnaniSttLink(
        settings=_make_settings(),
        pacer=pacer,
        on_event=lambda _e: None,
        ws_connect=fake_connect,
        clock=clock,
        sleep=quantized_sleep,
    )
    await link.start()
    try:
        frame = _speech_frame(3000)
        for _ in range(100):
            link.push_audio(frame)
        for _ in range(250):
            await asyncio.sleep(0)
            if len(sock.sent) >= 100:
                break

        binary_sends = [(t, d) for t, d in sock.sent if isinstance(d, bytes)]
        assert len(binary_sends) == 100
        total_elapsed = binary_sends[-1][0] - binary_sends[0][0]
        # 99 intervals * 0.032 s = 3.168 s; must stay within ~1 timer tick (no cumulative drift).
        assert abs(total_elapsed - 99 * 0.032) < 0.05
    finally:
        await link.close()


async def test_stt_commit_drains_buffered_frames_before_sending_commit() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    sock = FakeSttSocket(clock)

    async def fake_connect(url: str, **kwargs: Any) -> FakeSttSocket:
        return sock

    link = GnaniSttLink(
        settings=_make_settings(),
        pacer=pacer,
        on_event=lambda _e: None,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    await link.start()
    try:
        # Only 1 frame pushed (normally held by 2-frame jitter buffer).
        f1 = _speech_frame(4000)
        link.push_audio(f1)
        await link.commit()

        assert len(sock.sent) == 2
        assert sock.sent[0][1] == f1
        assert json.loads(sock.sent[1][1]) == {"type": "commit"}
    finally:
        await link.close()


async def test_stt_commit_goes_out_after_queued_frames_while_new_frames_keep_arriving() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    sock = FakeSttSocket(clock)

    async def fake_connect(url: str, **kwargs: Any) -> FakeSttSocket:
        return sock

    link = GnaniSttLink(
        settings=_make_settings(),
        pacer=pacer,
        on_event=lambda _e: None,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    await link.start()
    try:
        before = [_speech_frame(4000 + i) for i in range(3)]
        for f in before:
            link.push_audio(f)
        commit_task = asyncio.create_task(link.commit())
        await asyncio.sleep(0)
        # The browser keeps streaming after Done, so the uplink queue never drains to empty.
        for i in range(300):
            link.push_audio(_speech_frame(5000 + i))
            await asyncio.sleep(0)
            if commit_task.done():
                break
        assert commit_task.done()
        sent = [d for _, d in sock.sent]
        commit_idx = next(
            i
            for i, d in enumerate(sent)
            if isinstance(d, str) and json.loads(d)["type"] == "commit"
        )
        assert sent[:commit_idx][:3] == before
        assert commit_idx == 3
    finally:
        await link.close()


async def test_stt_commit_waits_for_frames_queued_while_a_frame_send_is_in_flight() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )

    class SlowFirstSendSocket(FakeSttSocket):
        def __init__(self, clock: FakeClock) -> None:
            super().__init__(clock)
            self.in_send = asyncio.Event()
            self.release = asyncio.Event()

        async def send(self, data: bytes | str) -> None:
            if isinstance(data, bytes) and not self.in_send.is_set():
                self.in_send.set()
                await self.release.wait()
            await super().send(data)

    sock = SlowFirstSendSocket(clock)

    async def fake_connect(url: str, **kwargs: Any) -> FakeSttSocket:
        return sock

    link = GnaniSttLink(
        settings=_make_settings(),
        pacer=pacer,
        on_event=lambda _e: None,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    await link.start()
    try:
        first, second = _speech_frame(4100), _speech_frame(4200)
        link.push_audio(first)
        link.push_audio(second)
        await asyncio.wait_for(sock.in_send.wait(), timeout=2.0)
        # Done arrives while frame 1 is still being written to the socket.
        commit_task = asyncio.create_task(link.commit())
        await asyncio.sleep(0)
        sock.release.set()
        await asyncio.wait_for(commit_task, timeout=2.0)
        sent = [d for _, d in sock.sent]
        assert sent[:2] == [first, second]
        assert isinstance(sent[2], str) and json.loads(sent[2])["type"] == "commit"
    finally:
        await link.close()


async def test_stt_emits_events_dedupes_segment_id_and_ignores_processing() -> None:
    clock = FakeClock(start=1.0)
    pacer = GnaniPacer(
        min_interval_ms=0, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    sock = FakeSttSocket(clock)

    async def fake_connect(url: str, **kwargs: Any) -> FakeSttSocket:
        return sock

    events: list[SttEvent] = []
    link = GnaniSttLink(
        settings=_make_settings(),
        pacer=pacer,
        on_event=events.append,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    await link.start()
    try:
        sock.push_server({"type": "speech_start", "utterance_id": "u-1"})
        sock.push_server({"type": "processing"})
        sock.push_server(
            {
                "type": "transcript",
                "text": "I owned the Kafka pipeline.",
                "segment_id": "seg-1",
                "audio_duration_ms": 1800,
                "latency": 420,
                "utterance_id": "u-1",
            }
        )
        # Duplicate segment_id must be ignored.
        sock.push_server(
            {
                "type": "transcript",
                "text": "I owned the Kafka pipeline.",
                "segment_id": "seg-1",
                "audio_duration_ms": 1800,
                "latency": 420,
            }
        )
        sock.push_server({"type": "error", "message": "transient utterance error"})

        for _ in range(20):
            await asyncio.sleep(0)
            if len(events) >= 3:
                break

        assert isinstance(events[0], SttSpeechStart)
        assert events[0].utterance_id == "u-1"
        assert isinstance(events[1], SttTranscript)
        assert events[1].text == "I owned the Kafka pipeline."
        assert events[1].segment_id == "seg-1"
        assert isinstance(events[2], SttError)
        assert len(events) == 3
    finally:
        await link.close()


async def test_stt_reconnects_on_1001_via_pacer_and_sends_previous_text() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=1100, socket_budget=18, clock=clock, sleep=clock.sleep, jitter_fn=lambda: 0
    )
    sockets = [FakeSttSocket(clock), FakeSttSocket(clock)]
    headers_seen: list[dict[str, str]] = []
    connect_times: list[float] = []

    async def fake_connect(url: str, **kwargs: Any) -> FakeSttSocket:
        headers_seen.append(dict(kwargs["additional_headers"]))
        connect_times.append(clock.now)
        return sockets[len(headers_seen) - 1]

    events: list[SttEvent] = []
    link = GnaniSttLink(
        settings=_make_settings(),
        pacer=pacer,
        on_event=events.append,
        ws_connect=fake_connect,
        clock=clock,
        sleep=clock.sleep,
    )
    await link.start()
    try:
        sockets[0].push_server(
            {"type": "transcript", "text": "We scaled Redis cluster.", "segment_id": "s-1"}
        )
        sockets[0].push_exception(ConnectionClosedError(Close(1001, "15 min limit"), None))

        for _ in range(40):
            await asyncio.sleep(0)
            if len(headers_seen) >= 2:
                break

        assert len(headers_seen) == 2
        assert "previous_text" not in headers_seen[0]
        assert headers_seen[1]["previous_text"] == "We scaled Redis cluster."
        # Reconnect respected the pacer (>= 1.1 s after first handshake).
        assert connect_times[1] - connect_times[0] >= 1.1 - 1e-6
        assert any(isinstance(e, SttClosed) and e.will_reconnect for e in events)
        # Only one socket held after reconnect.
        assert pacer.active_sockets == 1
    finally:
        await link.close()
    assert pacer.active_sockets == 0
