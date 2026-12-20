"""Scripted fake clock, STT, TTS, LLM, and client sink for deterministic runtime contract tests."""

from __future__ import annotations

import asyncio
import struct
from collections.abc import AsyncIterator, Callable
from typing import Any

from pydantic import SecretStr

from app.config import Settings
from app.core.ports import LlmUnavailable, StaleEpochError
from app.core.protocol import DOWNLINK_HEADER_BYTES, DOWNLINK_SAMPLE_RATE
from app.core.types import (
    Cursor,
    EvidenceItem,
    InterviewPlan,
    Requirement,
    SessionSnapshot,
    Topic,
    TurnRecord,
)
from app.providers.gnani_stt import SttEvent, SttSpeechStart, SttTranscript
from app.runtime.memory import InMemoryJournal


class ManualClock:
    """Deterministic virtual clock; tests advance time explicitly via advance(dt)."""

    def __init__(self, start: float = 0.0) -> None:
        self.now = start
        self._waiters: list[tuple[float, asyncio.Future[None]]] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        if delay <= 0:
            await asyncio.sleep(0)
            return
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._waiters.append((self.now + delay, fut))
        try:
            await fut
        finally:
            self._waiters = [(t, f) for t, f in self._waiters if f is not fut]

    async def advance(self, dt: float, *, step: float = 0.05) -> None:
        """Advance virtual time in small increments so chained timers fire in exact order."""
        await self.flush_loop(10)
        target = self.now + dt
        while self.now < target - 1e-9:
            # Jump to either next waiter or target (bounded by step).
            active = [t for t, f in self._waiters if not f.done()]
            next_t = min(active) if active else target
            self.now = min(target, max(self.now, next_t))
            woke = False
            for t, fut in list(self._waiters):
                if not fut.done() and t <= self.now + 1e-9:
                    fut.set_result(None)
                    woke = True
            await self.flush_loop(10)
            if not woke and self.now < target:
                self.now = min(target, self.now + step)
                await self.flush_loop(6)
        await self.flush_loop(10)

    async def flush_loop(self, turns: int = 10) -> None:
        for _ in range(turns):
            await asyncio.sleep(0)


class FakeClientSink:
    def __init__(self) -> None:
        self.json_messages: list[dict[str, Any]] = []
        self.binary_frames: list[tuple[int, int, bytes]] = []
        self.closed: list[tuple[int, str]] = []
        self.timeline: list[tuple[str, Any]] = []

    async def send_json(self, payload: dict[str, Any]) -> None:
        self.json_messages.append(dict(payload))
        self.timeline.append(("json", dict(payload)))

    async def send_bytes(self, frame: bytes) -> None:
        gen, seq = struct.unpack("<II", frame[:DOWNLINK_HEADER_BYTES])
        pcm = frame[DOWNLINK_HEADER_BYTES:]
        self.binary_frames.append((gen, seq, pcm))
        self.timeline.append(("audio", (gen, seq, len(pcm))))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed.append((code, reason))
        self.timeline.append(("close", (code, reason)))

    def messages_of(self, kind: str) -> list[dict[str, Any]]:
        return [m for m in self.json_messages if m.get("t") == kind]

    def audio_for_gen(self, gen: int) -> list[tuple[int, bytes]]:
        return [(seq, pcm) for g, seq, pcm in self.binary_frames if g == gen]


class ScriptedStt:
    def __init__(self, on_event: Callable[[SttEvent], None], clock: ManualClock) -> None:
        self._on_event = on_event
        self._clock = clock
        self.frames: list[bytes] = []
        self.commits = 0
        self.closed = False
        self.on_commit: Callable[[], None] | None = None

    async def start(self) -> None:
        return None

    def push_audio(self, frame: bytes) -> None:
        self.frames.append(frame)

    async def commit(self) -> None:
        self.commits += 1
        if self.on_commit is not None:
            self.on_commit()

    def emit_speech_start(self, utterance_id: str = "u-1") -> None:
        self._on_event(SttSpeechStart(utterance_id=utterance_id, at_monotonic=self._clock.now))

    def emit_transcript(
        self,
        text: str,
        *,
        segment_id: str,
        audio_duration_ms: float = 1500.0,
        latency_ms: float = 350.0,
        utterance_id: str | None = None,
    ) -> None:
        self._on_event(
            SttTranscript(
                text=text,
                segment_id=segment_id,
                audio_duration_ms=audio_duration_ms,
                latency_ms=latency_ms,
                utterance_id=utterance_id,
                at_monotonic=self._clock.now,
            )
        )

    async def close(self) -> None:
        self.closed = True


