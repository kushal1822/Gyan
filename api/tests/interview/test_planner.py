"""Tests for the interview planner: validator retry, fallback, budgets, ordering, and schema."""

from __future__ import annotations

import re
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

from app.config import Settings
from app.core.ports import Provider
from app.core.types import InterviewPlan
from app.interview.documents import redact_contacts
from app.interview.planner import PlanDraft, build_plan, fallback_plan
from app.interview.sample import load_sample


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", text.lower())).strip()


def _valid_plan_draft_args(resume_text: str, jd_text: str) -> dict[str, Any]:
    """Build a valid PlanDraft payload with intentionally scrambled topic order & budgets."""
    return {
        "role_title": "Senior Backend Engineer (Platform & Payments)",
        "requirements": [
            {
                "id": "R1",
                "text": "Operate Kafka pipelines at scale",
                "jd_quote": (
                    "Design and operate event-driven systems with Apache Kafka at production scale"
                ),
                "priority": "must",
            },
            {
                "id": "R2",
                "text": "Operate Kubernetes in production",
                "jd_quote": "Operate Kubernetes in production with Horizontal Pod Autoscaling",
                "priority": "must",
            },
            {
                "id": "R3",
                "text": "Own 24/7 production on-call rotations",
                "jd_quote": "Own 24/7 production on-call rotations, SLO alerting thresholds",
                "priority": "must",
            },
            {
                "id": "R4",
                "text": "Mentor junior engineers",
                "jd_quote": "Mentor junior engineers through code reviews",
                "priority": "nice",
            },
        ],
        "evidence_map": [
            {
                "req_id": "R1",
                "resume_quote": "Owned the payments settlement event pipeline on Apache Kafka",
                "status": "strong_claim",
            },
            {
                "req_id": "R2",
                "resume_quote": "Deployed backend services to Kubernetes with Helm charts",
                "status": "weak_claim",
            },
            {
                "req_id": "R3",
                "resume_quote": None,
                "status": "not_in_resume",
            },
            {
                "req_id": "R4",
                "resume_quote": None,
                "status": "not_in_resume",
            },
        ],
        # Deliberately out of order (flagship first, not_in_resume second, weak_claim third)
        # to verify deterministic ordering in code.
        "topics": [
            {
                "id": "T1",
                "name": "Kafka Settlement Pipeline at KaveriPay",
                "requirement_ids": ["R1"],
                "weight": 2,
                "applicable_checks": ["own_actions", "mechanism", "result", "judgement"],
                "anchors": {
                    "level_1": "Names Kafka without concrete lag causes or own changes.",
                    "level_2": "Describes consumer lag without explaining retry mechanism.",
                    "level_3": "Explains personal Kafka batching and retry changes with results.",
                    "level_4": (
                        "Covers implementation, verified results, and poison-message trade-offs."
                    ),
                },
                "opening_question": (
                    "Walk me through the Kafka payment settlement pipeline at KaveriPay. "
                    "What did you personally own?"
                ),
                "probe_angles": [
                    "consumer batching",
                    "poison-message isolation",
                    "lag measurement",
                ],
                "budget_s": 50,
                "max_followups": 2,
                "question_kind": "open",
            },
            {
                "id": "T2",
                "name": "Production On-Call Ownership",
                "requirement_ids": ["R3", "R4"],
                "weight": 2,
                "applicable_checks": ["own_actions", "mechanism", "result", "judgement"],
                "anchors": {
                    "level_1": "Gives vague on-call advice with no incident example.",
                    "level_2": "Describes a support issue without root cause or follow-up.",
                    "level_3": "Explains personal incident triage, root cause, and lasting fix.",
                    "level_4": "Adds SLO alerting trade-offs and blameless postmortem leadership.",
                },
                "opening_question": (
                    "This role owns 24/7 production on-call rotations. "
                    "Tell me about an outage you helped triage."
                ),
                "probe_angles": ["alerting signals", "root cause analysis", "postmortem follow-up"],
                "budget_s": 50,
                "max_followups": 2,
                "question_kind": "open",
            },
            {
                "id": "T3",
                "name": "Kubernetes Deployments at KaveriPay",
                "requirement_ids": ["R2"],
                "weight": 2,
                "applicable_checks": ["own_actions", "mechanism", "result", "judgement"],
                "anchors": {
                    "level_1": "Mentions Helm without readiness probes or rollout details.",
                    "level_2": "Describes staging deploys without production scaling details.",
                    "level_3": "Explains own Helm rollout safeguards and HPA metrics in prod.",
                    "level_4": (
                        "Covers rollout safety, autoscaling limits, and rollback trade-offs."
                    ),
                },
                "opening_question": (
                    "At KaveriPay you deployed services to Kubernetes with Helm. "
                    "How did you keep rollouts safe?"
                ),
                "probe_angles": ["readiness probes", "HPA tuning", "rollback failure modes"],
                "budget_s": 50,
                "max_followups": 2,
                "question_kind": "open",
            },
        ],
        "keyterms": ["Kafka", "Kubernetes", "KaveriPay", "PgBouncer", "Café\nTerm", "Kafka"],
        "candidate_brief": (
            "Rohan Deshmukh is a backend engineer at KaveriPay with Kafka and Postgres "
            "experience (reach at rohan@example.com). His Kubernetes rollout depth and "
            "on-call ownership remain open questions."
        ),
        "jd_digest": (
            "VerveLedger Technologies seeks a Senior Backend Engineer to operate Kafka "
            "pipelines, run Kubernetes in production, design Redis caching, tune PostgreSQL, "
            "and own 24/7 on-call rotations."
        ),
    }


