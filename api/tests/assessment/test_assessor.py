"""Tests for GroqAssessor: combined call, validator retry->drop, sequential 413 fallback, quota."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from pydantic import SecretStr
from pydantic_ai import ModelHTTPError
from pydantic_ai.messages import ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.models.test import TestModel
from pydantic_ai.profiles.openai import OpenAIJsonSchemaTransformer

from app.assessment.assessor import ASSESSOR_PROMPT_VERSION, AssessmentDraft, GroqAssessor
from app.config import Settings
from app.core.ports import LlmUnavailable, Provider
from app.core.types import Cursor, Report, TurnRecord
from app.interview.sample import load_sample


def _scripted_turns() -> list[TurnRecord]:
    return [
        TurnRecord(
            seq=1,
            role="interviewer",
            text="Walk me through the Kafka payment settlement rebuild at KaveriPay.",
            spoken_text="Walk me through the Kafka payment settlement rebuild at KaveriPay.",
            topic_id="T3",
            latency={"server_total_ms": 850.0, "ear_to_ear_ms": 1150.0},
        ),
        TurnRecord(
            seq=2,
            role="candidate",
            text=(
                "I owned the Kafka consumer rebuild on 32-partition settlement topics. "
                "I batched database writes and added a dead-letter retry queue with "
                "exponential backoff, cutting end-to-end lag from four minutes forty "
                "seconds to twenty-two seconds. I chose at-least-once delivery with "
                "idempotency keys over exactly-once transactions to avoid broker "
                "throughput overhead."
            ),
            topic_id="T3",
            segment_ids=["s1", "s2"],
            audio_ms=18_000,
        ),
        TurnRecord(
            seq=3,
            role="interviewer",
            text=(
                "At KaveriPay how did you handle Kubernetes rollouts and Redis cache invalidation?"
            ),
            spoken_text=(
                "At KaveriPay how did you handle Kubernetes rollouts and Redis cache invalidation?"
            ),
            topic_id="T1",
            latency={"server_total_ms": 920.0, "ear_to_ear_ms": 1300.0},
        ),
        TurnRecord(
            seq=4,
            role="candidate",
            text=(
                "For Redis I built a read-through cache for merchant routing rules and "
                "invalidated keys on merchant updates via Kafka events, bringing p99 "
                "lookup down from sixty-eight milliseconds to nine milliseconds. On "
                "Kubernetes we never configured Horizontal Pod Autoscaling in production "
                "and mostly ran basic Helm upgrades."
            ),
            topic_id="T1",
            segment_ids=["s3", "s4"],
            audio_ms=16_000,
        ),
    ]


def _good_assessment_args(req_ids: list[str] | None = None) -> dict[str, Any]:
    all_items = {
        "R1": {
            "req_id": "R1",
            "checks": [
                {
                    "name": "own_actions",
                    "evidence": [
                        {
                            "turn_seq": 2,
                            "quote": (
                                "I owned the Kafka consumer rebuild on 32-partition "
                                "settlement topics"
                            ),
                        }
                    ],
                    "met": True,
                },
                {
                    "name": "mechanism",
                    "evidence": [
                        {
                            "turn_seq": 2,
                            "quote": "added a dead-letter retry queue with exponential backoff",
                        }
                    ],
                    "met": True,
                },
                {
                    "name": "result",
                    "evidence": [
                        {
                            "turn_seq": 2,
                            "quote": (
                                "cutting end-to-end lag from four minutes forty seconds "
                                "to twenty-two seconds"
                            ),
                        }
                    ],
                    "met": True,
                },
                {
                    "name": "judgement",
                    "evidence": [
                        {
                            "turn_seq": 2,
                            "quote": (
                                "chose at-least-once delivery with idempotency keys "
                                "over exactly-once transactions"
                            ),
                        }
                    ],
                    "met": True,
                },
            ],
            "not_assessable": None,
            "strength_note": (
                "Owned consumer rebuild with retry queue, verified lag drop, "
                "and delivery trade-off."
            ),
            "gap_note": None,
            "stronger_answer_outline": None,
            "drill": None,
        },
        "R2": {
            "req_id": "R2",
            "checks": [
                {"name": "own_actions", "evidence": [], "met": False},
                {"name": "mechanism", "evidence": [], "met": False},
                {"name": "result", "evidence": [], "met": False},
                {"name": "judgement", "evidence": [], "met": False},
            ],
            "not_assessable": None,
            "strength_note": None,
            "gap_note": (
                "Missing own_actions, mechanism, and result on production "
                "Kubernetes HPA and probes."
            ),
            "stronger_answer_outline": (
                "Start from your Helm deployments at KaveriPay, specify readiness probes "
                "and HPA triggers, and add [your metric] for rollout safety."
            ),
            "drill": (
                "Explain one readiness-probe check and HPA scaling threshold "
                "for your KaveriPay service."
            ),
        },
        "R3": {
            "req_id": "R3",
            "checks": [
                {
                    "name": "own_actions",
                    "evidence": [
                        {
                            "turn_seq": 4,
                            "quote": (
                                "For Redis I built a read-through cache for merchant routing rules"
                            ),
                        }
                    ],
                    "met": True,
                },
                {
                    "name": "mechanism",
                    "evidence": [
                        {
                            "turn_seq": 4,
                            "quote": "invalidated keys on merchant updates via Kafka events",
                        }
                    ],
                    "met": True,
                },
                {
                    "name": "result",
                    "evidence": [
                        {
                            "turn_seq": 4,
                            "quote": (
                                "bringing p99 lookup down from sixty-eight milliseconds "
                                "to nine milliseconds"
                            ),
                        }
                    ],
                    "met": True,
                },
                {"name": "judgement", "evidence": [], "met": False},
            ],
            "not_assessable": None,
            "strength_note": "Built event-invalidated Redis cache with measured p99 latency drop.",
            "gap_note": "Missing judgement on cache stampede or stale-read trade-offs.",
            "stronger_answer_outline": (
                "Keep your Kafka invalidation example and add how you bound stale reads "
                "with [your TTL] and single-flight locking."
            ),
            "drill": "Name your Redis TTL and one safeguard against a cold-cache stampede.",
        },
        "R4": {
            "req_id": "R4",
            "checks": [
                {"name": "own_actions", "evidence": [], "met": False},
                {"name": "mechanism", "evidence": [], "met": False},
                {"name": "result", "evidence": [], "met": False},
                {"name": "judgement", "evidence": [], "met": False},
            ],
            "not_assessable": "not_asked",
            "strength_note": None,
            "gap_note": (
                "Missing mechanism and result on PostgreSQL indexing and PgBouncer pooling."
            ),
            "stronger_answer_outline": (
                "Walk through your KaveriPay composite partial indexes and PgBouncer pool sizing."
            ),
            "drill": (
                "Explain one composite partial index you added and how you verified CPU dropped."
            ),
        },
        "R5": {
            "req_id": "R5",
            "checks": [],
            "not_assessable": "not_asked",
            "strength_note": None,
            "gap_note": None,
            "stronger_answer_outline": None,
            "drill": None,
        },
        "R6": {
            "req_id": "R6",
            "checks": [],
            "not_assessable": "not_asked",
            "strength_note": None,
            "gap_note": None,
            "stronger_answer_outline": None,
            "drill": None,
        },
    }
    wanted = req_ids if req_ids is not None else list(all_items.keys())
    return {"requirements": [all_items[rid] for rid in wanted]}


def test_assessment_draft_schema_is_strict_json_compatible() -> None:
    transformer = OpenAIJsonSchemaTransformer(AssessmentDraft.model_json_schema(), strict=True)
    transformer.walk()
    assert transformer.is_strict_compatible is True


@pytest.mark.asyncio
async def test_assessor_combined_call_happy_path() -> None:
    _, _, plan = load_sample()
    turns = _scripted_turns()
    cursor = Cursor(asked_topic_ids=["T1", "T3"], active_elapsed_s=120.0)
    calls = 0

    def handler(messages: Any, info: AgentInfo) -> ModelResponse:
        nonlocal calls
        calls += 1
        tool_name = info.output_tools[0].name
        return ModelResponse(
            parts=[ToolCallPart(tool_name=tool_name, args=_good_assessment_args())]
        )

    assessor = GroqAssessor(model=FunctionModel(handler))
    report = await assessor.assess(plan, turns, cursor=cursor)

    assert isinstance(report, Report)
    assert calls == 1  # ONE combined call for all topics
    assert report.verified_ratio == 1.0
    assert report.prompt_version == ASSESSOR_PROMPT_VERSION

    by_id = {r.req_id: r for r in report.requirements}
    assert (by_id["R1"].status, by_id["R1"].level) == ("demonstrated", 4)
    assert (by_id["R2"].status, by_id["R2"].level) == ("not_demonstrated", 1)
    assert (by_id["R3"].status, by_id["R3"].level) == ("demonstrated", 3)
    assert (by_id["R5"].status, by_id["R5"].level) == ("not_assessed", None)
    assert (by_id["R6"].status, by_id["R6"].level) == ("not_assessed", None)


@pytest.mark.asyncio
async def test_assessor_validator_retries_on_negation_flip_then_succeeds() -> None:
    _, _, plan = load_sample()
    turns = _scripted_turns()
    bad_args = _good_assessment_args()
    # Inject a negation-flipped quote on R2 ("we never configured Horizontal Pod Autoscaling...")
    bad_args["requirements"][1]["checks"][1] = {
        "name": "mechanism",
        "evidence": [
            {
                "turn_seq": 4,
                "quote": "configured Horizontal Pod Autoscaling in production and mostly ran",
            }
        ],
        "met": True,
    }
    good_args = _good_assessment_args()

    attempts = 0
    retry_prompts: list[str] = []

    def handler(messages: Any, info: AgentInfo) -> ModelResponse:
        nonlocal attempts
        attempts += 1
        tool_name = info.output_tools[0].name
        if attempts == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=bad_args)])
        retry_prompts.append(
            " ".join(str(getattr(p, "content", "")) for m in messages for p in m.parts)
        )
        return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=good_args)])

    report = await GroqAssessor(model=FunctionModel(handler)).assess(plan, turns)
    assert attempts == 2
    assert report.verified_ratio == 1.0
    assert "negation_omitted" in retry_prompts[0]
    by_id = {r.req_id: r for r in report.requirements}
    assert (by_id["R2"].status, by_id["R2"].level) == ("not_demonstrated", 1)


@pytest.mark.asyncio
async def test_assessor_validator_drops_bad_quotes_after_retry_and_flips_check_unmet() -> None:
    _, _, plan = load_sample()
    turns = _scripted_turns()
    # R3 has 2 valid quotes (own_actions, mechanism) + 1 forged quote (result) on BOTH attempts
    persistent_bad = _good_assessment_args()
    persistent_bad["requirements"][2]["checks"][2] = {
        "name": "result",
        "evidence": [
            {
                "turn_seq": 4,
                "quote": "cut redis lookup latency to one millisecond globally",
            }
        ],
        "met": True,
    }

    attempts = 0

    def handler(messages: Any, info: AgentInfo) -> ModelResponse:
        nonlocal attempts
        attempts += 1
        tool_name = info.output_tools[0].name
        return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=persistent_bad)])

    report = await GroqAssessor(model=FunctionModel(handler)).assess(plan, turns)

    assert attempts == 2  # initial + 1 ModelRetry, then drops failing quote instead of crashing
    by_id = {r.req_id: r for r in report.requirements}
    r3_checks = {c.name: c for c in by_id["R3"].checks}
    assert r3_checks["own_actions"].met is True
    assert r3_checks["mechanism"].met is True
    assert r3_checks["result"].met is False
    assert r3_checks["result"].evidence == []
    # Level dropped from 3 -> 2 (partial) because result check lost its unverified quote!
    assert (by_id["R3"].status, by_id["R3"].level) == ("partial", 2)
    # 6 of 7 proposed quotes verified
    assert report.verified_ratio == round(6 / 7, 3)


@pytest.mark.asyncio
async def test_assessor_with_test_model_drops_dummy_quotes_cleanly() -> None:
    _, _, plan = load_sample()
    turns = _scripted_turns()
    report = await GroqAssessor(model=TestModel()).assess(plan, turns)
    assert isinstance(report, Report)
    for req in report.requirements:
        for chk in req.checks:
            assert chk.met is False
            assert chk.evidence == []


@pytest.mark.asyncio
async def test_assessor_falls_back_to_sequential_per_topic_on_413_size_error() -> None:
    _, _, plan = load_sample()
    turns = _scripted_turns()
    settings = Settings(
        _env_file=None,
        groq_api_key=SecretStr("test-key"),
        llm_offline_order=["groq-gpt-oss-120b"],
        ticket_secret=SecretStr("dev-ticket"),
        status_token=SecretStr("dev-status"),
    )

    topic_prompts: list[str] = []

    @asynccontextmanager
    async def factory(
        provider: str, max_tokens: int, temperature: float, headers: dict[str, str]
    ) -> AsyncIterator[FunctionModel]:
        headers["x-ratelimit-remaining-tokens"] = "6000"

        def handler(messages: Any, info: AgentInfo) -> ModelResponse:
            prompt_text = str(messages[-1].parts[0].content)
            # Reject combined prompt (contains all 3 topics / R1..R6) with HTTP 413
            if "R1" in prompt_text and "R2" in prompt_text and "R5" in prompt_text:
                raise ModelHTTPError(status_code=413, model_name=provider, body="request too large")
            topic_prompts.append(prompt_text)
            tool_name = info.output_tools[0].name
            rids = [r.id for r in plan.requirements if f'id="{r.id}"' in prompt_text]
            return ModelResponse(
                parts=[ToolCallPart(tool_name=tool_name, args=_good_assessment_args(rids))]
            )

        yield FunctionModel(handler)

    assessor = GroqAssessor(settings=settings, model_factory=factory)
    report = await assessor.assess(plan, turns)

    # Sequential fallback ran per topic (T1, T2, T3 — or only topics with requirements)
    assert len(topic_prompts) == len(plan.topics)
    by_id = {r.req_id: r for r in report.requirements}
    assert (by_id["R1"].status, by_id["R1"].level) == ("demonstrated", 4)
    assert (by_id["R3"].status, by_id["R3"].level) == ("demonstrated", 3)
    assert (by_id["R5"].status, by_id["R5"].level) == ("not_assessed", None)


@pytest.mark.asyncio
async def test_assessor_raises_llm_unavailable_when_quota_exhausted() -> None:
    _, _, plan = load_sample()
    turns = _scripted_turns()

    class _ZeroLedger:
        async def try_reserve(
            self, provider: Provider, *, requests: int = 1, tokens: int = 0
        ) -> bool:
            return False

        async def record(
            self, provider: Provider, *, requests: int = 0, tokens: int = 0, units: int = 0
        ) -> None:
            return None

    settings = Settings(
        _env_file=None,
        groq_api_key=SecretStr("test-key"),
        ticket_secret=SecretStr("dev-ticket"),
        status_token=SecretStr("dev-status"),
    )
    assessor = GroqAssessor(ledger=_ZeroLedger(), settings=settings)
    with pytest.raises(LlmUnavailable) as exc_info:
        await assessor.assess(plan, turns)
    assert exc_info.value.reason == "quota"


@pytest.mark.asyncio
async def test_assessor_empty_transcript_returns_all_not_assessed_without_llm() -> None:
    _, _, plan = load_sample()

    def should_not_be_called(messages: Any, info: AgentInfo) -> ModelResponse:
        raise AssertionError("LLM should not be called when there are no candidate turns")

    report = await GroqAssessor(model=FunctionModel(should_not_be_called)).assess(plan, [])
    assert report.headline.not_assessed == len(plan.requirements)
    assert report.headline.demonstrated == 0
    assert report.verified_ratio is None


@pytest.mark.asyncio
async def test_assessor_omitted_req_not_assessed_and_long_transcript_sequential() -> None:
    _, _, plan = load_sample()
    turns = _scripted_turns()

    # 1. Omitting R1 even after retry must yield not_assessed (never penalized as level 1)
    partial_args = _good_assessment_args(["R2", "R3", "R4", "R5", "R6"])

    def omit_handler(messages: Any, info: AgentInfo) -> ModelResponse:
        tool_name = info.output_tools[0].name
        return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=partial_args)])

    rep1 = await GroqAssessor(model=FunctionModel(omit_handler)).assess(plan, turns)
    by_id1 = {r.req_id: r for r in rep1.requirements}
    assert (by_id1["R1"].status, by_id1["R1"].level) == ("not_assessed", None)

    # 2. Long transcript (>5.8K combined) automatically switches to sequential per-topic calls
    #    without silently dropping late T3 answers.
    filler = (
        "In production we monitored consumer throughput, partition balance, and database "
        "connection pool utilization across peak settlement traffic windows. "
    ) * 35
    long_turns = [
        TurnRecord(seq=1, role="interviewer", text="Q1", spoken_text="Q1", topic_id="T1"),
        TurnRecord(seq=2, role="candidate", text=filler, topic_id="T1", audio_ms=20_000),
        TurnRecord(seq=3, role="interviewer", text="Q2", spoken_text="Q2", topic_id="T2"),
        TurnRecord(seq=4, role="candidate", text=filler, topic_id="T2", audio_ms=20_000),
        TurnRecord(seq=5, role="interviewer", text="Q3", spoken_text="Q3", topic_id="T3"),
        TurnRecord(
            seq=6,
            role="candidate",
            text=(
                filler
                + " LATE_T3_MARKER I owned the Kafka consumer rebuild on 32-partition topics."
            ),
            topic_id="T3",
            audio_ms=20_000,
        ),
    ]
    seen_prompts: list[str] = []

    def seq_handler(messages: Any, info: AgentInfo) -> ModelResponse:
        prompt_text = str(messages[-1].parts[0].content)
        seen_prompts.append(prompt_text)
        tool_name = info.output_tools[0].name
        rids = [r.id for r in plan.requirements if f'id="{r.id}"' in prompt_text]
        return ModelResponse(
            parts=[
                ToolCallPart(
                    tool_name=tool_name,
                    args={
                        "requirements": [
                            {
                                "req_id": rid,
                                "checks": [],
                                "not_assessable": None,
                                "strength_note": None,
                                "gap_note": None,
                                "stronger_answer_outline": None,
                                "drill": None,
                            }
                            for rid in rids
                        ]
                    },
                )
            ]
        )

    await GroqAssessor(model=FunctionModel(seq_handler)).assess(plan, long_turns)
    assert len(seen_prompts) == len(plan.topics)
    assert any("LATE_T3_MARKER" in p and 'id="R1"' in p for p in seen_prompts)
