"""Gnani Realtime TTS (Timbre v3.0) WebSocket link with 2nd-complete handling and pacing."""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import ssl
import time
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import websockets

from app.config import Settings
from app.core.ports import QuotaLedger
from app.core.protocol import DOWNLINK_SAMPLE_RATE
from app.providers.pacing import GnaniPacer, SocketLease

logger = logging.getLogger(__name__)

GNANI_TTS_URL = "wss://api.vachana.ai/api/v1/tts"
TTS_MODEL = "timbre-v3.0"
TTS_LANGUAGE = "en-IN"
TTS_SPEED = 1.0
INTERVIEWER_VOICE = "Shivani"
TIMBRE_V3_VOICES = frozenset({"Shivani", "Avinash", "Lakshmi"})
MAX_TTS_CHARS = 2048
IDLE_REOPEN_S = 45.0
CANCEL_DRAIN_TIMEOUT_S = 2.0
RECV_TIMEOUT_S = 15.0
CANCELLED_GENS_MAX = 256

ClockFn = Callable[[], float]
SleepFn = Callable[[float], Awaitable[None]]
WsConnectFn = Callable[..., Awaitable[Any]]


class TtsError(RuntimeError):
    """Raised when Gnani TTS reports an error or fails mid-request."""


def _is_first_complete(msg: dict[str, Any]) -> bool:
    return msg.get("type") == "complete" and isinstance(msg.get("data"), dict)


def _is_second_complete(msg: dict[str, Any]) -> bool:
    return msg.get("type") == "complete" and not isinstance(msg.get("data"), dict)


