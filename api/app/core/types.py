"""Shared domain types (FROZEN contract; change only via the main session). See docs/protocol.md."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

Priority = Literal["must", "nice"]
EvidenceStatus = Literal["strong_claim", "weak_claim", "not_in_resume"]
Check = Literal["own_actions", "mechanism", "result", "judgement"]
QuestionKind = Literal["short", "open"]
PlanSource = Literal["llm", "fallback", "sample"]
SessionStatus = Literal[
    "draft", "planned", "consented", "live", "paused", "analyzing", "ready", "failed", "abandoned"
]
ReportStatus = Literal["pending", "running", "ready", "failed"]
Role = Literal["interviewer", "candidate"]
EchoMode = Literal["headset", "speakers"]
Decision = Literal[
    "greeting",
    "opening",
    "probe",
    "next",
    "wrap",
    "forced_next",
    "forced_wrap",
    "resume",
    "silence_nudge",
    "repeat",
    "blocked",
    "unknown",
]
RequirementStatus = Literal["demonstrated", "partial", "not_demonstrated", "not_assessed"]
Phase = Literal["greeting", "topic", "candidate_questions", "closing", "ended"]


class Requirement(BaseModel):
    id: str  # "R1".."R8"
    text: str
    jd_quote: str  # verbatim from the JD (verified in code)
    priority: Priority


class EvidenceItem(BaseModel):
    req_id: str
    resume_quote: str | None  # verbatim from the résumé (verified in code) or None
    status: EvidenceStatus


class Topic(BaseModel):
    id: str  # "T1".."T4"
    name: str
    requirement_ids: list[str]
    weight: int = 1  # must=2, nice=1
    applicable_checks: list[Check]
    anchors: dict[str, str]  # "1".."4" → ≤20-word role-specific description
    opening_question: str  # spoken, ≤30 words, names the real project/requirement
    probe_angles: list[str]  # 3
    budget_s: int
    max_followups: int = 2
    question_kind: QuestionKind = "open"


class InterviewPlan(BaseModel):
    role_title: str
    requirements: list[Requirement]
    evidence_map: list[EvidenceItem]
    topics: list[Topic]
    keyterms: list[str] = Field(default_factory=list)  # ≤40, ASCII, for Gnani STT
    candidate_brief: str  # 2 sentences, no contact details
    jd_digest: str  # ≤60 words
    source: PlanSource = "llm"


class Cursor(BaseModel):
    phase: Phase = "greeting"
    topic_index: int = 0
    followups_used: int = 0
    topic_started_at_s: float = 0.0  # active-clock seconds when the current topic began
    active_elapsed_s: float = 0.0
    asked_topic_ids: list[str] = Field(default_factory=list)  # opening question delivered
    coverage: dict[str, Literal["asked", "not_asked"]] = Field(default_factory=dict)
    last_question_seq: int | None = None
    last_question_delivered: bool = False
    open_answer_seq: int | None = None
    consecutive_dont_know: int = 0
    llm_calls: int = 0  # live LLM calls started, speculative ones included


class TurnRecord(BaseModel):
    seq: int
    role: Role
    text: str
    spoken_text: str | None = None
    interrupted: bool = False
    delivery_state: str | None = (
        None  # interviewer: generated|playing|heard|interrupted; candidate: open|closed
    )
    topic_id: str | None = None
    decision: Decision | None = None
    segment_ids: list[str] = Field(default_factory=list)
    audio_ms: int | None = None
    latency: dict[str, float | int | str | None] = Field(default_factory=dict)
    created_at: datetime | None = None


class SessionSnapshot(BaseModel):
    """Everything the runtime needs to (re)build a live session from Postgres."""

    id: str
    status: SessionStatus
    epoch: int
    plan: InterviewPlan
    cursor: Cursor
    turns: list[TurnRecord]
    prefs: dict
    echo_mode: EchoMode | None = None
    limit_s: int


class Quote(BaseModel):
    turn_seq: int
    text: str  # rendered from the STORED transcript, never model text
    start: int  # char offsets into the stored candidate turn text
    end: int


class CheckResult(BaseModel):
    name: Check
    met: bool
    evidence: list[Quote] = Field(default_factory=list)


class RequirementResult(BaseModel):
    req_id: str
    text: str
    priority: Priority
    status: RequirementStatus
    level: int | None = None  # 1..4, computed in code; None when not assessed
    checks: list[CheckResult] = Field(default_factory=list)
    strength_note: str | None = None
    gap_note: str | None = None
    stronger_answer_outline: str | None = None
    drill: str | None = None


class Headline(BaseModel):
    demonstrated: int
    partial: int
    not_demonstrated: int
    not_assessed: int
    total: int


class DeliveryMetrics(BaseModel):
    words_per_minute: float | None = None
    talk_ratio: float | None = None  # candidate speaking share of active time
    avg_response_delay_s: float | None = None
    longest_answer_s: float | None = None
    answers: int = 0
    interruptions: int = 0


class Report(BaseModel):
    headline: Headline
    requirements: list[RequirementResult]
    strengths: list[dict]  # {req_id, note, quote: Quote}
    gaps: list[dict]  # {req_id, said: Quote|None, missing_check, outline, drill}
    delivery: DeliveryMetrics
    latency: dict[str, float | int | None] = Field(default_factory=dict)  # p50_ms, p90_ms, n
    verified_ratio: float | None = None
    model: str | None = None
    prompt_version: str | None = None
    notes: list[str] = Field(default_factory=list)  # honesty notes shown to the user