def test_plan_draft_schema_is_strict_json_compatible() -> None:
    transformer = OpenAIJsonSchemaTransformer(PlanDraft.model_json_schema(), strict=True)
    transformer.walk()
    assert transformer.is_strict_compatible is True


@pytest.mark.asyncio
async def test_build_plan_orders_topics_normalizes_budgets_keyterms_and_redacts_brief() -> None:
    resume_text, jd_text, _ = load_sample()
    payload = _valid_plan_draft_args(resume_text, jd_text)

    def handler(messages: Any, info: AgentInfo) -> ModelResponse:
        tool_name = info.output_tools[0].name
        return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=payload)])

    plan = await build_plan(
        resume_text,
        jd_text,
        {"duration_min": 8, "focus": []},
        model=FunctionModel(handler),
    )

    assert isinstance(plan, InterviewPlan)
    assert plan.source == "llm"
    assert len(plan.topics) == 3

    # Budgets rescaled to ~80% of 8 min (384s)
    assert 370 <= sum(t.budget_s for t in plan.topics) <= 398

    # Topic order: must+weak_claim (R2), must+not_in_resume (R3), flagship (R1)
    assert plan.topics[0].requirement_ids == ["R2"]
    assert "R3" in plan.topics[1].requirement_ids
    assert plan.topics[2].requirement_ids == ["R1"]
    assert [t.id for t in plan.topics] == ["T1", "T2", "T3"]

    # Anchors converted to "1".."4"
    for topic in plan.topics:
        assert set(topic.anchors.keys()) == {"1", "2", "3", "4"}

    # Keyterms sanitized: ASCII, no newlines, deduplicated, <=40
    assert len(plan.keyterms) <= 40
    assert all(k.isascii() and "\n" not in k for k in plan.keyterms)
    assert [k.lower() for k in plan.keyterms].count("kafka") == 1

    # Candidate brief redacted defensively
    assert "rohan@example.com" not in plan.candidate_brief
    assert redact_contacts(plan.candidate_brief) == plan.candidate_brief