class GnaniTtsLink:
    """Single-socket Gnani Timbre v3.0 raw 24 kHz linear PCM TTS link."""

    def __init__(
        self,
        *,
        settings: Settings,
        pacer: GnaniPacer,
        voice: str = INTERVIEWER_VOICE,
        ledger: QuotaLedger | None = None,
        ws_connect: WsConnectFn | None = None,
        clock: ClockFn = time.monotonic,
        sleep: SleepFn = asyncio.sleep,
        idle_reopen_s: float = IDLE_REOPEN_S,
        cancel_drain_timeout_s: float = CANCEL_DRAIN_TIMEOUT_S,
    ) -> None:
        if voice not in TIMBRE_V3_VOICES:
            raise ValueError(
                f"Invalid Timbre v3.0 voice {voice!r}; expected one of {sorted(TIMBRE_V3_VOICES)}"
            )
        self._settings = settings
        self._pacer = pacer
        self._voice = voice
        self._ledger = ledger
        self._ws_connect: WsConnectFn = ws_connect or websockets.connect
        self._clock = clock
        self._sleep = sleep
        self._idle_reopen_s = idle_reopen_s
        self._cancel_drain_timeout_s = cancel_drain_timeout_s
        self._ssl_ctx = ssl.create_default_context()

        self._ws: Any = None
        self._lease: SocketLease | None = None
        self._last_activity_at: float | None = None
        self._request_lock = asyncio.Lock()
        self._cancelled_gens: set[int] = set()
        self._cancelled_order: deque[int] = deque()
        self._active_gen: int | None = None
        self._active_cancel_event: asyncio.Event | None = None
        self._closed = False

    @property
    def voice(self) -> str:
        return self._voice

    def cancel(self, gen: int) -> None:
        """Mark generation `gen` cancelled so remaining chunks are discarded."""
        if gen not in self._cancelled_gens:
            self._cancelled_gens.add(gen)
            self._cancelled_order.append(gen)
            while len(self._cancelled_order) > CANCELLED_GENS_MAX:
                oldest = self._cancelled_order.popleft()
                self._cancelled_gens.discard(oldest)
        if self._active_gen == gen and self._active_cancel_event is not None:
            self._active_cancel_event.set()

    def _is_cancelled(self, gen: int) -> bool:
        return self._closed or gen in self._cancelled_gens

    async def warm_connect(self) -> None:
        """Pre-open the warm TTS socket via the pacer."""
        async with self._request_lock:
            if not self._closed:
                await self._ensure_socket()

    async def _ensure_socket(self) -> Any:
        now = self._clock()
        if (
            self._ws is not None
            and self._last_activity_at is not None
            and (now - self._last_activity_at) > self._idle_reopen_s
        ):
            await self._drop_socket()

        if self._ws is not None:
            return self._ws

        await self._pacer.wait_request_slot()
        lease = self._pacer.acquire_socket()
        headers = {"X-API-Key-ID": self._settings.gnani_api_key.get_secret_value().strip()}
        ws: Any = None
        try:
            ws = await self._ws_connect(
                GNANI_TTS_URL,
                additional_headers=headers,
                ssl=self._ssl_ctx,
                compression=None,
                max_size=None,
            )
        except BaseException:
            if ws is not None:
                with contextlib.suppress(Exception):
                    await ws.close()
            lease.release()
            raise

        self._ws = ws
        self._lease = lease
        self._last_activity_at = self._clock()
        return ws

    async def _drop_socket(self) -> None:
        ws = self._ws
        lease = self._lease
        self._ws = None
        self._lease = None
        self._last_activity_at = None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        if lease is not None:
            lease.release()

    async def synthesize(self, gen: int, text: str) -> AsyncIterator[bytes]:
        """Synthesize `text` for generation `gen`, yielding raw 24 kHz PCM16 LE chunks."""
        cleaned = text.strip()
        if not cleaned or self._is_cancelled(gen):
            return
        if len(cleaned) > MAX_TTS_CHARS:
            cleaned = cleaned[:MAX_TTS_CHARS].rstrip()

        async with self._request_lock:
            if self._is_cancelled(gen):
                return

            cancel_event = asyncio.Event()
            self._active_gen = gen
            self._active_cancel_event = cancel_event
            in_flight = False
            units_recorded = False
            sent_any = False
            try:
                if self._ledger is not None:
                    ok = await self._ledger.try_reserve("gnani-tts", requests=1)
                    if not ok:
                        raise TtsError("gnani-tts daily quota exceeded")

                payload = {
                    "text": cleaned,
                    "voice": self._voice,
                    "model": TTS_MODEL,
                    "language": TTS_LANGUAGE,
                    "speed": TTS_SPEED,
                    "audio_config": {
                        "sample_rate": DOWNLINK_SAMPLE_RATE,
                        "container": "raw",
                        "encoding": "linear_pcm",
                    },
                }
                payload_json = json.dumps(payload)
                retry_delay_s = max(0.0, self._settings.gnani_min_request_interval_ms / 1000.0)

                for attempt in range(2):
                    ws = await self._ensure_socket()
                    if self._is_cancelled(gen):
                        return

                    # Only socket handshakes are paced; synthesis on a warm socket sends at once.
                    await ws.send(payload_json)
                    sent_any = True
                    in_flight = True
                    yielded_any = False
                    saw_first_complete = False
                    retry_requested = False

                    while True:
                        if self._is_cancelled(gen):
                            in_flight = not await self._drain_until_second_complete(ws)
                            return

                        timeout_s = (
                            self._cancel_drain_timeout_s if saw_first_complete else RECV_TIMEOUT_S
                        )
                        raw = await self._recv_or_cancel(ws, cancel_event, timeout_s)
                        if raw is None:
                            # Cancelled while waiting for recv -> drain to second complete.
                            in_flight = not await self._drain_until_second_complete(ws)
                            return

                        msg = json.loads(raw) if isinstance(raw, str) else {}
                        kind = msg.get("type")
                        if kind == "audio":
                            b64 = (msg.get("data") or {}).get("audio") or ""
                            if b64:
                                pcm = base64.b64decode(b64)
                                if pcm and not self._is_cancelled(gen):
                                    yielded_any = True
                                    yield pcm
                        elif _is_first_complete(msg):
                            # Undocumented Gnani quirk: wait for the second `complete`.
                            saw_first_complete = True
                            continue
                        elif _is_second_complete(msg):
                            in_flight = False
                            self._last_activity_at = self._clock()
                            if not units_recorded and self._ledger is not None:
                                units_recorded = True
                                await self._ledger.record(
                                    "gnani-tts", requests=0, units=len(cleaned)
                                )
                            return
                        elif kind == "error":
                            in_flight = False
                            self._last_activity_at = self._clock()
                            err_msg = str(msg.get("message") or "Gnani TTS error")
                            if attempt == 0 and not yielded_any:
                                logger.warning(
                                    "Gnani TTS error on first attempt; retrying after %.2fs",
                                    retry_delay_s,
                                )
                                retry_requested = True
                                break
                            raise TtsError(err_msg)

                    if retry_requested:
                        if retry_delay_s > 0:
                            await self._sleep(retry_delay_s)
                        if self._is_cancelled(gen):
                            return
                        continue
                    return
            except TtsError:
                raise
            except (asyncio.CancelledError, GeneratorExit):
                if in_flight:
                    await self._drop_socket()
                raise
            except Exception as exc:
                await self._drop_socket()
                raise TtsError(f"Gnani TTS transport error ({type(exc).__name__})") from exc
            finally:
                if in_flight:
                    await self._drop_socket()
                if sent_any and not units_recorded and self._ledger is not None:
                    units_recorded = True
                    with contextlib.suppress(BaseException):
                        await self._ledger.record("gnani-tts", requests=0, units=len(cleaned))
                if self._active_gen == gen:
                    self._active_gen = None
                    self._active_cancel_event = None

    async def _recv_or_cancel(
        self, ws: Any, cancel_event: asyncio.Event, timeout_s: float
    ) -> str | None:
        if cancel_event.is_set():
            return None
        recv_task = asyncio.create_task(ws.recv())
        cancel_task = asyncio.create_task(cancel_event.wait())
        try:
            done, pending = await asyncio.wait(
                {recv_task, cancel_task},
                timeout=timeout_s,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
            if not done:
                raise TimeoutError("Gnani TTS recv timed out")
            if recv_task in done:
                return str(recv_task.result())
            return None
        except BaseException:
            for t in (recv_task, cancel_task):
                if not t.done():
                    t.cancel()
            await asyncio.gather(recv_task, cancel_task, return_exceptions=True)
            raise

    async def _drain_until_second_complete(self, ws: Any) -> bool:
        """Drain remaining frames of a cancelled request within ~2 s; drop socket on timeout."""
        try:
            async with asyncio.timeout(self._cancel_drain_timeout_s):
                while True:
                    raw = await ws.recv()
                    msg = json.loads(raw) if isinstance(raw, str) else {}
                    if _is_second_complete(msg):
                        self._last_activity_at = self._clock()
                        return True
                    if msg.get("type") == "error":
                        self._last_activity_at = self._clock()
                        return True
        except Exception:  # noqa: BLE001
            await self._drop_socket()
            return False

    async def close(self) -> None:
        """Close the TTS socket and release its pacer socket lease."""
        self._closed = True
        if self._active_cancel_event is not None:
            self._active_cancel_event.set()
        await self._drop_socket()