class ScriptedTts:
    """Fake TTS link supporting handshake gates, chunk delays, and cancel tracking."""

    def __init__(self, *, chunk_ms: int = 500) -> None:
        self._chunk_bytes = int(DOWNLINK_SAMPLE_RATE * 2 * chunk_ms / 1000)
        self.calls: list[tuple[int, str]] = []
        self.cancelled_gens: list[int] = []
        self.closed = False
        self.handshake_gate: asyncio.Event | None = None
        self.chunk_gate: asyncio.Event | None = None
        self.in_handshake = asyncio.Event()
        self.in_flight_started = asyncio.Event()
        self.chunks_per_call = 2
        self.fail_with: Exception | None = None

    def cancel(self, gen: int) -> None:
        self.cancelled_gens.append(gen)

    async def synthesize(self, gen: int, text: str) -> AsyncIterator[bytes]:
        self.calls.append((gen, text))
        if self.fail_with is not None:
            raise self.fail_with
        if self.handshake_gate is not None:
            self.in_handshake.set()
            await self.handshake_gate.wait()
        if gen in self.cancelled_gens:
            return
        self.in_flight_started.set()
        for idx in range(self.chunks_per_call):
            if gen in self.cancelled_gens:
                return
            if self.chunk_gate is not None and idx > 0:
                await self.chunk_gate.wait()
            if gen in self.cancelled_gens:
                return
            await asyncio.sleep(0)
            yield bytes([((gen + idx) % 250) + 1]) * self._chunk_bytes

    async def close(self) -> None:
        self.closed = True


class ScriptedLlm:
    """Fake LlmRouter yielding scripted delta lists, optional gates, or LlmUnavailable."""

    def __init__(
        self,
        scripts: list[list[str] | LlmUnavailable | Callable[[], AsyncIterator[str]]] | None = None,
        *,
        provider: str = "groq-qwen",
    ) -> None:
        self._scripts = list(scripts or [])
        self.last_provider: str | None = provider
        self.calls: list[list[dict[str, str]]] = []
        self.cancelled_count = 0
        self.prewarmed = False

    async def prewarm(self) -> None:
        self.prewarmed = True

    async def stream_reply(
        self, messages: list[dict[str, str]], *, max_tokens: int = 150
    ) -> AsyncIterator[str]:
        self.calls.append(list(messages))
        if not self._scripts:
            for piece in ["[PROBE:mechanism] ", "How did that retry queue work in production?"]:
                await asyncio.sleep(0)
                yield piece
            return
        script = self._scripts.pop(0)
        if isinstance(script, LlmUnavailable):
            raise script
        if callable(script):
            try:
                async for piece in script():
                    yield piece
            except (asyncio.CancelledError, GeneratorExit):
                self.cancelled_count += 1
                raise
            return
        try:
            for piece in script:
                await asyncio.sleep(0)
                yield piece
        except (asyncio.CancelledError, GeneratorExit):
            self.cancelled_count += 1
            raise


