"""Single-consumer SessionRuntime actor for Gyan live voice interviews (M14, M6, M7, M5, M11)."""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import logging
import math
import re
import time
import traceback
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from app.config import Settings
from app.core.ports import Journal, LlmRouter, LlmUnavailable, StaleEpochError
from app.core.protocol import (
    CLOSE_SUPERSEDED,
    DONE_SPEAKING_TIMEOUT_S,
    DOWNLINK_SAMPLE_RATE,
    TEXT_ANSWER_MAX_CHARS,
    downlink_header,
)
from app.core.types import Cursor, Decision, EchoMode, SessionSnapshot, TurnRecord
from app.interview import live as default_conductor
from app.providers.gnani_stt import (
    SttClosed,
    SttError,
    SttEvent,
    SttSpeechStart,
    SttTranscript,
)
from app.runtime.events import (
    GEN_SCOPED_EVENTS,
    BargeInConfirmTimerEvent,
    ClientDisconnectedEvent,
    ClientDoneSpeakingEvent,
    ClientEndEvent,
    ClientInterruptEvent,
    ClientMetricsEvent,
    ClientPlaybackEvent,
    ClientTextAnswerEvent,
    ClientVadEvent,
    ClockTickEvent,
    DoneSpeakingTimeoutEvent,
    LlmDeltaEvent,
    LlmDoneEvent,
    LlmErrorEvent,
    PersistDoneEvent,
    PersistFailedEvent,
    PlaybackFallbackTimerEvent,
    RuntimeEvent,
    SessionStartEvent,
    StaleEpochDetectedEvent,
    SttClosedEvent,
    SttErrorEvent,
    SttSpeechStartEvent,
    SttTranscriptEvent,
    TtsAllDoneEvent,
    TtsChunkEvent,
    TtsClauseDoneEvent,
    TtsErrorEvent,
    TurnGateFiredEvent,
)

logger = logging.getLogger(__name__)

ClockFn = Callable[[], float]
SleepFn = Callable[[float], Awaitable[None]]

BACKCHANNEL_POST_PLAYBACK_WINDOW_S = 1.5
PLAYBACK_FALLBACK_PAD_S = 3.0
CLOCK_TICK_INTERVAL_S = 1.0
TIME_WARNING_BEFORE_END_S = 120.0
HARD_STOP_AFTER_LIMIT_S = 60.0
ECHO_CONTAINMENT_THRESHOLD = 0.80
TYPED_ANSWER_MAX_CHARS = 4 * TEXT_ANSWER_MAX_CHARS

_TOKEN_RE = re.compile(r"[a-z0-9']+")
_WRAP_ROLE_QUESTION = (
    "Thanks for sharing that. Before we wrap up, do you have one quick question about the role?"
)

ServerState = Literal[
    "greeting", "listening", "user_speaking", "thinking", "speaking", "paused", "ending"
]
ReplyKind = Literal[
    "greeting",
    "opening",
    "resume",
    "llm",
    "forced_next",
    "forced_wrap",
    "repeat",
    "silence_nudge",
    "blocked",
    "closing",
]


class SttPort(Protocol):
    async def commit(self) -> None: ...
    async def close(self) -> None: ...


class TtsPort(Protocol):
    def synthesize(self, gen: int, text: str) -> AsyncIterator[bytes]: ...
    def cancel(self, gen: int) -> None: ...
    async def close(self) -> None: ...


class ReportJobsPort(Protocol):
    def enqueue(self, session_id: str) -> Any: ...


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def _finite_or_none(value: Any) -> float | None:
    # json.loads yields inf/NaN for 1e999/NaN, which Postgres JSONB rejects.
    if value is None:
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def compute_spoken_text(clauses: Sequence[tuple[str, float]], played_ms: int) -> str:
    """Compute spoken_text from played_ms: full prior clauses + partial words of active clause."""
    if played_ms <= 0 or not clauses:
        return ""
    remaining = float(played_ms)
    parts: list[str] = []
    for raw_text, audio_ms in clauses:
        text = raw_text.strip()
        if not text:
            continue
        if audio_ms <= 0:
            continue
        if remaining >= audio_ms:
            parts.append(text)
            remaining -= audio_ms
            continue
        words = text.split()
        if not words:
            break
        fraction = remaining / audio_ms
        word_count = round(len(words) * fraction)
        if word_count == 0 and remaining >= 80.0:
            word_count = 1
        word_count = max(0, min(len(words), word_count))
        if word_count > 0:
            parts.append(" ".join(words[:word_count]))
        break
    return " ".join(parts).strip()


def check_speakers_echo(
    transcript: str,
    played_texts: Sequence[str],
    *,
    overlap_threshold: float,
    containment_threshold: float = ECHO_CONTAINMENT_THRESHOLD,
) -> tuple[bool, float, float]:
    """Speakers echo guard: drop only if >=80% tokens in played text and overlap >= threshold."""
    t_tokens = _tokenize(transcript)
    if not t_tokens or not played_texts:
        return False, 0.0, 0.0
    utterance_sets: list[set[str]] = []
    all_played: set[str] = set()
    for text in played_texts:
        toks = _tokenize(text)
        if toks:
            s = set(toks)
            utterance_sets.append(s)
            all_played.update(s)
    if not all_played:
        return False, 0.0, 0.0

    contained = sum(1 for tok in t_tokens if tok in all_played) / len(t_tokens)
    t_set = set(t_tokens)
    candidates = [*utterance_sets, all_played]
    overlap = max(len(t_set & u) / len(t_set | u) for u in candidates)
    return (contained >= containment_threshold and overlap >= overlap_threshold), contained, overlap


@dataclass
class _OpenCandidateTurn:
    seq: int
    topic_id: str | None
    segments: list[str] = field(default_factory=list)
    segment_ids: list[str] = field(default_factory=list)
    audio_ms: float = 0.0
    started_at_s: float = 0.0
    last_transcript_at_s: float = 0.0
    last_decode_latency_ms: float | None = None
    response_delay_ms: float | None = None

    @property
    def text(self) -> str:
        return " ".join(s for s in self.segments if s).strip()


@dataclass
class _ActiveReply:
    gen: int
    interviewer_seq: int
    kind: ReplyKind
    decision: Decision
    topic_id: str | None
    is_opening: bool
    gate_cleared: bool
    persist_done: bool
    # Set by the save task itself, before its "done" event reaches the actor queue.
    persist_ok: bool = False
    speculative: bool = False
    candidate_turn: TurnRecord | None = None
    action_allowed: frozenset[str] = field(default_factory=frozenset)
    tag_parser: Any = None
    chunker: Any = None
    parsed_tag: Any = None
    provider: str = "cached"
    clause_texts: list[str] = field(default_factory=list)
    clause_audio_ms: list[float] = field(default_factory=list)
    held_chunks: list[tuple[int, bytes]] = field(default_factory=list)
    chunk_seq: int = 0
    audio_sent_bytes: int = 0
    first_audio_sent_at: float | None = None
    playback_started_at: float | None = None
    tts_all_done: bool = False
    llm_done: bool = False
    cursor_applied: bool = False
    pre_dispatch_cursor: Cursor | None = None
    pending_playback_done_ms: int | None = None
    turn_saved_sent: bool = False
    metrics_sent: bool = False
    latency_spans: dict[str, float | int | str | None] = field(default_factory=dict)
    end_reason_after: str | None = None
    tts_clause_queue: asyncio.Queue[tuple[int, str] | None] = field(default_factory=asyncio.Queue)
    llm_task: asyncio.Task[None] | None = None
    tts_task: asyncio.Task[None] | None = None
    persist_task: asyncio.Task[None] | None = None
    playback_fallback_task: asyncio.Task[None] | None = None
    eos_at: float | None = None
    transcript_at: float | None = None
    llm_start_at: float | None = None
    llm_first_token_at: float | None = None
    llm_first_clause_at: float | None = None
    tts_start_at: float | None = None
    tts_first_audio_at: float | None = None

    @property
    def full_text(self) -> str:
        return " ".join(c for c in self.clause_texts if c).strip()


