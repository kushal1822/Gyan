"""Typed event definitions for the single-consumer SessionRuntime actor (M14)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


@dataclass(frozen=True, slots=True)
class SessionStartEvent:
    epoch: int


@dataclass(frozen=True, slots=True)
class ClientVadEvent:
    epoch: int
    speaking: bool
    at_ms: float


@dataclass(frozen=True, slots=True)
class ClientPlaybackEvent:
    epoch: int
    gen: int
    event: Literal["started", "done"]
    played_ms: int


@dataclass(frozen=True, slots=True)
class ClientInterruptEvent:
    epoch: int
    gen: int
    played_ms: int


@dataclass(frozen=True, slots=True)
class ClientDoneSpeakingEvent:
    epoch: int


@dataclass(frozen=True, slots=True)
class ClientTextAnswerEvent:
    epoch: int
    text: str


@dataclass(frozen=True, slots=True)
class ClientEndEvent:
    epoch: int


@dataclass(frozen=True, slots=True)
class ClientMetricsEvent:
    epoch: int
    seq: int
    ear_to_ear_ms: float | None
    stop_ms: float | None


@dataclass(frozen=True, slots=True)
class ClientDisconnectedEvent:
    epoch: int
    reason: str = "disconnected"


@dataclass(frozen=True, slots=True)
class SttSpeechStartEvent:
    epoch: int
    utterance_id: str | None
    at_s: float


@dataclass(frozen=True, slots=True)
class SttTranscriptEvent:
    epoch: int
    text: str
    segment_id: str
    audio_duration_ms: float | None
    latency_ms: float | None
    at_s: float
    utterance_id: str | None = None


@dataclass(frozen=True, slots=True)
class SttErrorEvent:
    epoch: int
    message: str
    recoverable: bool


@dataclass(frozen=True, slots=True)
class SttClosedEvent:
    epoch: int
    code: int | None
    reason: str
    will_reconnect: bool


@dataclass(frozen=True, slots=True)
class LlmDeltaEvent:
    epoch: int
    gen: int
    delta: str
    provider: str


@dataclass(frozen=True, slots=True)
class LlmDoneEvent:
    epoch: int
    gen: int
    provider: str


@dataclass(frozen=True, slots=True)
class LlmErrorEvent:
    epoch: int
    gen: int
    reason: Literal["quota", "timeout", "error", "content_filter"]


@dataclass(frozen=True, slots=True)
class TtsChunkEvent:
    epoch: int
    gen: int
    clause_index: int
    pcm: bytes


@dataclass(frozen=True, slots=True)
class TtsClauseDoneEvent:
    epoch: int
    gen: int
    clause_index: int


@dataclass(frozen=True, slots=True)
class TtsAllDoneEvent:
    epoch: int
    gen: int


@dataclass(frozen=True, slots=True)
class TtsErrorEvent:
    epoch: int
    gen: int
    message: str


@dataclass(frozen=True, slots=True)
class PersistDoneEvent:
    epoch: int
    gen: int
    turn_seq: int


@dataclass(frozen=True, slots=True)
class PersistFailedEvent:
    epoch: int
    gen: int
    stale_epoch: bool
    error: str


@dataclass(frozen=True, slots=True)
class TurnGateFiredEvent:
    epoch: int
    gate_token: int


@dataclass(frozen=True, slots=True)
class DoneSpeakingTimeoutEvent:
    epoch: int
    commit_token: int


@dataclass(frozen=True, slots=True)
class BargeInConfirmTimerEvent:
    epoch: int
    gen: int
    vad_token: int


@dataclass(frozen=True, slots=True)
class PlaybackFallbackTimerEvent:
    epoch: int
    gen: int


@dataclass(frozen=True, slots=True)
class ClockTickEvent:
    epoch: int


@dataclass(frozen=True, slots=True)
class StaleEpochDetectedEvent:
    epoch: int


RuntimeEvent = (
    SessionStartEvent
    | ClientVadEvent
    | ClientPlaybackEvent
    | ClientInterruptEvent
    | ClientDoneSpeakingEvent
    | ClientTextAnswerEvent
    | ClientEndEvent
    | ClientMetricsEvent
    | ClientDisconnectedEvent
    | SttSpeechStartEvent
    | SttTranscriptEvent
    | SttErrorEvent
    | SttClosedEvent
    | LlmDeltaEvent
    | LlmDoneEvent
    | LlmErrorEvent
    | TtsChunkEvent
    | TtsClauseDoneEvent
    | TtsAllDoneEvent
    | TtsErrorEvent
    | PersistDoneEvent
    | PersistFailedEvent
    | TurnGateFiredEvent
    | DoneSpeakingTimeoutEvent
    | BargeInConfirmTimerEvent
    | PlaybackFallbackTimerEvent
    | ClockTickEvent
    | StaleEpochDetectedEvent
)

GEN_SCOPED_EVENTS = (
    ClientPlaybackEvent,
    ClientInterruptEvent,
    LlmDeltaEvent,
    LlmDoneEvent,
    LlmErrorEvent,
    TtsChunkEvent,
    TtsClauseDoneEvent,
    TtsAllDoneEvent,
    TtsErrorEvent,
    PersistDoneEvent,
    PersistFailedEvent,
    BargeInConfirmTimerEvent,
    PlaybackFallbackTimerEvent,
)