class GatedJournal(InMemoryJournal):
    """InMemoryJournal that can gate upsert_turn or inject StaleEpochError."""

    def __init__(self) -> None:
        super().__init__()
        self.persist_gate: asyncio.Event | None = None
        self.persist_started = asyncio.Event()
        self.fail_stale_epoch = False
        self.timeline_ref: list[tuple[str, Any]] | None = None

    async def upsert_turn(self, session_id: str, epoch: int, turn: TurnRecord) -> None:
        if self.fail_stale_epoch:
            raise StaleEpochError("superseded")
        if turn.role == "candidate" and self.persist_gate is not None:
            self.persist_started.set()
            await self.persist_gate.wait()
        await super().upsert_turn(session_id, epoch, turn)
        if self.timeline_ref is not None:
            self.timeline_ref.append(("upsert_turn", (turn.seq, turn.role, turn.delivery_state)))

    async def save_cursor(self, session_id: str, epoch: int, cursor: Cursor) -> None:
        if self.fail_stale_epoch:
            raise StaleEpochError("superseded")
        await super().save_cursor(session_id, epoch, cursor)
        if self.timeline_ref is not None:
            self.timeline_ref.append(("save_cursor", (cursor.phase, cursor.topic_index)))


def make_test_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "_env_file": None,
        "gnani_api_key": SecretStr("fake-gnani-key"),
        "groq_api_key": SecretStr("fake-groq-key"),
        "llm_live_order": ["groq-qwen", "evon", "groq-gpt-oss-20b"],
        "turn_gate_short_ms": 700,
        "turn_gate_open_brief_ms": 1600,
        "turn_gate_open_long_ms": 900,
        "turn_gate_closing_ms": 600,
        "barge_in_stop_ms": 375,
        "barge_in_ignore_initial_ms": 300,
        "echo_overlap": 0.6,
        "echo_window_s": 3.0,
        "resume_parse_isolated": overrides.get("env") == "production",
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


def make_test_plan() -> InterviewPlan:
    return InterviewPlan(
        role_title="Backend Engineer",
        requirements=[
            Requirement(id="R1", text="Operate Kafka", jd_quote="Operate Kafka", priority="must"),
            Requirement(id="R2", text="Operate Redis", jd_quote="Operate Redis", priority="must"),
        ],
        evidence_map=[
            EvidenceItem(req_id="R1", resume_quote="Owned Kafka pipeline", status="strong_claim"),
            EvidenceItem(req_id="R2", resume_quote="Used Redis cache", status="weak_claim"),
        ],
        topics=[
            Topic(
                id="T1",
                name="Kafka Pipeline",
                requirement_ids=["R1"],
                weight=2,
                applicable_checks=["own_actions", "mechanism", "result", "judgement"],
                anchors={"1": "low", "2": "mid", "3": "good", "4": "great"},
                opening_question="Walk me through the Kafka pipeline you rebuilt at Finlytics.",
                probe_angles=["measurement", "retry queue", "trade-offs"],
                budget_s=120,
                max_followups=2,
                question_kind="open",
            ),
            Topic(
                id="T2",
                name="Redis Caching",
                requirement_ids=["R2"],
                weight=2,
                applicable_checks=["own_actions", "mechanism", "result", "judgement"],
                anchors={"1": "low", "2": "mid", "3": "good", "4": "great"},
                opening_question="How did you handle cache invalidation in your Redis cluster?",
                probe_angles=["TTL", "stampede", "failover"],
                budget_s=120,
                max_followups=2,
                question_kind="open",
            ),
        ],
        keyterms=["Finlytics", "Kafka", "Redis"],
        candidate_brief="Backend engineer with 3 years at Finlytics on Kafka and Redis.",
        jd_digest="Backend engineer operating Kafka event streams and Redis caching.",
        source="sample",
    )


def make_test_snapshot(
    *,
    session_id: str = "sess-1",
    epoch: int = 1,
    cursor: Cursor | None = None,
    turns: list[TurnRecord] | None = None,
    limit_s: int = 480,
) -> SessionSnapshot:
    return SessionSnapshot(
        id=session_id,
        status="live",
        epoch=epoch,
        plan=make_test_plan(),
        cursor=cursor or Cursor(),
        turns=list(turns or []),
        prefs={"duration_min": limit_s // 60},
        echo_mode="headset",
        limit_s=limit_s,
    )