@pytest.mark.asyncio
async def test_build_plan_validator_retries_once_on_bad_quote_then_succeeds() -> None:
    resume_text, jd_text, _ = load_sample()
    good_payload = _valid_plan_draft_args(resume_text, jd_text)
    bad_payload = _valid_plan_draft_args(resume_text, jd_text)
    bad_payload["requirements"][0]["jd_quote"] = "Totally invented JD requirement not present"
    bad_payload["evidence_map"][0]["resume_quote"] = "Invented resume claim about Spark"

    seen_retry_messages: list[str] = []
    attempts = 0

    def handler(messages: Any, info: AgentInfo) -> ModelResponse:
        nonlocal attempts
        attempts += 1
        tool_name = info.output_tools[0].name
        if attempts == 1:
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=bad_payload)])
        # Verify the retry prompt specifically names the failing quotes
        retry_text = " ".join(str(getattr(p, "content", "")) for m in messages for p in m.parts)
        seen_retry_messages.append(retry_text)
        return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=good_payload)])

    plan = await build_plan(
        resume_text,
        jd_text,
        {"duration_min": 8, "focus": []},
        model=FunctionModel(handler),
    )

    assert attempts == 2
    assert plan.source == "llm"
    assert seen_retry_messages
    assert "R1" in seen_retry_messages[0]
    assert "jd_quote" in seen_retry_messages[0] or "resume_quote" in seen_retry_messages[0]


@pytest.mark.asyncio
async def test_build_plan_validator_fails_twice_falls_back_to_deterministic_plan() -> None:
    resume_text, jd_text, _ = load_sample()
    bad_payload = _valid_plan_draft_args(resume_text, jd_text)
    bad_payload["requirements"][0]["jd_quote"] = "Completely forged quote"

    attempts = 0

    def handler(messages: Any, info: AgentInfo) -> ModelResponse:
        nonlocal attempts
        attempts += 1
        tool_name = info.output_tools[0].name
        return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=bad_payload)])

    plan = await build_plan(
        resume_text,
        jd_text,
        {"duration_min": 8, "focus": ["Redis"]},
        model=FunctionModel(handler),
    )

    assert attempts == 2
    assert plan.source == "fallback"
    assert len(plan.topics) == 3
    norm_jd = _norm(jd_text)
    norm_resume = _norm(resume_text)
    for req in plan.requirements:
        assert _norm(req.jd_quote) in norm_jd
    for ev in plan.evidence_map:
        if ev.resume_quote is not None:
            assert _norm(ev.resume_quote) in norm_resume


@pytest.mark.asyncio
async def test_build_plan_with_test_model_triggers_retry_and_fallback() -> None:
    resume_text, jd_text, _ = load_sample()
    plan = await build_plan(
        resume_text,
        jd_text,
        {"duration_min": 5, "focus": []},
        model=TestModel(),
    )
    assert plan.source == "fallback"
    assert len(plan.topics) == 2


@pytest.mark.asyncio
async def test_build_plan_quota_exhausted_returns_fallback_plan() -> None:
    resume_text, jd_text, _ = load_sample()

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
        groq_api_key=SecretStr("unused-key"),
        ticket_secret=SecretStr("dev-ticket"),
        status_token=SecretStr("dev-status"),
    )
    plan = await build_plan(
        resume_text,
        jd_text,
        {"duration_min": 10, "focus": []},
        ledger=_ZeroLedger(),
        settings=settings,
    )
    assert plan.source == "fallback"
    assert len(plan.topics) == 4


