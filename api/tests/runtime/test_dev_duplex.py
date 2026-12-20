"""Contract tests for /ws/dev/duplex (development-only raw STT + TTS duplex route)."""

from __future__ import annotations

import asyncio
import struct
from collections.abc import AsyncIterator, Callable
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr
from starlette.websockets import WebSocketDisconnect

from app.config import Settings
from app.core.protocol import CLOSE_NOT_FOUND, UPLINK_FRAME_BYTES
from app.providers.gnani_stt import SttEvent, SttTranscript
from app.routes.ws import router


class FakeDevStt:
    def __init__(self, on_event: Callable[[SttEvent], None]) -> None:
        self._on_event = on_event
        self.frames: list[bytes] = []
        self.committed = False
        self.closed = False

    async def start(self) -> None:
        return None

    def push_audio(self, frame: bytes) -> None:
        self.frames.append(frame)
        if len(self.frames) == 2:
            self._on_event(
                SttTranscript(
                    text="Hello from duplex mic.",
                    segment_id="dev-seg-1",
                    audio_duration_ms=64.0,
                    latency_ms=120.0,
                    utterance_id="u-1",
                    at_monotonic=1.0,
                )
            )

    async def commit(self) -> None:
        self.committed = True

    async def close(self) -> None:
        self.closed = True


class FakeDevTts:
    def __init__(self) -> None:
        self.requests: list[tuple[int, str]] = []
        self.closed = False

    async def warm_connect(self) -> None:
        return None

    async def synthesize(self, gen: int, text: str) -> AsyncIterator[bytes]:
        self.requests.append((gen, text))
        await asyncio.sleep(0)
        yield b"\x10\x20" * 16
        yield b"\x30\x40" * 16

    def cancel(self, gen: int) -> None:
        return None

    async def close(self) -> None:
        self.closed = True


def _make_app(env: str = "development") -> tuple[FastAPI, list[FakeDevStt], list[FakeDevTts]]:
    settings = Settings(
        _env_file=None,  # type: ignore[call-arg]
        env=env,  # type: ignore[arg-type]
        gnani_api_key=SecretStr("fake-key"),
        groq_api_key=SecretStr("fake-key"),
        ticket_secret=SecretStr("real-test-secret-value"),
        status_token=SecretStr("real-test-token-value"),
    )
    app = FastAPI()
    app.state.settings = settings
    stts: list[FakeDevStt] = []
    ttss: list[FakeDevTts] = []

    def stt_factory(**kwargs: Any) -> FakeDevStt:
        inst = FakeDevStt(kwargs["on_event"])
        stts.append(inst)
        return inst

    def tts_factory(**kwargs: Any) -> FakeDevTts:
        inst = FakeDevTts()
        ttss.append(inst)
        return inst

    app.state.stt_factory = stt_factory
    app.state.tts_factory = tts_factory
    app.include_router(router)
    return app, stts, ttss


def test_dev_duplex_streams_audio_to_stt_captions_and_say_to_tts_frames() -> None:
    app, stts, ttss = _make_app(env="development")
    client = TestClient(app)

    with client.websocket_connect("/ws/dev/duplex") as ws:
        ws.send_bytes(b"\x01\x00" * (UPLINK_FRAME_BYTES // 2))
        ws.send_bytes(b"\x02\x00" * (UPLINK_FRAME_BYTES // 2))
        caption = ws.receive_json()
        assert caption["t"] == "caption"
        assert caption["role"] == "candidate"
        assert caption["text"] == "Hello from duplex mic."
        assert caption["final"] is True

        ws.send_json({"t": "say", "text": "Hi from Gyan."})
        frame0 = ws.receive_bytes()
        frame1 = ws.receive_bytes()
        done = ws.receive_json()

        gen0, seq0 = struct.unpack("<II", frame0[:8])
        gen1, seq1 = struct.unpack("<II", frame1[:8])
        assert (gen0, seq0) == (1, 0)
        assert (gen1, seq1) == (1, 1)
        assert frame0[8:] == b"\x10\x20" * 16
        assert frame1[8:] == b"\x30\x40" * 16
        assert done["t"] == "say_done"
        assert done["gen"] == 1

    assert len(stts) == 1 and stts[0].closed is True
    assert len(ttss) == 1 and ttss[0].closed is True


def test_dev_duplex_is_disabled_in_production() -> None:
    app, _, _ = _make_app(env="production")
    client = TestClient(app)

    with pytest.raises(WebSocketDisconnect) as exc_info, client.websocket_connect("/ws/dev/duplex"):
        pass

    assert exc_info.value.code == CLOSE_NOT_FOUND
