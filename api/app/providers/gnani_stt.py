"""Gnani Realtime STT (Prisma v3.0) WebSocket link with 32 ms monotonic-deadline pacing."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import ssl
import time
from collections import deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

import websockets
from websockets.exceptions import ConnectionClosed, InvalidStatus

from app.config import Settings
from app.core.ports import QuotaLedger
from app.core.protocol import UPLINK_FRAME_BYTES, UPLINK_FRAME_SECONDS
from app.providers.pacing import GnaniPacer, SocketLease

logger = logging.getLogger(__name__)

GNANI_STT_URL = "wss://api.vachana.ai/stt/v3/stream"
STT_MODEL = "prisma-v3.0"
STT_LANGUAGE = "en-IN"
STT_FORMAT = "transcribe"
STT_IDLE_TIMEOUT_SEC = 900
STT_MAX_SPEECH_S = 30
JITTER_BUFFER_FRAMES = 2
MAX_QUEUE_FRAMES = 100
MAX_KEYTERMS = 40
MAX_KEYTERM_LEN = 60
MAX_TOPIC_LEN = 200
MAX_PREVIOUS_TEXT_LEN = 300
DEFAULT_SILENCE_PEAK_THRESHOLD = 250
HANDSHAKE_TIMEOUT_S = 10.0
SEEN_SEGMENTS_MAX = 1000

ClockFn = Callable[[], float]
SleepFn = Callable[[float], Awaitable[None]]
WsConnectFn = Callable[..., Awaitable[Any]]


@dataclass(frozen=True, slots=True)
class SttSpeechStart:
    utterance_id: str | None
    at_monotonic: float


@dataclass(frozen=True, slots=True)
class SttTranscript:
    text: str
    segment_id: str
    audio_duration_ms: float | None
    latency_ms: float | None
    utterance_id: str | None
    at_monotonic: float


@dataclass(frozen=True, slots=True)
class SttError:
    message: str
    recoverable: bool = True


@dataclass(frozen=True, slots=True)
class SttClosed:
    code: int | None
    reason: str
    will_reconnect: bool


SttEvent = SttSpeechStart | SttTranscript | SttError | SttClosed


def sanitize_text_header(value: str | None, *, max_len: int) -> str:
    """Keep printable ASCII only, collapse whitespace/newlines, and cap length."""
    if not value:
        return ""
    ascii_chars: list[str] = []
    for ch in value:
        code = ord(ch)
        if ch in "\r\n\t":
            ascii_chars.append(" ")
        elif 32 <= code < 127:
            ascii_chars.append(ch)
    cleaned = " ".join("".join(ascii_chars).split())
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned


def sanitize_keyterms(
    terms: Sequence[str] | None,
    *,
    max_items: int = MAX_KEYTERMS,
    max_item_len: int = MAX_KEYTERM_LEN,
) -> list[str]:
    """Sanitize keyterms for Gnani upgrade headers: ASCII only, no newlines, deduplicated, <=40."""
    if not terms:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in terms:
        cleaned = sanitize_text_header(raw, max_len=max_item_len)
        if not cleaned or cleaned in seen:
            continue
        seen.add(cleaned)
        result.append(cleaned)
        if len(result) >= max_items:
            break
    return result


def is_silence_frame(frame: bytes, threshold: int = DEFAULT_SILENCE_PEAK_THRESHOLD) -> bool:
    """Pure-Python strided peak check on PCM16 LE mono frames (audioop was removed in 3.13)."""
    even_len = len(frame) - (len(frame) % 2)
    if even_len <= 0:
        return True
    samples = memoryview(frame)[:even_len].cast("h")[::8]
    neg_threshold = -threshold
    return all(not (sample >= threshold or sample <= neg_threshold) for sample in samples)


def _extract_close_code(exc: BaseException) -> int | None:
    if isinstance(exc, ConnectionClosed):
        if exc.rcvd is not None:
            return exc.rcvd.code
        if exc.sent is not None:
            return exc.sent.code
    return None


def _is_non_recoverable(exc: BaseException) -> bool:
    if isinstance(exc, InvalidStatus):
        status = getattr(getattr(exc, "response", None), "status_code", None)
        if status in (401, 403):
            return True
    code = _extract_close_code(exc)
    return code == 1008


class GnaniSttLink:
    """Manages one Gnani Realtime STT WebSocket with 32 ms paced uplink and auto-reconnect."""

    def __init__(
        self,
        *,
        settings: Settings,
        pacer: GnaniPacer,
        on_event: Callable[[SttEvent], None],
        keyterms: Sequence[str] | None = None,
        topic: str | None = None,
        previous_text: str | None = None,
        ledger: QuotaLedger | None = None,
        ws_connect: WsConnectFn | None = None,
        clock: ClockFn = time.monotonic,
        sleep: SleepFn = asyncio.sleep,
        silence_peak_threshold: int = DEFAULT_SILENCE_PEAK_THRESHOLD,
    ) -> None:
        self._settings = settings
        self._pacer = pacer
        self._on_event = on_event
        self._keyterms = sanitize_keyterms(keyterms)
        self._topic = sanitize_text_header(topic, max_len=MAX_TOPIC_LEN)
        self._previous_text = sanitize_text_header(previous_text, max_len=MAX_PREVIOUS_TEXT_LEN)
        self._ledger = ledger
        self._ws_connect: WsConnectFn = ws_connect or websockets.connect
        self._clock = clock
        self._sleep = sleep
        self._silence_threshold = silence_peak_threshold
        self._ssl_ctx = ssl.create_default_context()

        self._ws: Any = None
        self._lease: SocketLease | None = None
        self._queue: deque[bytes] = deque()
        self._has_work = asyncio.Event()
        self._ws_ready = asyncio.Event()
        self._commit_waiters: list[asyncio.Future[None]] = []
        # Frames queued before the latest commit() that must leave the queue before it is sent.
        self._frames_before_commit = 0
        self._seen_segment_ids: set[str] = set()
        self._seen_segment_order: deque[str] = deque()
        self._recent_transcripts: deque[str] = deque(maxlen=12)

        self._closed = False
        self._started = False
        self._frames_sent = 0
        self._sender_task: asyncio.Task[None] | None = None
        self._reader_task: asyncio.Task[None] | None = None

    def _build_headers(self, *, include_previous_text: bool) -> dict[str, str]:
        headers: dict[str, str] = {
            "x-api-key-id": self._settings.gnani_api_key.get_secret_value().strip(),
            "model": STT_MODEL,
            "language_code": STT_LANGUAGE,
            "x-sample-rate": "16000",
            "format": STT_FORMAT,
            "x-min-silence-ms": str(self._settings.stt_min_silence_ms),
            "x-vad-threshold": str(self._settings.stt_vad_threshold),
            "x-idle-timeout-sec": str(STT_IDLE_TIMEOUT_SEC),
            "x-max-speech-s": str(STT_MAX_SPEECH_S),
        }
        if self._keyterms:
            headers["keyterms"] = json.dumps(self._keyterms, ensure_ascii=True)
        if self._topic:
            headers["topic"] = self._topic
        if include_previous_text:
            prev = self._current_previous_text()
            if prev:
                headers["previous_text"] = prev
        return headers

    def _current_previous_text(self) -> str:
        if self._recent_transcripts:
            joined = " ".join(self._recent_transcripts)
            if len(joined) > MAX_PREVIOUS_TEXT_LEN:
                joined = joined[-MAX_PREVIOUS_TEXT_LEN:]
            return sanitize_text_header(joined, max_len=MAX_PREVIOUS_TEXT_LEN)
        return self._previous_text

    async def start(self) -> None:
        """Open the initial Gnani STT WebSocket and start background reader/sender tasks."""
        if self._started:
            return
        self._started = True
        self._closed = False
        await self._open_socket(include_previous_text=bool(self._previous_text))
        self._sender_task = asyncio.create_task(self._sender_loop(), name="gnani-stt-sender")
        self._reader_task = asyncio.create_task(self._reader_loop(), name="gnani-stt-reader")

    async def _open_socket(self, *, include_previous_text: bool) -> None:
        if self._ledger is not None:
            ok = await self._ledger.try_reserve("gnani-stt", requests=1)
            if not ok:
                raise RuntimeError("gnani-stt daily quota exceeded")
        await self._pacer.wait_request_slot()
        lease = self._pacer.acquire_socket()
        headers = self._build_headers(include_previous_text=include_previous_text)
        ws: Any = None
        try:
            ws = await self._ws_connect(
                GNANI_STT_URL,
                additional_headers=headers,
                ssl=self._ssl_ctx,
                compression=None,
            )
            async with asyncio.timeout(HANDSHAKE_TIMEOUT_S):
                first_raw = await ws.recv()
            first = json.loads(first_raw) if isinstance(first_raw, str) else {}
            if first.get("type") != "connected":
                err_msg = str(first.get("message") or f"unexpected handshake message: {first}")
                raise RuntimeError(f"Gnani STT handshake failed: {err_msg}")
        except BaseException:
            if ws is not None:
                with contextlib.suppress(Exception):
                    await ws.close()
            lease.release()
            raise

        self._ws = ws
        self._lease = lease
        self._ws_ready.set()
        self._has_work.set()

    async def _drop_socket(self) -> None:
        self._ws_ready.clear()
        ws = self._ws
        lease = self._lease
        self._ws = None
        self._lease = None
        if ws is not None:
            with contextlib.suppress(Exception):
                await ws.close()
        if lease is not None:
            lease.release()

    def push_audio(self, frame: bytes) -> None:
        """Enqueue raw 16 kHz PCM16 audio; normalized into exact 1,024-byte frames."""
        if self._closed or not frame:
            return
        if len(frame) == UPLINK_FRAME_BYTES:
            chunks = (frame,)
        elif len(frame) < UPLINK_FRAME_BYTES:
            chunks = (frame.ljust(UPLINK_FRAME_BYTES, b"\x00"),)
        else:
            chunks = tuple(
                frame[i : i + UPLINK_FRAME_BYTES].ljust(UPLINK_FRAME_BYTES, b"\x00")
                for i in range(0, len(frame), UPLINK_FRAME_BYTES)
            )
        for chunk in chunks:
            if len(self._queue) >= MAX_QUEUE_FRAMES:
                self._drop_one_for_capacity()
            self._queue.append(chunk)
        self._has_work.set()

    def _drop_one_for_capacity(self) -> None:
        for idx, queued in enumerate(self._queue):
            if is_silence_frame(queued, self._silence_threshold):
                del self._queue[idx]
                if idx < self._frames_before_commit:
                    self._frames_before_commit -= 1
                return
        if self._queue:
            self._queue.popleft()
            self._front_frame_removed()

    def _front_frame_removed(self) -> None:
        if self._frames_before_commit > 0:
            self._frames_before_commit -= 1

    async def commit(self) -> None:
        """Send the frames queued so far at 32 ms cadence, then Gnani {"type": "commit"}.

        Frames pushed after this call (the browser keeps streaming) go after the commit.
        """
        if self._closed:
            return
        loop = asyncio.get_running_loop()
        waiter: asyncio.Future[None] = loop.create_future()
        self._commit_waiters.append(waiter)
        self._frames_before_commit = len(self._queue)
        self._has_work.set()
        await waiter

    async def _send_commit(self, ws: Any) -> None:
        try:
            await ws.send(json.dumps({"type": "commit"}))
        except Exception as exc:  # noqa: BLE001
            logger.warning("STT commit send failed (%s)", type(exc).__name__)
        self._resolve_commit_waiters()

    def _resolve_commit_waiters(self) -> None:
        while self._commit_waiters:
            fut = self._commit_waiters.pop(0)
            if not fut.done():
                fut.set_result(None)

    async def _sender_loop(self) -> None:
        next_send: float | None = None
        last_sent_at: float | None = None
        try:
            while not self._closed:
                if self._ws is None:
                    next_send = None
                    await self._ws_ready.wait()
                    continue

                if self._commit_waiters and min(self._frames_before_commit, len(self._queue)) <= 0:
                    self._frames_before_commit = 0
                    await self._send_commit(self._ws)
                    continue

                if not self._queue:
                    next_send = None
                    self._has_work.clear()
                    if not self._queue and not self._commit_waiters and not self._closed:
                        await self._has_work.wait()
                    continue

                # 2-frame jitter buffer when starting from idle (bypassed on commit).
                if (
                    next_send is None
                    and not self._commit_waiters
                    and len(self._queue) < JITTER_BUFFER_FRAMES
                ):
                    self._has_work.clear()
                    if (
                        len(self._queue) < JITTER_BUFFER_FRAMES
                        and not self._commit_waiters
                        and not self._closed
                    ):
                        await self._has_work.wait()
                    continue

                now = self._clock()
                if next_send is None:
                    if last_sent_at is not None:
                        next_send = max(now, last_sent_at + UPLINK_FRAME_SECONDS)
                    else:
                        next_send = now

                wait_s = next_send - now
                if wait_s > 0:
                    await self._sleep(wait_s)
                    now = self._clock()

                # Stall recovery: drop leading silence frames only; never burst speech.
                if now - next_send > UPLINK_FRAME_SECONDS:
                    while len(self._queue) > 1 and is_silence_frame(
                        self._queue[0], self._silence_threshold
                    ):
                        self._queue.popleft()
                        self._front_frame_removed()
                    next_send = now

                if not self._queue:
                    continue
                if self._commit_waiters and self._frames_before_commit <= 0:
                    # Frames ahead of the commit were dropped while we slept; commit first.
                    continue
                ws = self._ws
                if ws is None:
                    next_send = None
                    continue

                frame = self._queue.popleft()
                self._front_frame_removed()
                send_started = self._clock()
                try:
                    await ws.send(frame)
                except Exception as exc:  # noqa: BLE001
                    # Keep speech frame at the front if socket died mid-send.
                    if not is_silence_frame(frame, self._silence_threshold):
                        self._queue.appendleft(frame)
                        if self._commit_waiters:
                            self._frames_before_commit += 1
                    logger.warning("STT frame send failed (%s)", type(exc).__name__)
                    self._ws_ready.clear()
                    next_send = None
                    await self._sleep(0.05)
                    continue

                last_sent_at = send_started
                self._frames_sent += 1
                next_send = next_send + UPLINK_FRAME_SECONDS
        except asyncio.CancelledError:
            self._resolve_commit_waiters()
            raise

    async def _reader_loop(self) -> None:
        backoff_s = 0.5
        try:
            while not self._closed:
                ws = self._ws
                if ws is None:
                    break
                close_code: int | None = None
                close_reason = "eof"
                fatal = False
                try:
                    async for raw in ws:
                        if not isinstance(raw, str):
                            continue
                        self._handle_message(raw)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    close_code = _extract_close_code(exc)
                    close_reason = type(exc).__name__
                    fatal = _is_non_recoverable(exc)
                    logger.info(
                        "STT socket closed (code=%s, reason=%s)",
                        close_code,
                        close_reason,
                    )

                await self._drop_socket()
                will_reconnect = not self._closed and not fatal
                self._on_event(
                    SttClosed(
                        code=close_code,
                        reason=close_reason,
                        will_reconnect=will_reconnect,
                    )
                )
                if not will_reconnect:
                    break

                # Reconnect via pacer with bounded exponential backoff.
                while not self._closed:
                    try:
                        await self._open_socket(include_previous_text=True)
                        backoff_s = 0.5
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        if _is_non_recoverable(exc):
                            self._on_event(SttError(message=str(exc), recoverable=False))
                            return
                        logger.warning("STT reconnect failed (%s); retrying", type(exc).__name__)
                        await self._sleep(backoff_s)
                        backoff_s = min(backoff_s * 2.0, 5.0)
        except asyncio.CancelledError:
            raise

    def _handle_message(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            return
        kind = msg.get("type")
        if kind == "speech_start":
            self._on_event(
                SttSpeechStart(
                    utterance_id=msg.get("utterance_id"),
                    at_monotonic=self._clock(),
                )
            )
        elif kind == "transcript":
            segment_id = str(msg.get("segment_id") or "")
            if segment_id:
                if segment_id in self._seen_segment_ids:
                    return
                self._seen_segment_ids.add(segment_id)
                self._seen_segment_order.append(segment_id)
                while len(self._seen_segment_order) > SEEN_SEGMENTS_MAX:
                    oldest = self._seen_segment_order.popleft()
                    self._seen_segment_ids.discard(oldest)
            text = str(msg.get("text") or "").strip()
            if text:
                self._recent_transcripts.append(text)
            audio_ms = msg.get("audio_duration_ms")
            latency = msg.get("latency")
            self._on_event(
                SttTranscript(
                    text=text,
                    segment_id=segment_id,
                    audio_duration_ms=float(audio_ms) if audio_ms is not None else None,
                    latency_ms=float(latency) if latency is not None else None,
                    utterance_id=msg.get("utterance_id"),
                    at_monotonic=self._clock(),
                )
            )
        elif kind == "error":
            self._on_event(
                SttError(
                    message=str(msg.get("message") or "STT error"),
                    recoverable=True,
                )
            )
        # Intentionally ignore `processing` (never observed on Prisma v3.0) and `connected`.

    async def close(self) -> None:
        """Stop reader/sender tasks, close socket, release socket lease, record STT usage."""
        if self._closed:
            return
        self._closed = True
        self._has_work.set()
        self._ws_ready.set()
        self._resolve_commit_waiters()

        tasks = [t for t in (self._sender_task, self._reader_task) if t is not None]
        self._sender_task = None
        self._reader_task = None
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

        await self._drop_socket()

        if self._ledger is not None and self._frames_sent > 0:
            seconds = max(1, int(round(self._frames_sent * UPLINK_FRAME_SECONDS)))
            try:
                await self._ledger.record("gnani-stt", units=seconds)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to record gnani-stt usage (%s)", type(exc).__name__)