@pytest.mark.parametrize(
    ("duration_min", "expected_topics"),
    [(3, 2), (5, 2), (8, 3), (10, 4)],
)
def test_fallback_plan_topic_counts_budgets_and_invariants(
    duration_min: int, expected_topics: int
) -> None:
    resume_text, jd_text, _ = load_sample()
    plan = fallback_plan(resume_text, jd_text, {"duration_min": duration_min, "focus": ["Redis"]})

    assert plan.source == "fallback"
    assert len(plan.topics) == expected_topics
    target = round(duration_min * 60 * 0.80)
    assert abs(sum(t.budget_s for t in plan.topics) - target) <= 5

    norm_jd = _norm(jd_text)
    norm_resume = _norm(resume_text)
    assert 1 <= len(plan.requirements) <= 8
    for req in plan.requirements:
        assert _norm(req.jd_quote) in norm_jd
    for ev in plan.evidence_map:
        if ev.status == "not_in_resume":
            assert ev.resume_quote is None
        else:
            assert ev.resume_quote is not None
            assert _norm(ev.resume_quote) in norm_resume

    for topic in plan.topics:
        assert len(topic.opening_question.split()) <= 30
        assert len(topic.probe_angles) == 3
        assert set(topic.anchors.keys()) == {"1", "2", "3", "4"}
        assert topic.question_kind in ("open", "short")

    assert len(plan.keyterms) <= 40
    assert all(k.isascii() and "\n" not in k for k in plan.keyterms)
    assert len(plan.jd_digest.split()) <= 60
    assert redact_contacts(plan.candidate_brief) == plan.candidate_brief


def test_fallback_plan_bullet_mentioning_plus_does_not_demote_following_must_haves() -> None:
    resume_text, _, _ = load_sample()
    jd = (
        "Backend Engineer\n\n"
        "MUST-HAVE REQUIREMENTS\n"
        "- Operate Apache Kafka event pipelines at scale; Terraform experience is a plus.\n"
        "- Operate Kubernetes clusters in production with autoscaling and readiness probes.\n"
        "- Tune PostgreSQL queries and connection pooling under heavy write concurrency.\n"
    )
    plan = fallback_plan(resume_text, jd, {"duration_min": 5, "focus": []})
    assert all(r.priority == "must" for r in plan.requirements)


@pytest.mark.asyncio
async def test_build_plan_uses_llm_planner_order_20b_first() -> None:
    resume_text, jd_text, _ = load_sample()
    payload = _valid_plan_draft_args(resume_text, jd_text)
    settings = Settings(
        _env_file=None,
        groq_api_key=SecretStr("unused-key"),
        ticket_secret=SecretStr("dev-ticket"),
        status_token=SecretStr("dev-status"),
    )
    assert settings.llm_planner_order == ["groq-gpt-oss-20b", "groq-gpt-oss-120b"]
    assert settings.llm_offline_order == ["groq-gpt-oss-120b", "groq-gpt-oss-20b"]

    tried_happy: list[str] = []

    @asynccontextmanager
    async def happy_factory(
        provider: str, max_tokens: int, temperature: float, headers: dict[str, str]
    ) -> AsyncIterator[FunctionModel]:
        tried_happy.append(provider)

        def handler(messages: Any, info: AgentInfo) -> ModelResponse:
            tool_name = info.output_tools[0].name
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=payload)])

        yield FunctionModel(handler)

    plan = await build_plan(
        resume_text,
        jd_text,
        {"duration_min": 8, "focus": []},
        settings=settings,
        model_factory=happy_factory,
    )
    assert plan.source == "llm"
    assert tried_happy == ["groq-gpt-oss-20b"]

    # If 20B fails, planner falls back to 120B (second in llm_planner_order).
    tried_failover: list[str] = []

    @asynccontextmanager
    async def failover_factory(
        provider: str, max_tokens: int, temperature: float, headers: dict[str, str]
    ) -> AsyncIterator[FunctionModel]:
        tried_failover.append(provider)

        def handler(messages: Any, info: AgentInfo) -> ModelResponse:
            if provider == "groq-gpt-oss-20b":
                raise ModelHTTPError(status_code=500, model_name=provider, body="upstream error")
            tool_name = info.output_tools[0].name
            return ModelResponse(parts=[ToolCallPart(tool_name=tool_name, args=payload)])

        yield FunctionModel(handler)

    plan2 = await build_plan(
        resume_text,
        jd_text,
        {"duration_min": 8, "focus": []},
        settings=settings,
        model_factory=failover_factory,
    )
    assert plan2.source == "llm"
    assert tried_failover == ["groq-gpt-oss-20b", "groq-gpt-oss-120b"]