class SessionRuntime:
    """One actor per live interview session: single consumer task over one asyncio.Queue."""

    def __init__(
        self,
        *,
        snapshot: SessionSnapshot,
        settings: Settings,
        mode: Literal["start", "resume"],
        echo_mode: EchoMode,
        client_send_json: Callable[[dict[str, Any]], Awaitable[None]],
        client_send_bytes: Callable[[bytes], Awaitable[None]],
        client_close: Callable[[int, str], Awaitable[None]],
        stt: SttPort | None,
        tts: TtsPort,
        llm: LlmRouter,
        journal: Journal,
        report_jobs: ReportJobsPort,
        conductor: Any = None,
        clock: ClockFn = time.monotonic,
        sleep: SleepFn = asyncio.sleep,
    ) -> None:
        self._snapshot = snapshot.model_copy(deep=True)
        self._session_id = snapshot.id
        self._epoch = snapshot.epoch
        self._plan = self._snapshot.plan
        self._cursor: Cursor = self._snapshot.cursor.model_copy(deep=True)
        self._turns: list[TurnRecord] = [t.model_copy(deep=True) for t in self._snapshot.turns]
        self._limit_s = min(snapshot.limit_s, settings.max_session_minutes * 60)
        self._settings = settings
        self._mode = mode
        self._echo_mode = echo_mode

        self._send_json = client_send_json
        self._send_bytes = client_send_bytes
        self._close_client = client_close
        self._stt = stt
        self._tts = tts
        self._llm = llm
        self._journal = journal
        self._report_jobs = report_jobs
        self._conductor = conductor if conductor is not None else default_conductor
        self._clock = clock
        self._sleep = sleep

        self._queue: asyncio.Queue[RuntimeEvent] = asyncio.Queue()
        self._consumer_task: asyncio.Task[None] | None = None
        self._clock_task: asyncio.Task[None] | None = None
        self._done = asyncio.Event()

        self._state: ServerState = "greeting"
        self._gen_counter = 0
        self._active_gen: int | None = None
        self._active_reply: _ActiveReply | None = None
        self._seq_counter = max((t.seq for t in self._turns), default=0)

        self._active_elapsed_s = float(self._cursor.active_elapsed_s)
        self._last_clock_tick_s: float | None = None
        self._time_warning_sent = False
        self._ending = False
        self._pending_end_reason: str | None = None
        self._ended = False
        self._stopped = False

        # Candidate turn assembly & end-of-turn timers
        self._open_turn: _OpenCandidateTurn | None = None
        self._seen_segment_ids: set[str] = {
            sid for t in self._turns for sid in (t.segment_ids or []) if sid
        }
        self._gate_token = 0
        self._gate_timer_task: asyncio.Task[None] | None = None
        self._done_pending = False
        self._commit_token = 0
        self._done_timeout_task: asyncio.Task[None] | None = None

        # VAD, barge-in, echo guard, silence ladder
        self._client_vad_speaking = False
        # Gnani utterances started but not yet transcribed (key -> start time). Utterances can
        # overlap, and Gnani may drop one without a transcript, so each entry expires on its own
        # and all are forgotten when the STT link drops.
        self._stt_open_utterances: dict[str, float] = {}
        self._stt_closed_utterances: deque[str] = deque(maxlen=32)
        self._stt_unnamed_utterances = 0
        # Last TTS attempt failed: don't spend LLM quota on speculative replies until TTS works.
        self._tts_failing = False
        # Counted per interview (saved in the cursor), so reconnecting does not reset it.
        self._llm_calls = self._cursor.llm_calls
        self._llm_calls_max = (
            settings.live_llm_calls_max_sample
            if self._plan.source == "sample"
            else settings.live_llm_calls_max
        )
        # Speculative calls stop a quarter short of the cap, so finished answers still get replies.
        self._llm_speculation_max = self._llm_calls_max - max(1, self._llm_calls_max // 4)
        self._last_vad_eos_at: float | None = None
        self._vad_token = 0
        self._barge_in_timer_task: asyncio.Task[None] | None = None
        self._barge_in_vad_sustained = False
        self._barge_in_speech_start = False
        self._recent_played: list[tuple[float, str]] = []
        self._last_playback_ended_at: float | None = None
        self._silent_since: float | None = None
        self._already_nudged: set[int] = set()
        self._client_metrics_by_seq: dict[int, dict[str, float]] = {}
        self._pending_persist_tasks: set[asyncio.Task[None]] = set()
        self._background_tasks: set[asyncio.Task[None]] = set()

    @property
    def state(self) -> ServerState:
        return self._state

    @property
    def epoch(self) -> int:
        return self._epoch

    @property
    def spent(self) -> tuple[int, float]:
        """Live LLM calls started and active seconds used, including any not saved yet."""
        return self._llm_calls, self._active_elapsed_s

    @property
    def active_gen(self) -> int | None:
        return self._active_gen

    def attach_stt(self, stt: SttPort) -> None:
        self._stt = stt

    def _next_gen(self) -> int:
        self._gen_counter += 1
        return self._gen_counter

    def _next_seq(self) -> int:
        self._seq_counter += 1
        return self._seq_counter

    def start(self) -> None:
        """Start the single actor consumer task and active-clock timer."""
        if self._consumer_task is not None:
            return
        self._last_clock_tick_s = self._clock()
        self._consumer_task = asyncio.create_task(
            self._consume_loop(), name=f"session-actor-{self._session_id}"
        )
        self._clock_task = asyncio.create_task(
            self._clock_loop(), name=f"session-clock-{self._session_id}"
        )
        self.enqueue(SessionStartEvent(epoch=self._epoch))

    def enqueue(self, event: RuntimeEvent) -> None:
        if not self._stopped:
            self._queue.put_nowait(event)

    def handle_stt_event(self, event: SttEvent) -> None:
        """Adapter callback from GnaniSttLink: converts and enqueues onto actor queue."""
        if isinstance(event, SttSpeechStart):
            self.enqueue(
                SttSpeechStartEvent(
                    epoch=self._epoch,
                    utterance_id=event.utterance_id,
                    at_s=event.at_monotonic,
                )
            )
        elif isinstance(event, SttTranscript):
            self.enqueue(
                SttTranscriptEvent(
                    epoch=self._epoch,
                    text=event.text,
                    segment_id=event.segment_id,
                    audio_duration_ms=event.audio_duration_ms,
                    latency_ms=event.latency_ms,
                    at_s=event.at_monotonic,
                    utterance_id=event.utterance_id,
                )
            )
        elif isinstance(event, SttError):
            self.enqueue(
                SttErrorEvent(
                    epoch=self._epoch,
                    message=event.message,
                    recoverable=event.recoverable,
                )
            )
        elif isinstance(event, SttClosed):
            self.enqueue(
                SttClosedEvent(
                    epoch=self._epoch,
                    code=event.code,
                    reason=event.reason,
                    will_reconnect=event.will_reconnect,
                )
            )

    def handle_client_message(self, data: dict[str, Any]) -> None:
        """Adapter called by browser WS reader: parses client JSON into typed actor events."""
        try:
            self._parse_client_message(data)
        except (TypeError, ValueError, OverflowError):
            logger.info("Ignoring malformed client message (t=%r)", data.get("t"))

    def _parse_client_message(self, data: dict[str, Any]) -> None:
        kind = data.get("t")
        if kind == "vad":
            self.enqueue(
                ClientVadEvent(
                    epoch=self._epoch,
                    speaking=bool(data.get("speaking")),
                    at_ms=_finite_or_none(data.get("at_ms")) or 0.0,
                )
            )
        elif kind == "playback":
            ev = data.get("event")
            if ev in ("started", "done"):
                self.enqueue(
                    ClientPlaybackEvent(
                        epoch=self._epoch,
                        gen=int(data.get("gen") or 0),
                        event=ev,
                        played_ms=max(0, int(data.get("played_ms") or 0)),
                    )
                )
        elif kind == "interrupt":
            self.enqueue(
                ClientInterruptEvent(
                    epoch=self._epoch,
                    gen=int(data.get("gen") or 0),
                    played_ms=max(0, int(data.get("played_ms") or 0)),
                )
            )
        elif kind == "done_speaking":
            self.enqueue(ClientDoneSpeakingEvent(epoch=self._epoch))
        elif kind == "text_answer":
            raw = str(data.get("text") or "").strip()
            if raw:
                self.enqueue(
                    ClientTextAnswerEvent(
                        epoch=self._epoch,
                        text=raw[:TEXT_ANSWER_MAX_CHARS],
                    )
                )
        elif kind == "end":
            self.enqueue(ClientEndEvent(epoch=self._epoch))
        elif kind == "client_metrics":
            ear = data.get("ear_to_ear_ms")
            stop = data.get("stop_ms")
            self.enqueue(
                ClientMetricsEvent(
                    epoch=self._epoch,
                    seq=int(data.get("seq") or 0),
                    ear_to_ear_ms=_finite_or_none(ear),
                    stop_ms=_finite_or_none(stop),
                )
            )

    async def wait_done(self) -> None:
        await self._done.wait()

    async def stop(self, *, reason: str = "disconnected") -> None:
        """Stop the actor cleanly, pausing active clock and saving cursor if not already ended."""
        if self._stopped:
            await self._done.wait()
            return
        self.enqueue(ClientDisconnectedEvent(epoch=self._epoch, reason=reason))
        if self._consumer_task is not None:
            try:
                # Must exceed the 5 s persist drain in `_finalize_session_end`.
                await asyncio.wait_for(self._done.wait(), timeout=7.0)
            except TimeoutError:
                await self.force_abort()

    async def force_abort(self) -> None:
        """Immediately cancel the actor without waiting on stalled client sends."""
        self._stopped = True
        self._ended = True  # Newer epoch already owns the session status.
        if self._consumer_task is not None and not self._consumer_task.done():
            self._consumer_task.cancel()
            await asyncio.gather(self._consumer_task, return_exceptions=True)
        await self._cleanup_tasks()
        self._done.set()

    async def _clock_loop(self) -> None:
        try:
            while not self._stopped and not self._ended:
                await self._sleep(CLOCK_TICK_INTERVAL_S)
                if not self._stopped and not self._ended:
                    self.enqueue(ClockTickEvent(epoch=self._epoch))
        except asyncio.CancelledError:
            raise

    async def _consume_loop(self) -> None:
        try:
            while not self._stopped:
                event = await self._queue.get()
                await self._handle_event(event)
                if isinstance(event, ClientDisconnectedEvent):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            # Frames only: exception messages can quote transcript text.
            logger.error(
                "SessionRuntime actor crashed (%s)\n%s",
                type(exc).__name__,
                "".join(traceback.format_tb(exc.__traceback__)),
            )
            try:
                await self._safe_send_json(
                    {
                        "t": "ended",
                        "reason": "error",
                        "report_path": f"/s/{self._session_id}/report",
                    }
                )
                await self._close_client(1011, "server error")
            except Exception:  # noqa: BLE001
                pass
        finally:
            self._stopped = True
            await self._cleanup_tasks()
            self._done.set()

    async def _cleanup_tasks(self) -> None:
        self._cancel_gate_timer()
        self._cancel_done_timeout()
        self._cancel_barge_in_timer()
        if self._clock_task is not None:
            self._clock_task.cancel()
            await asyncio.gather(self._clock_task, return_exceptions=True)
            self._clock_task = None
        if self._active_reply is not None:
            await self._abort_reply_tasks(self._active_reply, cancel_tts_task=True)
            self._active_reply = None
            self._active_gen = None
        if self._background_tasks:
            for t in list(self._background_tasks):
                t.cancel()
            await asyncio.gather(*self._background_tasks, return_exceptions=True)
            self._background_tasks.clear()

    def _spawn_bg(self, coro: Awaitable[Any]) -> None:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    def _spawn_persist(self, coro: Awaitable[Any]) -> None:
        task = asyncio.create_task(coro)  # type: ignore[arg-type]
        self._pending_persist_tasks.add(task)
        task.add_done_callback(self._pending_persist_tasks.discard)

    async def _drain_pending_persists(self, *, timeout_s: float = 5.0) -> None:
        if not self._pending_persist_tasks:
            return
        pending = list(self._pending_persist_tasks)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(
                asyncio.gather(*pending, return_exceptions=True),
                timeout=timeout_s,
            )

    async def _safe_send_json(self, payload: dict[str, Any]) -> None:
        try:
            await self._send_json(payload)
        except Exception as exc:  # noqa: BLE001
            logger.debug("client send_json failed (%s)", type(exc).__name__)

    async def _safe_send_bytes(self, data: bytes) -> None:
        try:
            await self._send_bytes(data)
        except Exception as exc:  # noqa: BLE001
            logger.debug("client send_bytes failed (%s)", type(exc).__name__)

    def _current_topic_payload(self) -> dict[str, Any] | None:
        total = len(self._plan.topics)
        if total == 0:
            return None
        idx = min(max(self._cursor.topic_index, 0), total - 1)
        return {"index": idx, "total": total, "name": self._plan.topics[idx].name}

    def _current_topic_id(self) -> str | None:
        if 0 <= self._cursor.topic_index < len(self._plan.topics):
            return self._plan.topics[self._cursor.topic_index].id
        return None

    def _current_question_kind(self) -> Literal["short", "open"]:
        if 0 <= self._cursor.topic_index < len(self._plan.topics):
            return self._plan.topics[self._cursor.topic_index].question_kind
        return "open"

    async def _set_state(self, new_state: ServerState, *, force: bool = False) -> None:
        if not force and self._state == new_state:
            return
        self._state = new_state
        await self._safe_send_json(
            {
                "t": "state",
                "state": new_state,
                "clock_s": int(self._active_elapsed_s),
                "limit_s": int(self._limit_s),
                "topic": self._current_topic_payload(),
            }
        )

    # ------------------------------------------------------------------ Event Dispatch

    async def _handle_event(self, event: RuntimeEvent) -> None:
        # Single central fencing gate for epoch and generation (M14).
        if event.epoch != self._epoch:
            return
        if isinstance(event, GEN_SCOPED_EVENTS) and event.gen != self._active_gen:
            return

        if isinstance(event, SessionStartEvent):
            await self._on_session_start()
        elif isinstance(event, ClientDisconnectedEvent):
            await self._on_client_disconnected()
        elif isinstance(event, ClientEndEvent):
            await self._begin_end("candidate_ended")
        elif isinstance(event, ClockTickEvent):
            await self._on_clock_tick()
        elif isinstance(event, ClientVadEvent):
            await self._on_client_vad(event)
        elif isinstance(event, SttSpeechStartEvent):
            await self._on_stt_speech_start(event)
        elif isinstance(event, SttTranscriptEvent):
            await self._on_stt_transcript(event)
        elif isinstance(event, SttErrorEvent):
            self._stt_open_utterances.clear()
            self._stt_closed_utterances.clear()
            await self._safe_send_json(
                {"t": "notice", "code": "stt_reconnecting", "message": event.message}
            )
        elif isinstance(event, SttClosedEvent):
            self._stt_open_utterances.clear()
            self._stt_closed_utterances.clear()
            if event.will_reconnect:
                await self._safe_send_json(
                    {
                        "t": "notice",
                        "code": "stt_reconnecting",
                        "message": "Reconnecting speech recognition...",
                    }
                )
            elif not self._ending:
                await self._safe_send_json(
                    {
                        "t": "notice",
                        "code": "typed_mode",
                        "message": self._conductor.CACHED_PHRASES["typed_mode"],
                    }
                )
        elif isinstance(event, ClientDoneSpeakingEvent):
            await self._on_done_speaking()
        elif isinstance(event, DoneSpeakingTimeoutEvent):
            await self._on_done_speaking_timeout(event.commit_token)
        elif isinstance(event, TurnGateFiredEvent):
            await self._on_turn_gate_fired(event.gate_token)
        elif isinstance(event, ClientTextAnswerEvent):
            await self._on_text_answer(event.text)
        elif isinstance(event, ClientInterruptEvent):
            await self._on_interrupt(event.played_ms)
        elif isinstance(event, BargeInConfirmTimerEvent):
            await self._on_barge_in_timer(event.vad_token)
        elif isinstance(event, ClientPlaybackEvent):
            await self._on_client_playback(event)
        elif isinstance(event, PlaybackFallbackTimerEvent):
            if self._active_reply is not None:
                est_ms = int(self._active_reply.audio_sent_bytes / 2 / DOWNLINK_SAMPLE_RATE * 1000)
                await self._on_utterance_finished(
                    self._active_reply, interrupted=False, played_ms=est_ms
                )
        elif isinstance(event, LlmDeltaEvent):
            await self._on_llm_delta(event)
        elif isinstance(event, LlmDoneEvent):
            await self._on_llm_done(event)
        elif isinstance(event, LlmErrorEvent):
            await self._on_llm_error(event)
        elif isinstance(event, TtsChunkEvent):
            await self._on_tts_chunk(event)
        elif isinstance(event, TtsClauseDoneEvent):
            return
        elif isinstance(event, TtsAllDoneEvent):
            await self._on_tts_all_done()
        elif isinstance(event, TtsErrorEvent):
            await self._on_tts_error(event)
        elif isinstance(event, PersistDoneEvent):
            await self._on_persist_done(event)
        elif isinstance(event, PersistFailedEvent):
            await self._on_persist_failed(event)
        elif isinstance(event, StaleEpochDetectedEvent):
            await self._handle_stale_epoch()
        elif isinstance(event, ClientMetricsEvent):
            await self._on_client_metrics(event)

    # ------------------------------------------------------------------ Lifecycle

    async def _on_session_start(self) -> None:
        is_resume = self._mode == "resume" or bool(self._turns) or self._cursor.phase != "greeting"
        await self._safe_send_json(
            {
                "t": "ready",
                "session_id": self._session_id,
                "epoch": self._epoch,
                "resumed": is_resume,
            }
        )
        if self._echo_mode == "speakers":
            await self._safe_send_json(
                {
                    "t": "notice",
                    "code": "headphones_recommended",
                    "message": "Speakers mode active. Press Space to interrupt, or use headphones.",
                }
            )

        if is_resume:
            self._restore_open_candidate_if_any()
            line = self._conductor.resume_line(self._snapshot)
            topic_id = self._current_topic_id()
            should_mark_opening = (
                not self._cursor.last_question_delivered
                and topic_id is not None
                and topic_id not in self._cursor.asked_topic_ids
            )
            await self._set_state("speaking", force=True)
            await self._start_direct_utterance(
                kind="resume",
                decision="resume",
                text=line,
                topic_id=topic_id,
                is_opening=should_mark_opening,
            )
        else:
            await self._set_state("greeting", force=True)
            greeting = self._conductor.greeting_text(self._plan)
            if self._plan.topics:
                first_topic = self._plan.topics[0]
                # Speak greeting + Topic 1 opening as ONE uninterrupted gen=1 utterance (<=2 TTS
                # requests) so speakers-mode mic gating stays continuous with no gap in between.
                await self._start_direct_utterance(
                    kind="greeting",
                    decision="opening",
                    text="",
                    clauses=[greeting, first_topic.opening_question],
                    topic_id=first_topic.id,
                    is_opening=True,
                )
            else:
                await self._start_direct_utterance(
                    kind="greeting",
                    decision="greeting",
                    text=greeting,
                    topic_id=None,
                    is_opening=False,
                )

    def _restore_open_candidate_if_any(self) -> None:
        open_turn = None
        if self._cursor.open_answer_seq is not None:
            for t in reversed(self._turns):
                if t.seq == self._cursor.open_answer_seq and t.role == "candidate":
                    open_turn = t
                    break
        elif (
            self._turns
            and self._turns[-1].role == "candidate"
            and self._turns[-1].delivery_state == "open"
        ):
            open_turn = self._turns[-1]
        if open_turn is not None and open_turn.text.strip():
            self._open_turn = _OpenCandidateTurn(
                seq=open_turn.seq,
                topic_id=open_turn.topic_id,
                segments=[open_turn.text.strip()],
                segment_ids=list(open_turn.segment_ids),
                audio_ms=float(open_turn.audio_ms or 0),
                started_at_s=self._clock(),
                last_transcript_at_s=self._clock(),
            )

    async def _on_client_disconnected(self) -> None:
        if self._ended:
            return
        if self._ending:
            await self._finalize_session_end(self._pending_end_reason or "candidate_ended")
            return
        self._cursor.active_elapsed_s = self._active_elapsed_s
        if self._open_turn is not None and self._open_turn.text:
            self._cursor.open_answer_seq = self._open_turn.seq
            open_record = TurnRecord(
                seq=self._open_turn.seq,
                role="candidate",
                text=self._open_turn.text,
                delivery_state="open",
                topic_id=self._open_turn.topic_id,
                segment_ids=list(self._open_turn.segment_ids),
                audio_ms=int(self._open_turn.audio_ms) if self._open_turn.audio_ms else None,
            )
            try:
                await self._journal.upsert_turn(self._session_id, self._epoch, open_record)
            except StaleEpochError:
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("Pause open-turn save failed (%s)", type(exc).__name__)
        try:
            await self._journal.save_cursor(self._session_id, self._epoch, self._cursor)
            await self._journal.set_status(self._session_id, self._epoch, "paused")
        except StaleEpochError:
            pass
        except Exception as exc:  # noqa: BLE001
            logger.warning("Pause status save failed (%s)", type(exc).__name__)

    async def _on_clock_tick(self) -> None:
        now = self._clock()
        if self._last_clock_tick_s is not None:
            dt = max(0.0, now - self._last_clock_tick_s)
            self._active_elapsed_s += dt
        self._last_clock_tick_s = now
        self._cursor.active_elapsed_s = self._active_elapsed_s

        # T-2 min time warning (once).
        if (
            not self._time_warning_sent
            and not self._ending
            and self._limit_s > TIME_WARNING_BEFORE_END_S
            and self._active_elapsed_s >= self._limit_s - TIME_WARNING_BEFORE_END_S
        ):
            self._time_warning_sent = True
            await self._safe_send_json(
                {
                    "t": "notice",
                    "code": "time_warning",
                    "message": "Two minutes remaining in this interview.",
                }
            )

        # Hard stop at T+60 s.
        if not self._ending and self._active_elapsed_s >= self._limit_s + HARD_STOP_AFTER_LIMIT_S:
            await self._begin_end("time_limit")
            return

        # Silence ladder (only while listening with no open speech / turn gate).
        if (
            self._state == "listening"
            and not self._ending
            and self._active_reply is None
            and not self._done_pending
            and self._gate_timer_task is None
            and not self._client_vad_speaking
            and self._silent_since is not None
        ):
            silent_s = now - self._silent_since
            nudge = self._conductor.silence_nudge(silent_s, self._already_nudged)
            if nudge is not None:
                threshold, phrase = nudge
                self._already_nudged.add(threshold)
                await self._set_state("speaking")
                await self._start_direct_utterance(
                    kind="silence_nudge",
                    decision="silence_nudge",
                    text=phrase,
                    topic_id=self._current_topic_id(),
                    is_opening=False,
                )

    # ------------------------------------------------------------------ VAD & Barge-In (M7)

    async def _on_client_vad(self, event: ClientVadEvent) -> None:
        self._client_vad_speaking = event.speaking
        now = self._clock()
        if not event.speaking:
            self._last_vad_eos_at = now
            self._reset_barge_in_tracker()
            if self._state == "user_speaking":
                await self._set_state("listening")
            if self._state == "listening" and not self._ending and not self._done_pending:
                if self._open_turn is not None and self._open_turn.text:
                    # The transcript of the speech that just ended lands ~1 s after it; don't
                    # close the turn before it can arrive.
                    await self._arm_turn_gate_and_maybe_speculate(
                        allow_speculate=False,
                        min_gate_ms=self._settings.stt_min_silence_ms + 500,
                    )
                elif self._open_turn is None and self._silent_since is None:
                    self._silent_since = now
            return

        # Candidate started speaking.
        self._silent_since = None

        # Cancel any pending turn gate or speculative reply (before first audible sample!).
        if self._state in ("listening", "user_speaking"):
            await self._cancel_gate_on_speech_resumed()
            await self._set_state("user_speaking")
            return

        # Headset-mode hands-free barge-in during playback.
        if (
            self._echo_mode == "headset"
            and self._active_reply is not None
            and self._state in ("speaking", "greeting")
        ):
            started_at = (
                self._active_reply.playback_started_at or self._active_reply.first_audio_sent_at
            )
            if started_at is None:
                return
            elapsed_ms = (now - started_at) * 1000.0
            # Wait out any remainder of the initial ignore window, then require barge_in_stop_ms.
            ignore_rem_ms = max(0.0, self._settings.barge_in_ignore_initial_ms - elapsed_ms)
            self._start_barge_in_timer(self._active_reply.gen, extra_delay_ms=ignore_rem_ms)

    def _stt_utterance_open_ms(self) -> float:
        """Milliseconds an unfinished Gnani utterance may still hold the turn open (0 = none)."""
        expiry_ms = 2.0 * self._settings.turn_gate_vad_speaking_ms
        now = self._clock()
        longest = 0.0
        for key, started_at in list(self._stt_open_utterances.items()):
            left_ms = expiry_ms - (now - started_at) * 1000.0
            if left_ms <= 0:
                del self._stt_open_utterances[key]
                if not key.startswith("#unnamed-"):
                    # Its transcript may still arrive; it must not close a newer utterance.
                    self._stt_closed_utterances.append(key)
            else:
                longest = max(longest, left_ms)
        return longest

    def _close_stt_utterance(self, utterance_id: str | None) -> None:
        if utterance_id is not None and utterance_id in self._stt_open_utterances:
            del self._stt_open_utterances[utterance_id]
        elif utterance_id is not None and utterance_id in self._stt_closed_utterances:
            return  # A later segment of an utterance already closed.
        elif self._stt_open_utterances:
            # No id, or one Gnani never announced: assume the oldest open utterance finished.
            oldest = min(self._stt_open_utterances, key=self._stt_open_utterances.__getitem__)
            del self._stt_open_utterances[oldest]
        if utterance_id is not None:
            self._stt_closed_utterances.append(utterance_id)

    async def _on_stt_speech_start(self, event: SttSpeechStartEvent) -> None:
        self._silent_since = None
        key = event.utterance_id
        if key is None:
            self._stt_unnamed_utterances += 1
            key = f"#unnamed-{self._stt_unnamed_utterances}"
        self._stt_open_utterances[key] = self._clock()

        # Speech resumed before gate cleared -> cancel speculative dispatch & hold!
        if self._state in ("listening", "user_speaking"):
            await self._cancel_gate_on_speech_resumed()
            await self._set_state("user_speaking")
            return

        # Headset barge-in confirmation via Gnani speech_start.
        if (
            self._echo_mode == "headset"
            and self._active_reply is not None
            and self._state in ("speaking", "greeting")
        ):
            started_at = (
                self._active_reply.playback_started_at or self._active_reply.first_audio_sent_at
            )
            if started_at is None:
                return
            elapsed_ms = (event.at_s - started_at) * 1000.0
            if elapsed_ms < self._settings.barge_in_ignore_initial_ms:
                return
            self._barge_in_speech_start = True
            if self._barge_in_vad_sustained and self._client_vad_speaking:
                est_ms = int(max(0.0, (self._clock() - started_at) * 1000.0))
                await self._on_interrupt(est_ms)

    def _start_barge_in_timer(self, gen: int, *, extra_delay_ms: float = 0.0) -> None:
        self._cancel_barge_in_timer()
        self._vad_token += 1
        token = self._vad_token
        delay_s = (self._settings.barge_in_stop_ms + max(0.0, extra_delay_ms)) / 1000.0

        async def _timer() -> None:
            try:
                await self._sleep(delay_s)
                self.enqueue(BargeInConfirmTimerEvent(epoch=self._epoch, gen=gen, vad_token=token))
            except asyncio.CancelledError:
                pass

        self._barge_in_timer_task = asyncio.create_task(_timer())

    def _cancel_barge_in_timer(self) -> None:
        if self._barge_in_timer_task is not None:
            self._barge_in_timer_task.cancel()
            self._barge_in_timer_task = None

    def _reset_barge_in_tracker(self) -> None:
        self._cancel_barge_in_timer()
        self._barge_in_vad_sustained = False
        self._barge_in_speech_start = False

    async def _on_barge_in_timer(self, vad_token: int) -> None:
        if vad_token != self._vad_token:
            return
        if (
            self._echo_mode != "headset"
            or not self._client_vad_speaking
            or self._active_reply is None
            or self._state not in ("speaking", "greeting")
        ):
            return
        self._barge_in_vad_sustained = True
        if self._barge_in_speech_start:
            started_at = (
                self._active_reply.playback_started_at or self._active_reply.first_audio_sent_at
            )
            est_ms = int(max(0.0, (self._clock() - started_at) * 1000.0)) if started_at else 0
            await self._on_interrupt(est_ms)

    def _estimate_played_ms(self, reply: _ActiveReply) -> int:
        started_at = reply.playback_started_at or reply.first_audio_sent_at
        if started_at is None:
            return 0
        audio_ms_total = int(round(reply.audio_sent_bytes / 2.0 / DOWNLINK_SAMPLE_RATE * 1000.0))
        elapsed_ms = int(max(0.0, (self._clock() - started_at) * 1000.0))
        return min(audio_ms_total, elapsed_ms)

    async def _on_interrupt(self, played_ms: int, *, rearm_gate: bool = True) -> None:
        reply = self._active_reply
        if reply is None:
            return
        self._reset_barge_in_tracker()
        gen = reply.gen
        # Immediately flush client playback buffer & cancel LLM + TTS.
        await self._safe_send_json({"t": "flush", "gen": gen})
        await self._abort_reply_tasks(reply)
        await self._on_utterance_finished(
            reply, interrupted=True, played_ms=played_ms, rearm_gate=rearm_gate
        )

    # ------------------------------------------------------------ Transcripts & End-of-Turn (M6)

    def _prune_and_get_recent_played(self, now: float) -> list[str]:
        cutoff = now - self._settings.echo_window_s
        self._recent_played = [(t, txt) for t, txt in self._recent_played if t >= cutoff]
        texts = [txt for _, txt in self._recent_played]
        if self._active_reply is not None and self._active_reply.full_text:
            texts.append(self._active_reply.full_text)
        return texts

    def _record_played_text(self, text: str) -> None:
        cleaned = text.strip()
        if cleaned:
            self._recent_played.append((self._clock(), cleaned))

    async def _on_stt_transcript(self, event: SttTranscriptEvent) -> None:
        duplicate = bool(event.segment_id) and event.segment_id in self._seen_segment_ids
        if not duplicate:
            self._close_stt_utterance(event.utterance_id)
        if self._ending:
            return
        text = event.text.strip()
        if not text:
            return
        if event.segment_id:
            if duplicate:
                return
            self._seen_segment_ids.add(event.segment_id)

        now = event.at_s

        # Speakers-mode echo guard against all text played in the last echo_window_s.
        if self._echo_mode == "speakers":
            recent = self._prune_and_get_recent_played(now)
            is_echo, contained, overlap = check_speakers_echo(
                text,
                recent,
                overlap_threshold=self._settings.echo_overlap,
            )
            if is_echo:
                self._spawn_bg(
                    self._journal.record_event(
                        self._session_id,
                        "echo_dropped",
                        {"contained": round(contained, 3), "overlap": round(overlap, 3)},
                    )
                )
                return

        # Never open a candidate turn during uninterrupted greeting+opening (e.g. pre-audio
        # mic bleed before the opening question finishes or before a genuine interrupt).
        if self._state == "greeting":
            return

        # Backchannel immunity: <=2-word backchannel during or just after playback is ignored.
        in_post_playback = (
            self._last_playback_ended_at is not None
            and (now - self._last_playback_ended_at) <= BACKCHANNEL_POST_PLAYBACK_WINDOW_S
        )
        if (
            self._open_turn is None
            and not self._done_pending
            and (self._state in ("speaking", "greeting") or in_post_playback)
            and self._conductor.is_backchannel(text)
        ):
            return

        self._silent_since = None

        # Transcript during THINKING (before any reply audio sent): cancel reply & merge turn!
        if (
            self._state == "thinking"
            and self._active_reply is not None
            and self._active_reply.audio_sent_bytes == 0
        ):
            await self._take_back_unspoken_reply(self._active_reply)
            await self._set_state("user_speaking")

        # Merge segment into open candidate turn.
        self._append_candidate_segment(event)
        assert self._open_turn is not None
        await self._safe_send_json(
            {
                "t": "caption",
                "role": "candidate",
                "seq": self._open_turn.seq,
                "text": self._open_turn.text,
                "final": False,
            }
        )

        # If currently speaking/greeting (uninterrupted), keep segment buffered until playback ends.
        if self._state in ("speaking", "greeting"):
            return

        # If waiting on Done/Space commit, close immediately with NO gate!
        if self._done_pending:
            self._done_pending = False
            self._cancel_done_timeout()
            cand_turn = await self._close_open_candidate_turn()
            await self._dispatch_for_closed_candidate_turn(cand_turn)
            return

        # Normal end-of-turn gating + optional speculative dispatch (M6).
        await self._arm_turn_gate_and_maybe_speculate()

    def _append_candidate_segment(self, event: SttTranscriptEvent) -> None:
        if self._open_turn is None:
            delay_ms: float | None = None
            if self._last_playback_ended_at is not None:
                speech_onset_s = event.at_s - ((event.audio_duration_ms or 0.0) / 1000.0)
                delay_ms = max(0.0, (speech_onset_s - self._last_playback_ended_at) * 1000.0)
            self._open_turn = _OpenCandidateTurn(
                seq=self._next_seq(),
                topic_id=self._current_topic_id(),
                started_at_s=event.at_s,
                response_delay_ms=delay_ms,
            )
        self._open_turn.segments.append(event.text.strip())
        if event.segment_id:
            self._open_turn.segment_ids.append(event.segment_id)
        if event.audio_duration_ms:
            self._open_turn.audio_ms += event.audio_duration_ms
        self._open_turn.last_transcript_at_s = event.at_s
        self._open_turn.last_decode_latency_ms = event.latency_ms

    async def _take_back_unspoken_reply(self, reply: _ActiveReply) -> None:
        """Cancel a reply that has sent no audio and reopen the candidate turn it answered."""
        await self._abort_reply_tasks(reply)
        self._active_reply = None
        self._active_gen = None
        if reply.interviewer_seq and reply.interviewer_seq == self._seq_counter:
            # Nothing was spoken or saved under this seq; reuse it (no seq gaps).
            self._seq_counter -= 1
        if reply.pre_dispatch_cursor is not None:
            self._cursor = reply.pre_dispatch_cursor.model_copy(deep=True)
            self._cursor.llm_calls = self._llm_calls  # The cancelled call was still spent.
            self._spawn_bg(self._persist_cursor_safe(self._cursor.model_copy(deep=True)))
        if reply.candidate_turn is not None:
            self._reopen_candidate_turn(reply.candidate_turn)

    def _reopen_candidate_turn(self, closed_turn: TurnRecord) -> None:
        # Remove the closed record from self._turns so it will be re-appended cleanly on next close.
        self._turns = [t for t in self._turns if t.seq != closed_turn.seq]
        self._open_turn = _OpenCandidateTurn(
            seq=closed_turn.seq,
            topic_id=closed_turn.topic_id,
            segments=[closed_turn.text] if closed_turn.text else [],
            segment_ids=list(closed_turn.segment_ids),
            audio_ms=float(closed_turn.audio_ms or 0),
            started_at_s=self._clock(),
            last_transcript_at_s=self._clock(),
        )

    async def _arm_turn_gate_and_maybe_speculate(
        self, *, allow_speculate: bool = True, min_gate_ms: int = 0
    ) -> None:
        if self._open_turn is None:
            return
        await self._cancel_speculative_and_gate()

        text = self._open_turn.text
        words = len(text.split())
        answer_s = max(
            self._open_turn.audio_ms / 1000.0,
            max(0.0, self._clock() - self._open_turn.started_at_s),
        )
        gate_ms = int(
            self._conductor.end_of_turn_gate_ms(
                self._current_question_kind(),
                words,
                answer_s,
                text,
                self._settings,
            )
        )
        gate_ms = max(gate_ms, min_gate_ms)
        if self._client_vad_speaking:
            # STT finalises a segment ~1 s after a pause, so the candidate may already be speaking
            # again; the VAD falling edge re-arms the normal gate.
            gate_ms = max(gate_ms, self._settings.turn_gate_vad_speaking_ms)
        self._start_gate_timer(min(gate_ms, self._turn_cap_remaining_ms()))

        # Speculative LLM dispatch for non-Evon primary when text is not dangling (M1, M6).
        primary = self._settings.llm_live_order[0] if self._settings.llm_live_order else ""
        if (
            allow_speculate
            and primary != "evon"
            and not self._tts_failing
            and self._llm_calls < self._llm_speculation_max
            and not self._client_vad_speaking
            and not self._conductor.is_dangling(text)
            and not self._conductor.is_repeat_request(text)
        ):
            preview_cursor = self._cursor.model_copy(deep=True)
            if self._conductor.is_dont_know(text):
                preview_cursor.consecutive_dont_know += 1
            else:
                preview_cursor.consecutive_dont_know = 0
            action = self._conductor.next_action(
                self._plan,
                preview_cursor,
                active_elapsed_s=self._active_elapsed_s,
                limit_s=self._limit_s,
            )
            if action.kind == "llm":
                preview_turn = TurnRecord(
                    seq=self._open_turn.seq,
                    role="candidate",
                    text=text,
                    delivery_state="closed",
                    topic_id=self._open_turn.topic_id,
                    segment_ids=list(self._open_turn.segment_ids),
                    audio_ms=int(self._open_turn.audio_ms) if self._open_turn.audio_ms else None,
                )
                await self._start_llm_reply(
                    candidate_turn=preview_turn,
                    action_allowed=action.allowed,
                    gate_cleared=False,
                    speculative=True,
                )

    def _turn_cap_remaining_ms(self) -> float:
        """Time left before the open turn closes even if the candidate still seems to speak."""
        assert self._open_turn is not None
        since_s = max(self._open_turn.last_transcript_at_s, self._last_playback_ended_at or 0.0)
        elapsed_ms = (self._clock() - since_s) * 1000.0
        return self._settings.turn_gate_vad_speaking_max_ms - elapsed_ms

    def _start_gate_timer(self, gate_ms: float) -> None:
        self._gate_token += 1
        token = self._gate_token
        delay_s = max(0.0, gate_ms) / 1000.0

        async def _gate_timer() -> None:
            try:
                await self._sleep(delay_s)
                self.enqueue(TurnGateFiredEvent(epoch=self._epoch, gate_token=token))
            except asyncio.CancelledError:
                pass

        self._gate_timer_task = asyncio.create_task(_gate_timer())

    def _cancel_gate_timer(self) -> None:
        # Invalidate a gate event the timer may already have queued.
        self._gate_token += 1
        if self._gate_timer_task is not None:
            self._gate_timer_task.cancel()
            self._gate_timer_task = None

    async def _cancel_gate_on_speech_resumed(self) -> None:
        await self._cancel_speculative_and_gate()
        if self._open_turn is not None and self._open_turn.text and not self._done_pending:
            # Fallback in case neither a transcript nor a VAD falling edge follows.
            self._start_gate_timer(
                min(self._settings.turn_gate_vad_speaking_ms, self._turn_cap_remaining_ms())
            )

    async def _cancel_speculative_and_gate(self) -> None:
        self._cancel_gate_timer()
        if self._active_reply is not None and self._active_reply.speculative:
            await self._abort_reply_tasks(self._active_reply)
            self._active_reply = None
            self._active_gen = None

    async def _on_turn_gate_fired(self, gate_token: int) -> None:
        if gate_token != self._gate_token or self._ending:
            return
        self._gate_timer_task = None
        if self._open_turn is None or not self._open_turn.text:
            return

        stt_open_ms = self._stt_utterance_open_ms()
        if self._client_vad_speaking or stt_open_ms > 0:
            remaining_ms = self._turn_cap_remaining_ms()
            if remaining_ms > 0:
                wait_ms = min(self._settings.turn_gate_vad_speaking_ms, remaining_ms)
                if not self._client_vad_speaking:
                    wait_ms = min(wait_ms, stt_open_ms)
                self._start_gate_timer(wait_ms)
                return

        cand_turn = await self._close_open_candidate_turn()
        spec = self._active_reply
        if (
            spec is not None
            and spec.speculative
            and spec.candidate_turn is not None
            and spec.candidate_turn.text == cand_turn.text
        ):
            # Promote speculative reply to committed reply & start persist-before-speak!
            if spec.interviewer_seq == 0:
                spec.interviewer_seq = self._next_seq()
            spec.pre_dispatch_cursor = self._cursor.model_copy(deep=True)
            self._update_dont_know_counter(cand_turn.text)
            spec.speculative = False
            spec.gate_cleared = True
            spec.candidate_turn = cand_turn
            await self._set_state("thinking")
            if spec.llm_done and not spec.cursor_applied:
                self._apply_llm_cursor_decision(spec)
            self._start_persist_task(spec, cand_turn, self._cursor.model_copy(deep=True))
            return

        await self._cancel_speculative_and_gate()
        await self._dispatch_for_closed_candidate_turn(cand_turn)

    async def _on_done_speaking(self) -> None:
        if self._ending or self._done_pending:
            return
        if self._state not in ("listening", "user_speaking"):
            return
        await self._cancel_speculative_and_gate()
        self._done_pending = True
        self._commit_token += 1
        token = self._commit_token

        if self._stt is not None:
            self._spawn_bg(self._stt.commit())

        async def _timeout() -> None:
            try:
                await self._sleep(DONE_SPEAKING_TIMEOUT_S)
                self.enqueue(DoneSpeakingTimeoutEvent(epoch=self._epoch, commit_token=token))
            except asyncio.CancelledError:
                pass

        self._done_timeout_task = asyncio.create_task(_timeout())

    def _cancel_done_timeout(self) -> None:
        if self._done_timeout_task is not None:
            self._done_timeout_task.cancel()
            self._done_timeout_task = None

    async def _on_done_speaking_timeout(self, commit_token: int) -> None:
        if commit_token != self._commit_token or not self._done_pending:
            return
        self._done_pending = False
        self._done_timeout_task = None
        if self._state not in ("listening", "user_speaking") or self._active_reply is not None:
            return
        if self._open_turn is None or not self._open_turn.text:
            # Never dispatch on an empty turn (M6).
            return
        cand_turn = await self._close_open_candidate_turn()
        await self._dispatch_for_closed_candidate_turn(cand_turn)

    async def _on_text_answer(self, text: str) -> None:
        if self._ending or self._stopped or not text.strip():
            return
        self._silent_since = None
        self._done_pending = False
        self._cancel_done_timeout()
        reply = self._active_reply
        wait_for_question = False
        if reply is not None and reply.speculative:
            await self._cancel_speculative_and_gate()
        elif reply is not None and reply.audio_sent_bytes == 0:
            if self._state == "thinking" or reply.kind == "silence_nudge":
                # Nothing of the reply was heard: fold the typed text into the answer it was for
                # (an unheard nudge is simply dropped).
                await self._take_back_unspoken_reply(reply)
            elif reply.kind in ("greeting", "resume"):
                wait_for_question = True

        if self._open_turn is None:
            self._open_turn = _OpenCandidateTurn(
                seq=self._next_seq(),
                topic_id=self._current_topic_id(),
                started_at_s=self._clock(),
            )
        room = TYPED_ANSWER_MAX_CHARS - len(self._open_turn.text)
        if room > 0:
            self._open_turn.segments.append(text.strip()[:room])
            self._open_turn.last_transcript_at_s = self._clock()
        elif wait_for_question:
            return

        if wait_for_question:
            # The candidate has not heard the question yet: it plays first, then the end-of-turn
            # gate (armed when it finishes) closes this answer.
            await self._safe_send_json(
                {
                    "t": "caption",
                    "role": "candidate",
                    "seq": self._open_turn.seq,
                    "text": self._open_turn.text,
                    "final": False,
                }
            )
            return

        if self._active_reply is not None:
            await self._on_interrupt(self._estimate_played_ms(self._active_reply), rearm_gate=False)
            if self._ending or self._stopped:
                # Wrap-up line: ending saved the open (typed) turn. Stopped: a newer connection
                # owns the session, so nothing more may run here.
                return
        await self._cancel_speculative_and_gate()
        cand_turn = await self._close_open_candidate_turn()
        await self._dispatch_for_closed_candidate_turn(cand_turn)

    async def _close_open_candidate_turn(self) -> TurnRecord:
        assert self._open_turn is not None
        opened = self._open_turn
        self._open_turn = None
        self._cursor.open_answer_seq = None
        cand_latency: dict[str, float | int | str | None] = {}
        if opened.response_delay_ms is not None:
            cand_latency["response_delay_ms"] = round(opened.response_delay_ms, 1)
        turn = TurnRecord(
            seq=opened.seq,
            role="candidate",
            text=opened.text,
            delivery_state="closed",
            topic_id=opened.topic_id,
            segment_ids=list(opened.segment_ids),
            audio_ms=int(opened.audio_ms) if opened.audio_ms else None,
            latency=cand_latency,
        )
        self._turns.append(turn)
        await self._safe_send_json(
            {
                "t": "caption",
                "role": "candidate",
                "seq": turn.seq,
                "text": turn.text,
                "final": True,
            }
        )
        return turn

    def _update_dont_know_counter(self, answer_text: str) -> None:
        if self._conductor.is_dont_know(answer_text):
            self._cursor.consecutive_dont_know += 1
        else:
            self._cursor.consecutive_dont_know = 0

    def _last_interviewer_question_text(self) -> str:
        for t in reversed(self._turns):
            if (
                t.role == "interviewer"
                and t.decision not in ("greeting", "silence_nudge")
                and t.text.strip()
            ):
                return t.text.strip()
        if 0 <= self._cursor.topic_index < len(self._plan.topics):
            return self._plan.topics[self._cursor.topic_index].opening_question.strip()
        return ""

    # ------------------------------------------------------------------ Reply Dispatch

    async def _dispatch_for_closed_candidate_turn(self, cand_turn: TurnRecord) -> None:
        await self._set_state("thinking")
        pre_cursor = self._cursor.model_copy(deep=True)

        # Repeat request -> skip LLM and re-speak the previous question cleanly.
        if self._conductor.is_repeat_request(cand_turn.text):
            prev_q = self._last_interviewer_question_text()
            if prev_q:
                await self._start_direct_utterance(
                    kind="repeat",
                    decision="repeat",
                    text=prev_q,
                    topic_id=self._current_topic_id(),
                    is_opening=False,
                    candidate_turn=cand_turn,
                    pre_dispatch_cursor=pre_cursor,
                )
                return

        self._update_dont_know_counter(cand_turn.text)

        action = self._conductor.next_action(
            self._plan,
            self._cursor,
            active_elapsed_s=self._active_elapsed_s,
            limit_s=self._limit_s,
        )

        if action.kind == "close":
            await self._persist_candidate_and_end(cand_turn, reason="completed")
            return

        if action.kind == "forced_next":
            # Skip LLM; apply cursor transition & speak cached bridge + next opening question.
            self._cursor = self._conductor.apply_decision(
                self._plan, self._cursor, "forced_next", active_elapsed_s=self._active_elapsed_s
            )
            next_topic = self._plan.topics[self._cursor.topic_index]
            say = action.say or (
                f"{self._conductor.CACHED_PHRASES['bridge_next']} {next_topic.opening_question}"
            )
            await self._start_direct_utterance(
                kind="forced_next",
                decision="forced_next",
                text=say,
                topic_id=next_topic.id,
                is_opening=True,
                candidate_turn=cand_turn,
                pre_dispatch_cursor=pre_cursor,
            )
            return

        if action.kind == "forced_wrap":
            # Skip LLM; move to candidate_questions phase and ask role question.
            self._cursor = self._conductor.apply_decision(
                self._plan, self._cursor, "forced_wrap", active_elapsed_s=self._active_elapsed_s
            )
            say = action.say or _WRAP_ROLE_QUESTION
            await self._start_direct_utterance(
                kind="forced_wrap",
                decision="forced_wrap",
                text=say,
                topic_id=None,
                is_opening=False,
                candidate_turn=cand_turn,
                pre_dispatch_cursor=pre_cursor,
            )
            return

        if self._llm_calls >= self._llm_calls_max:
            logger.warning("Live LLM call cap reached; wrapping up the interview")
            await self._persist_candidate_and_end(cand_turn, reason="completed")
            return

        # Normal LLM reply (concurrent with persist-before-speak!).
        reply = await self._start_llm_reply(
            candidate_turn=cand_turn,
            action_allowed=action.allowed,
            gate_cleared=True,
            speculative=False,
            pre_dispatch_cursor=pre_cursor,
        )
        self._start_persist_task(reply, cand_turn, self._cursor.model_copy(deep=True))

    async def _persist_candidate_and_end(self, cand_turn: TurnRecord, *, reason: str) -> None:
        try:
            await self._journal.upsert_turn(self._session_id, self._epoch, cand_turn)
            await self._journal.save_cursor(self._session_id, self._epoch, self._cursor)
            await self._safe_send_json({"t": "turn_saved", "seq": cand_turn.seq})
        except StaleEpochError:
            await self._handle_stale_epoch()
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("Final candidate persist failed (%s)", type(exc).__name__)
        await self._begin_end(reason)

    async def _start_direct_utterance(
        self,
        *,
        kind: ReplyKind,
        decision: Decision,
        text: str,
        topic_id: str | None,
        is_opening: bool,
        clauses: Sequence[str] | None = None,
        candidate_turn: TurnRecord | None = None,
        end_reason_after: str | None = None,
        pre_dispatch_cursor: Cursor | None = None,
    ) -> _ActiveReply:
        gen = self._next_gen()
        self._active_gen = gen
        seq = self._next_seq()
        now = self._clock()

        raw_clauses = list(clauses) if clauses is not None else [text]
        cleaned_clauses = [
            c
            for raw in raw_clauses
            if (c := (self._conductor.sanitize_for_tts(raw) or raw.strip()))
        ]
        need_persist = candidate_turn is not None

        if is_opening and topic_id is not None:
            self._cursor = self._conductor.on_question_delivered(
                self._plan, self._cursor, seq=seq, topic_id=topic_id, is_opening=True
            )
        elif kind in ("forced_wrap", "repeat"):
            self._cursor = self._conductor.on_question_delivered(
                self._plan, self._cursor, seq=seq, topic_id=topic_id, is_opening=False
            )

        reply = _ActiveReply(
            gen=gen,
            interviewer_seq=seq,
            kind=kind,
            decision=decision,
            topic_id=topic_id,
            is_opening=is_opening,
            gate_cleared=True,
            persist_done=not need_persist,
            candidate_turn=candidate_turn,
            provider="cached",
            llm_done=True,
            cursor_applied=True,
            pre_dispatch_cursor=pre_dispatch_cursor,
            end_reason_after=end_reason_after,
            eos_at=self._last_vad_eos_at,
            transcript_at=now,
            tts_start_at=now,
        )
        self._active_reply = reply

        for idx, clause in enumerate(cleaned_clauses[:2]):
            reply.clause_texts.append(clause)
            reply.clause_audio_ms.append(0.0)
            reply.tts_clause_queue.put_nowait((idx, clause))
        reply.tts_clause_queue.put_nowait(None)

        reply.tts_task = asyncio.create_task(self._tts_worker(reply), name=f"tts-worker-g{gen}")
        if candidate_turn is not None:
            self._start_persist_task(reply, candidate_turn, self._cursor.model_copy(deep=True))
        elif is_opening:
            self._spawn_persist(self._persist_cursor_safe(self._cursor.model_copy(deep=True)))
        return reply

    async def _start_llm_reply(
        self,
        *,
        candidate_turn: TurnRecord,
        action_allowed: frozenset[str],
        gate_cleared: bool,
        speculative: bool,
        pre_dispatch_cursor: Cursor | None = None,
    ) -> _ActiveReply:
        self._llm_calls += 1
        self._cursor.llm_calls = self._llm_calls
        gen = self._next_gen()
        self._active_gen = gen
        # Defer seq allocation for speculative replies until the turn gate clears (no seq gaps).
        seq = 0 if speculative else self._next_seq()
        now = self._clock()

        turns_for_llm = list(self._turns)
        if not any(t.seq == candidate_turn.seq for t in turns_for_llm):
            turns_for_llm.append(candidate_turn)

        messages = self._conductor.build_live_messages(
            self._plan,
            self._cursor,
            turns_for_llm,
            active_elapsed_s=self._active_elapsed_s,
            limit_s=self._limit_s,
            allowed=action_allowed,
        )

        reply = _ActiveReply(
            gen=gen,
            interviewer_seq=seq,
            kind="llm",
            decision="probe",
            topic_id=self._current_topic_id(),
            is_opening=False,
            gate_cleared=gate_cleared,
            persist_done=False,
            speculative=speculative,
            candidate_turn=candidate_turn,
            action_allowed=action_allowed,
            tag_parser=self._conductor.TagParser(),
            chunker=self._conductor.ReplyChunker(),
            provider="llm",
            pre_dispatch_cursor=pre_dispatch_cursor,
            eos_at=self._last_vad_eos_at,
            transcript_at=now,
            llm_start_at=now,
        )
        self._active_reply = reply

        reply.tts_task = asyncio.create_task(self._tts_worker(reply), name=f"tts-worker-g{gen}")
        reply.llm_task = asyncio.create_task(
            self._llm_worker(gen, messages), name=f"llm-worker-g{gen}"
        )
        return reply

    # ------------------------------------------------------------------ Workers (Enqueue Only!)

    async def _llm_worker(self, gen: int, messages: list[dict[str, str]]) -> None:
        stream = self._llm.stream_reply(messages, max_tokens=150)
        try:
            async for delta in stream:
                provider = str(getattr(self._llm, "last_provider", None) or "llm")
                self.enqueue(
                    LlmDeltaEvent(epoch=self._epoch, gen=gen, delta=delta, provider=provider)
                )
            provider = str(getattr(self._llm, "last_provider", None) or "llm")
            self.enqueue(LlmDoneEvent(epoch=self._epoch, gen=gen, provider=provider))
        except LlmUnavailable as exc:
            self.enqueue(LlmErrorEvent(epoch=self._epoch, gen=gen, reason=exc.reason))
        except asyncio.CancelledError:
            if hasattr(stream, "aclose"):
                with contextlib.suppress(Exception):
                    await stream.aclose()
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("LLM worker unexpected error (%s)", type(exc).__name__)
            self.enqueue(LlmErrorEvent(epoch=self._epoch, gen=gen, reason="error"))

    async def _tts_worker(self, reply: _ActiveReply) -> None:
        gen = reply.gen
        try:
            while True:
                item = await reply.tts_clause_queue.get()
                if item is None:
                    self.enqueue(TtsAllDoneEvent(epoch=self._epoch, gen=gen))
                    return
                clause_idx, text = item
                stream = self._tts.synthesize(gen, text)
                try:
                    async for pcm in stream:
                        self.enqueue(
                            TtsChunkEvent(
                                epoch=self._epoch,
                                gen=gen,
                                clause_index=clause_idx,
                                pcm=pcm,
                            )
                        )
                    self.enqueue(
                        TtsClauseDoneEvent(epoch=self._epoch, gen=gen, clause_index=clause_idx)
                    )
                finally:
                    if hasattr(stream, "aclose"):
                        with contextlib.suppress(Exception):
                            await stream.aclose()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("TTS worker error (%s)", type(exc).__name__)
            self.enqueue(TtsErrorEvent(epoch=self._epoch, gen=gen, message=str(exc)))

    def _start_persist_task(
        self, reply: _ActiveReply, cand_turn: TurnRecord, cursor_snapshot: Cursor
    ) -> None:
        gen = reply.gen

        async def _persist() -> None:
            last_err = ""
            for attempt in range(2):
                try:
                    await self._journal.upsert_turn(self._session_id, self._epoch, cand_turn)
                    await self._journal.save_cursor(self._session_id, self._epoch, cursor_snapshot)
                    reply.persist_ok = True
                    self.enqueue(
                        PersistDoneEvent(epoch=self._epoch, gen=gen, turn_seq=cand_turn.seq)
                    )
                    return
                except StaleEpochError as exc:
                    self.enqueue(
                        PersistFailedEvent(
                            epoch=self._epoch, gen=gen, stale_epoch=True, error=str(exc)
                        )
                    )
                    return
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    last_err = type(exc).__name__
                    if attempt == 0:
                        await self._sleep(0.15)
            self.enqueue(
                PersistFailedEvent(epoch=self._epoch, gen=gen, stale_epoch=False, error=last_err)
            )

        reply.persist_task = asyncio.create_task(_persist(), name=f"persist-g{gen}")

    async def _persist_cursor_safe(self, cursor: Cursor) -> None:
        try:
            await self._journal.save_cursor(self._session_id, self._epoch, cursor)
        except StaleEpochError:
            self.enqueue(StaleEpochDetectedEvent(epoch=self._epoch))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Cursor save failed (%s)", type(exc).__name__)

    async def _persist_interviewer_turn_safe(
        self, turn: TurnRecord, cursor: Cursor | None = None
    ) -> None:
        try:
            await self._journal.upsert_turn(self._session_id, self._epoch, turn)
            if cursor is not None:
                await self._journal.save_cursor(self._session_id, self._epoch, cursor)
        except StaleEpochError:
            await self._handle_stale_epoch()
        except Exception as exc:  # noqa: BLE001
            logger.warning("Interviewer turn save failed (%s)", type(exc).__name__)

    async def _abort_reply_tasks(
        self, reply: _ActiveReply, *, cancel_tts_task: bool = False
    ) -> None:
        self._tts.cancel(reply.gen)
        # Drain queued clauses and wake the TTS worker so in-flight Gnani synthesis can drain
        # to the second `complete` and keep the warm socket open (M13).
        while not reply.tts_clause_queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                reply.tts_clause_queue.get_nowait()
        reply.tts_clause_queue.put_nowait(None)

        tasks = [
            t
            for t in (
                reply.llm_task,
                reply.persist_task,
                reply.playback_fallback_task,
                reply.tts_task if cancel_tts_task else None,
            )
            if t is not None and not t.done()
        ]
        if not cancel_tts_task and reply.tts_task is not None and not reply.tts_task.done():
            self._background_tasks.add(reply.tts_task)
            reply.tts_task.add_done_callback(self._background_tasks.discard)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ------------------------------------------------------------ LLM / TTS / Persist Handlers

    async def _on_llm_delta(self, event: LlmDeltaEvent) -> None:
        reply = self._active_reply
        if reply is None or reply.tag_parser is None or reply.chunker is None:
            return
        now = self._clock()
        reply.provider = event.provider
        if reply.llm_first_token_at is None:
            reply.llm_first_token_at = now

        tag, speakable = reply.tag_parser.feed(event.delta)
        if tag is not None:
            reply.parsed_tag = tag
        if not speakable:
            return

        ready_clauses = reply.chunker.feed(speakable)
        for clause in ready_clauses:
            cleaned = self._conductor.sanitize_for_tts(clause)
            if not cleaned:
                continue
            if reply.llm_first_clause_at is None:
                reply.llm_first_clause_at = now
            if reply.tts_start_at is None:
                reply.tts_start_at = now
            idx = len(reply.clause_texts)
            reply.clause_texts.append(cleaned)
            reply.clause_audio_ms.append(0.0)
            reply.tts_clause_queue.put_nowait((idx, cleaned))
            if reply.gate_cleared and reply.persist_done:
                await self._safe_send_json(
                    {
                        "t": "caption",
                        "role": "interviewer",
                        "seq": reply.interviewer_seq,
                        "text": reply.full_text,
                        "final": False,
                    }
                )

    async def _on_llm_done(self, event: LlmDoneEvent) -> None:
        reply = self._active_reply
        if reply is None or reply.tag_parser is None or reply.chunker is None:
            return
        now = self._clock()
        reply.provider = event.provider
        final_tag, tail = reply.tag_parser.finish()
        if reply.parsed_tag is None:
            reply.parsed_tag = final_tag
        if tail:
            for c in reply.chunker.feed(tail):
                cleaned = self._conductor.sanitize_for_tts(c)
                if cleaned and len(reply.clause_texts) < 2:
                    idx = len(reply.clause_texts)
                    reply.clause_texts.append(cleaned)
                    reply.clause_audio_ms.append(0.0)
                    if reply.tts_start_at is None:
                        reply.tts_start_at = now
                    reply.tts_clause_queue.put_nowait((idx, cleaned))

        remainder = reply.chunker.flush() or ""
        tag = reply.parsed_tag

        # Code owns transitions (M11): resolve decision and append next opening if [NEXT].
        if self._cursor.phase == "candidate_questions":
            reply.decision = "wrap"
        elif tag is not None and tag.kind == "next" and "next" in reply.action_allowed:
            next_idx = self._cursor.topic_index + 1
            if next_idx < len(self._plan.topics):
                reply.decision = "next"
                next_topic = self._plan.topics[next_idx]
                reply.is_opening = True
                reply.topic_id = next_topic.id
                opening = next_topic.opening_question.strip()
                remainder = f"{remainder} {opening}".strip() if remainder else opening
            else:
                reply.decision = "forced_wrap"
                remainder = (
                    f"{remainder} {_WRAP_ROLE_QUESTION}".strip()
                    if remainder
                    else _WRAP_ROLE_QUESTION
                )
        elif tag is not None and tag.kind == "probe" and "probe" in reply.action_allowed:
            reply.decision = "probe"
        else:
            reply.decision = "unknown"

        cleaned_rem = self._conductor.sanitize_for_tts(remainder)
        if cleaned_rem:
            if reply.llm_first_clause_at is None:
                reply.llm_first_clause_at = now
            if reply.tts_start_at is None:
                reply.tts_start_at = now
            if len(reply.clause_texts) < 2:
                idx = len(reply.clause_texts)
                reply.clause_texts.append(cleaned_rem)
                reply.clause_audio_ms.append(0.0)
                reply.tts_clause_queue.put_nowait((idx, cleaned_rem))

        if not reply.clause_texts:
            fallback = self._conductor.CACHED_PHRASES["missed_that"]
            reply.clause_texts.append(fallback)
            reply.clause_audio_ms.append(0.0)
            reply.tts_start_at = now
            reply.tts_clause_queue.put_nowait((0, fallback))

        reply.tts_clause_queue.put_nowait(None)
        reply.llm_done = True

        if reply.gate_cleared and not reply.cursor_applied:
            self._apply_llm_cursor_decision(reply)

    def _apply_llm_cursor_decision(self, reply: _ActiveReply) -> None:
        if reply.cursor_applied:
            return
        reply.cursor_applied = True
        self._cursor = self._conductor.apply_decision(
            self._plan,
            self._cursor,
            reply.decision,
            active_elapsed_s=self._active_elapsed_s,
        )
        self._cursor = self._conductor.on_question_delivered(
            self._plan,
            self._cursor,
            seq=reply.interviewer_seq,
            topic_id=reply.topic_id,
            is_opening=reply.is_opening,
        )
        self._spawn_persist(self._persist_cursor_safe(self._cursor.model_copy(deep=True)))

    async def _on_llm_error(self, event: LlmErrorEvent) -> None:
        reply = self._active_reply
        if reply is None:
            return

        if reply.speculative and not reply.gate_cleared:
            # Drop failed speculative attempt silently; real dispatch runs when gate fires.
            await self._abort_reply_tasks(reply)
            self._active_reply = None
            self._active_gen = None
            return

        if event.reason == "content_filter":
            # M5: drop blocked candidate turn from future LLM history, log & speak fixed line.
            if reply.candidate_turn is not None:
                reply.candidate_turn.decision = "blocked"
                for idx, t in enumerate(self._turns):
                    if t.seq == reply.candidate_turn.seq:
                        self._turns[idx] = reply.candidate_turn
                        break
                self._spawn_bg(
                    self._journal.upsert_turn(self._session_id, self._epoch, reply.candidate_turn)
                )
                self._spawn_bg(
                    self._journal.record_event(
                        self._session_id,
                        "input_blocked",
                        {"seq": reply.candidate_turn.seq},
                    )
                )
            await self._safe_send_json(
                {
                    "t": "notice",
                    "code": "input_blocked",
                    "message": self._conductor.CACHED_PHRASES["keep_to_interview"],
                }
            )
            reply.kind = "blocked"
            reply.decision = "blocked"
            reply.provider = "cached"
            reply.cursor_applied = True
            prev_q = self._last_interviewer_question_text()
            fixed = self._conductor.CACHED_PHRASES["keep_to_interview"]
            line = f"{fixed} {prev_q}".strip() if prev_q else fixed
            reply.clause_texts = [line]
            reply.clause_audio_ms = [0.0]
            reply.tts_start_at = self._clock()
            reply.tts_clause_queue.put_nowait((0, line))
            reply.tts_clause_queue.put_nowait(None)
            reply.llm_done = True
            return

        # Quota / timeout / transient error fallback.
        if reply.audio_sent_bytes > 0:
            # Mid-stream failure after audio started: finish playing whatever was already queued.
            reply.tts_clause_queue.put_nowait(None)
            reply.llm_done = True
            return

        await self._safe_send_json(
            {
                "t": "notice",
                "code": "degraded_llm",
                "message": "Continuing with the prepared interview question.",
            }
        )
        while not reply.tts_clause_queue.empty():
            with contextlib.suppress(asyncio.QueueEmpty):
                reply.tts_clause_queue.get_nowait()
        next_idx = self._cursor.topic_index + 1
        if next_idx < len(self._plan.topics):
            next_topic = self._plan.topics[next_idx]
            fallback = (
                f"{self._conductor.CACHED_PHRASES['bridge_next']} "
                f"{next_topic.opening_question.strip()}"
            )
            reply.decision = "next"
            reply.is_opening = True
            reply.topic_id = next_topic.id
        else:
            fallback = (
                self._last_interviewer_question_text()
                or self._conductor.CACHED_PHRASES["missed_that"]
            )
            reply.decision = "unknown"
            reply.is_opening = False
        reply.provider = "cached"
        reply.clause_texts = [fallback]
        reply.clause_audio_ms = [0.0]
        reply.tts_start_at = self._clock()
        reply.tts_clause_queue.put_nowait((0, fallback))
        reply.tts_clause_queue.put_nowait(None)
        reply.llm_done = True
        if reply.gate_cleared and not reply.cursor_applied:
            self._apply_llm_cursor_decision(reply)

    async def _on_tts_chunk(self, event: TtsChunkEvent) -> None:
        self._tts_failing = False
        reply = self._active_reply
        if reply is None:
            return
        if reply.tts_first_audio_at is None:
            reply.tts_first_audio_at = self._clock()

        if reply.gate_cleared and reply.persist_done:
            await self._flush_held_audio(reply)
            await self._emit_audio_chunk(reply, event.clause_index, event.pcm)
        else:
            reply.held_chunks.append((event.clause_index, event.pcm))

    async def _on_tts_all_done(self) -> None:
        reply = self._active_reply
        if reply is None:
            return
        reply.tts_all_done = True
        if reply.gate_cleared and reply.persist_done:
            await self._flush_held_audio(reply)
            if reply.llm_done and reply.pending_playback_done_ms is not None:
                done_ms = reply.pending_playback_done_ms
                reply.pending_playback_done_ms = None
                await self._on_utterance_finished(reply, interrupted=False, played_ms=done_ms)
                return
            self._arm_playback_fallback_timer(reply)

    async def _on_tts_error(self, event: TtsErrorEvent) -> None:
        self._tts_failing = True
        reply = self._active_reply
        if reply is None:
            return
        if reply.speculative and not reply.gate_cleared:
            # Same as a failed speculative LLM attempt: the real dispatch runs when the gate fires.
            await self._abort_reply_tasks(reply)
            self._active_reply = None
            self._active_gen = None
            return
        if not await self._ensure_candidate_turn_saved(reply):
            return
        await self._safe_send_json(
            {
                "t": "notice",
                "code": "typed_mode",
                "message": self._conductor.CACHED_PHRASES["typed_mode"],
            }
        )
        # Deliver the text caption anyway so the interview stays usable!
        await self._on_utterance_finished(reply, interrupted=False, played_ms=0)

    async def _on_persist_done(self, event: PersistDoneEvent) -> None:
        reply = self._active_reply
        if reply is None:
            return
        reply.persist_done = True
        if not reply.turn_saved_sent:
            reply.turn_saved_sent = True
            await self._safe_send_json({"t": "turn_saved", "seq": event.turn_seq})
        if reply.gate_cleared:
            await self._flush_held_audio(reply)
            if reply.tts_all_done:
                self._arm_playback_fallback_timer(reply)

    async def _on_persist_failed(self, event: PersistFailedEvent) -> None:
        if event.stale_epoch:
            await self._handle_stale_epoch()
            return
        reply = self._active_reply
        if reply is None:
            return
        await self._safe_send_json(
            {
                "t": "notice",
                "code": "not_saved_yet",
                "message": "Your last answer has not been saved yet; please stay connected.",
            }
        )
        reply.persist_done = True
        if reply.gate_cleared:
            await self._flush_held_audio(reply)
            if reply.tts_all_done:
                self._arm_playback_fallback_timer(reply)

    async def _handle_stale_epoch(self) -> None:
        if self._active_reply is not None:
            await self._abort_reply_tasks(self._active_reply)
            self._active_reply = None
            self._active_gen = None
        self._ended = True
        await self._close_client(CLOSE_SUPERSEDED, "superseded by newer connection")
        self._stopped = True

    async def _flush_held_audio(self, reply: _ActiveReply) -> None:
        if not reply.held_chunks:
            return
        chunks = list(reply.held_chunks)
        reply.held_chunks.clear()
        for clause_idx, pcm in chunks:
            await self._emit_audio_chunk(reply, clause_idx, pcm)

    def _merged_latency_for_reply(self, reply: _ActiveReply) -> dict[str, float | int | str | None]:
        # Always include `provider` so Postgres JSONB never stores bare JSON `null` (which turns
        # `latency || excluded.latency` into a JSON array `[null, {...}]` on subsequent upserts).
        merged: dict[str, float | int | str | None] = {"provider": reply.provider}
        for k, v in reply.latency_spans.items():
            if v is not None:
                merged[k] = v
        client_extra = self._client_metrics_by_seq.get(reply.interviewer_seq)
        if client_extra:
            if reply.candidate_turn is not None and "ear_to_ear_ms" in client_extra:
                merged["ear_to_ear_ms"] = client_extra["ear_to_ear_ms"]
            if "stop_ms" in client_extra:
                merged["stop_ms"] = client_extra["stop_ms"]
        return merged

    def _upsert_local_turn(self, turn_record: TurnRecord) -> None:
        for idx, existing in enumerate(self._turns):
            if existing.seq == turn_record.seq:
                self._turns[idx] = turn_record
                return
        self._turns.append(turn_record)

    async def _emit_audio_chunk(self, reply: _ActiveReply, clause_idx: int, pcm: bytes) -> None:
        if not pcm:
            return
        if reply.interviewer_seq == 0:
            reply.interviewer_seq = self._next_seq()
        now = self._clock()
        if reply.first_audio_sent_at is None:
            reply.first_audio_sent_at = now
            if reply.playback_started_at is None:
                reply.playback_started_at = now
            target_state: ServerState = (
                "greeting"
                if reply.kind == "greeting"
                else "ending"
                if reply.kind == "closing"
                else "speaking"
            )
            await self._set_state(target_state)
            await self._safe_send_json(
                {
                    "t": "caption",
                    "role": "interviewer",
                    "seq": reply.interviewer_seq,
                    "text": reply.full_text,
                    "final": False,
                }
            )
            if reply.full_text:
                self._record_played_text(reply.full_text)
            await self._emit_turn_metrics(reply)
            # Persist initial 'playing' interviewer turn immediately so an early End or disconnect
            # can never drop a spoken turn from Postgres.
            playing_record = TurnRecord(
                seq=reply.interviewer_seq,
                role="interviewer",
                text=reply.full_text,
                spoken_text=None,
                interrupted=False,
                delivery_state="playing",
                topic_id=reply.topic_id,
                decision=reply.decision,
                latency=self._merged_latency_for_reply(reply),
            )
            self._upsert_local_turn(playing_record)
            self._spawn_persist(self._persist_interviewer_turn_safe(playing_record))

        chunk_ms = len(pcm) / 2.0 / DOWNLINK_SAMPLE_RATE * 1000.0
        while len(reply.clause_audio_ms) <= clause_idx:
            reply.clause_audio_ms.append(0.0)
        reply.clause_audio_ms[clause_idx] += chunk_ms
        reply.audio_sent_bytes += len(pcm)

        frame = downlink_header(reply.gen, reply.chunk_seq) + pcm
        reply.chunk_seq += 1
        # A newly sent chunk supersedes any earlier inter-clause buffer-drain `done`.
        reply.pending_playback_done_ms = None
        await self._safe_send_bytes(frame)

    async def _emit_turn_metrics(self, reply: _ActiveReply) -> None:
        if reply.metrics_sent or reply.candidate_turn is None:
            return
        reply.metrics_sent = True

        def _diff_ms(a: float | None, b: float | None) -> float | None:
            if a is None or b is None:
                return None
            return round(max(0.0, (b - a) * 1000.0), 1)

        spans: dict[str, Any] = {
            "eos_to_transcript_ms": _diff_ms(reply.eos_at, reply.transcript_at),
            "llm_first_token_ms": _diff_ms(reply.llm_start_at, reply.llm_first_token_at),
            "llm_first_clause_ms": _diff_ms(reply.llm_start_at, reply.llm_first_clause_at),
            "tts_first_audio_ms": _diff_ms(reply.tts_start_at, reply.tts_first_audio_at),
            "server_total_ms": _diff_ms(reply.transcript_at, reply.first_audio_sent_at),
            "provider": reply.provider,
        }
        reply.latency_spans = {k: v for k, v in spans.items() if v is not None}
        await self._safe_send_json(
            {
                "t": "turn_metrics",
                "seq": reply.interviewer_seq,
                "spans": spans,
            }
        )
        self._spawn_bg(
            self._journal.record_event(
                self._session_id,
                "turn.latency",
                {"seq": reply.interviewer_seq, **spans},
            )
        )

    def _arm_playback_fallback_timer(self, reply: _ActiveReply) -> None:
        if reply.playback_fallback_task is not None:
            return
        audio_s = reply.audio_sent_bytes / 2.0 / DOWNLINK_SAMPLE_RATE
        wait_s = audio_s + PLAYBACK_FALLBACK_PAD_S
        gen = reply.gen

        async def _fallback() -> None:
            try:
                await self._sleep(wait_s)
                self.enqueue(PlaybackFallbackTimerEvent(epoch=self._epoch, gen=gen))
            except asyncio.CancelledError:
                pass

        reply.playback_fallback_task = asyncio.create_task(_fallback())

    async def _on_client_playback(self, event: ClientPlaybackEvent) -> None:
        reply = self._active_reply
        if reply is None or event.gen != reply.gen:
            return
        if event.event == "started":
            reply.playback_started_at = self._clock()
        elif event.event == "done":
            # Browser worklet may report `done` during a pause between clause 1 and clause 2;
            # defer completion until both LLM and TTS have finished for this generation.
            if not (reply.llm_done and reply.tts_all_done):
                reply.pending_playback_done_ms = event.played_ms
                return
            await self._on_utterance_finished(reply, interrupted=False, played_ms=event.played_ms)

    async def _on_utterance_finished(
        self, reply: _ActiveReply, *, interrupted: bool, played_ms: int, rearm_gate: bool = True
    ) -> None:
        if reply.playback_fallback_task is not None:
            reply.playback_fallback_task.cancel()
            reply.playback_fallback_task = None
        if interrupted or not (reply.llm_done and reply.tts_all_done):
            await self._abort_reply_tasks(reply)

        clauses = list(zip(reply.clause_texts, reply.clause_audio_ms, strict=False))
        spoken = compute_spoken_text(clauses, played_ms) if interrupted else reply.full_text

        self._record_played_text(spoken)
        self._last_playback_ended_at = self._clock()

        audio_ms_total = int(round(reply.audio_sent_bytes / 2.0 / DOWNLINK_SAMPLE_RATE * 1000.0))
        turn_record = TurnRecord(
            seq=reply.interviewer_seq,
            role="interviewer",
            text=reply.full_text,
            spoken_text=spoken,
            interrupted=interrupted,
            delivery_state="interrupted" if interrupted else "heard",
            topic_id=reply.topic_id,
            decision=reply.decision,
            audio_ms=audio_ms_total or None,
            latency=self._merged_latency_for_reply(reply),
        )
        self._upsert_local_turn(turn_record)

        await self._persist_interviewer_turn_safe(turn_record, self._cursor.model_copy(deep=True))

        await self._safe_send_json(
            {
                "t": "caption",
                "role": "interviewer",
                "seq": turn_record.seq,
                "text": spoken,
                "final": True,
            }
        )

        self._active_reply = None
        self._active_gen = None
        self._reset_barge_in_tracker()

        if reply.kind == "closing":
            await self._finalize_session_end(reply.end_reason_after or "completed")
            return

        if self._cursor.phase == "closing" and not self._ending:
            await self._begin_end("completed")
            return

        if not self._ending:
            self._silent_since = self._clock()
            if reply.kind != "silence_nudge":
                self._already_nudged.clear()
            await self._set_state("user_speaking" if self._client_vad_speaking else "listening")
            if rearm_gate and self._open_turn is not None and self._open_turn.text:
                if reply.kind in ("greeting", "resume"):
                    # The question was only just heard: give the candidate a moment to go on.
                    self._open_turn.started_at_s = self._clock()
                    await self._arm_turn_gate_and_maybe_speculate(
                        allow_speculate=False,
                        min_gate_ms=self._settings.turn_gate_vad_speaking_ms,
                    )
                else:
                    await self._arm_turn_gate_and_maybe_speculate()

    async def _on_client_metrics(self, event: ClientMetricsEvent) -> None:
        self._spawn_bg(
            self._journal.record_event(
                self._session_id,
                "turn.client_metrics",
                {
                    "seq": event.seq,
                    "ear_to_ear_ms": event.ear_to_ear_ms,
                    "stop_ms": event.stop_ms,
                },
            )
        )
        if event.seq <= 0:
            return
        updates: dict[str, float] = {}
        if event.ear_to_ear_ms is not None:
            updates["ear_to_ear_ms"] = event.ear_to_ear_ms
        if event.stop_ms is not None:
            updates["stop_ms"] = event.stop_ms
        if not updates:
            return

        bucket = self._client_metrics_by_seq.setdefault(event.seq, {})
        bucket.update(updates)
        if self._active_reply is not None and self._active_reply.interviewer_seq == event.seq:
            if self._active_reply.candidate_turn is not None and "ear_to_ear_ms" in updates:
                self._active_reply.latency_spans["ear_to_ear_ms"] = updates["ear_to_ear_ms"]
            if "stop_ms" in updates:
                self._active_reply.latency_spans["stop_ms"] = updates["stop_ms"]

        for existing in self._turns:
            if existing.seq == event.seq:
                applied: dict[str, float] = {}
                is_reply_turn = "server_total_ms" in existing.latency or existing.decision in (
                    "probe",
                    "next",
                    "forced_next",
                    "forced_wrap",
                    "repeat",
                    "blocked",
                    "unknown",
                )
                if is_reply_turn and "ear_to_ear_ms" in updates:
                    applied["ear_to_ear_ms"] = updates["ear_to_ear_ms"]
                if "stop_ms" in updates:
                    applied["stop_ms"] = updates["stop_ms"]
                if applied:
                    existing.latency.update(applied)
                    self._spawn_persist(
                        self._persist_interviewer_turn_safe(existing.model_copy(deep=True))
                    )
                break

    # ------------------------------------------------------------------ Ending

    async def _ensure_candidate_turn_saved(self, reply: _ActiveReply) -> bool:
        """Let the candidate-turn save of a reply finish before the reply is torn down.

        Returns False when the session lost its epoch; the caller must stop.
        """
        if reply.candidate_turn is None or reply.persist_done or reply.speculative:
            return True
        if reply.persist_task is not None and not reply.persist_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(reply.persist_task), timeout=5.0)
            except asyncio.CancelledError:
                # shield() raises this when only the save task was cancelled; ours must propagate.
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
            except Exception:  # noqa: BLE001
                pass  # Timed out or failed: the writes below retry it.
        if not reply.persist_done and not reply.persist_ok:
            try:
                await asyncio.wait_for(
                    self._write_candidate_turn(reply.candidate_turn), timeout=5.0
                )
                reply.persist_done = True
            except StaleEpochError:
                await self._handle_stale_epoch()
                return False
            except Exception as exc:  # noqa: BLE001
                logger.warning("Candidate persist failed (%s)", type(exc).__name__)
        return True

    async def _write_candidate_turn(self, turn: TurnRecord) -> None:
        await self._journal.upsert_turn(self._session_id, self._epoch, turn)
        await self._journal.save_cursor(self._session_id, self._epoch, self._cursor)

    async def _begin_end(self, reason: str) -> None:
        if self._ending:
            return
        self._ending = True
        self._pending_end_reason = reason
        self._cancel_gate_timer()
        self._cancel_done_timeout()
        self._reset_barge_in_tracker()

        if self._active_reply is not None:
            prev = self._active_reply
            await self._safe_send_json({"t": "flush", "gen": prev.gen})

            if not await self._ensure_candidate_turn_saved(prev):
                return

            await self._abort_reply_tasks(prev)

            # Persist any interviewer turn that already started speaking before End arrived.
            if (
                not prev.speculative
                and prev.interviewer_seq > 0
                and (prev.audio_sent_bytes > 0 or prev.first_audio_sent_at is not None)
                and prev.full_text
            ):
                audio_ms_total = int(
                    round(prev.audio_sent_bytes / 2.0 / DOWNLINK_SAMPLE_RATE * 1000.0)
                )
                started_at = prev.playback_started_at or prev.first_audio_sent_at
                elapsed_ms = (
                    int(max(0.0, (self._clock() - started_at) * 1000.0))
                    if started_at is not None
                    else audio_ms_total
                )
                clamped_ms = min(audio_ms_total, elapsed_ms) if audio_ms_total > 0 else elapsed_ms
                clauses = list(zip(prev.clause_texts, prev.clause_audio_ms, strict=False))
                spoken = compute_spoken_text(clauses, clamped_ms) or prev.full_text
                interrupted_turn = TurnRecord(
                    seq=prev.interviewer_seq,
                    role="interviewer",
                    text=prev.full_text,
                    spoken_text=spoken,
                    interrupted=True,
                    delivery_state="interrupted",
                    topic_id=prev.topic_id,
                    decision=prev.decision,
                    audio_ms=audio_ms_total or None,
                    latency=self._merged_latency_for_reply(prev),
                )
                self._upsert_local_turn(interrupted_turn)
                await self._persist_interviewer_turn_safe(
                    interrupted_turn, self._cursor.model_copy(deep=True)
                )
                await self._safe_send_json(
                    {
                        "t": "caption",
                        "role": "interviewer",
                        "seq": interrupted_turn.seq,
                        "text": spoken,
                        "final": True,
                    }
                )

            self._active_reply = None
            self._active_gen = None

        # Close and persist any open candidate turn before speaking closing / sending ended.
        if self._open_turn is not None and self._open_turn.text:
            open_cand = await self._close_open_candidate_turn()
            try:
                await self._journal.upsert_turn(self._session_id, self._epoch, open_cand)
                await self._safe_send_json({"t": "turn_saved", "seq": open_cand.seq})
            except StaleEpochError:
                await self._handle_stale_epoch()
                return
            except Exception as exc:  # noqa: BLE001
                logger.warning("Open candidate persist on end failed (%s)", type(exc).__name__)

        await self._set_state("ending", force=True)
        if reason == "error":
            await self._finalize_session_end("error")
            return

        closing = self._conductor.closing_text(self._plan)
        await self._start_direct_utterance(
            kind="closing",
            decision="wrap",
            text=closing,
            topic_id=None,
            is_opening=False,
            end_reason_after=reason,
        )

    async def _finalize_session_end(self, reason: str) -> None:
        if self._ended:
            return
        self._ended = True
        await self._drain_pending_persists()
        self._cursor.phase = "ended"
        self._cursor.active_elapsed_s = self._active_elapsed_s
        try:
            await self._journal.save_cursor(self._session_id, self._epoch, self._cursor)
            await self._journal.set_status(
                self._session_id, self._epoch, "analyzing", end_reason=reason
            )
        except StaleEpochError:
            await self._handle_stale_epoch()
            return
        except Exception as exc:  # noqa: BLE001
            logger.warning("End status save failed (%s)", type(exc).__name__)

        try:
            res = self._report_jobs.enqueue(self._session_id)
            if inspect.isawaitable(res):
                await res
        except Exception as exc:  # noqa: BLE001
            logger.warning("Report job enqueue failed (%s)", type(exc).__name__)

        await self._safe_send_json(
            {
                "t": "ended",
                "reason": reason,
                "report_path": f"/s/{self._session_id}/report",
            }
        )
        self._stopped = True
