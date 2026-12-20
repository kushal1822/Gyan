"""Shared Neon dev DB helpers for owned service and route tests."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.types import EvidenceItem, InterviewPlan, Requirement, Topic
from app.db import create_db_engine, create_session_factory


def load_dev_db_url() -> str:
    """Read DATABASE_URL from the local runtime config without exposing it."""
    settings = Settings()
    raw = settings.database_url.get_secret_value().strip()
    if not raw:
        raise RuntimeError("DATABASE_URL is not configured for integration tests.")
    return raw


def make_test_settings(**overrides: object) -> Settings:
    defaults: dict[str, object] = {
        "_env_file": None,
        "env": "development",
        "gnani_api_key": SecretStr("test-gnani"),
        "groq_api_key": SecretStr("test-groq"),
        "database_url": SecretStr(""),
        "ticket_secret": SecretStr("test-ticket-secret-value"),
        "status_token": SecretStr("test-status-token-value"),
        "allowed_origins": ["http://localhost:3000"],
        # Route tests patch the parser in this process; a child process wouldn't see it.
        # Production refuses that, so production settings keep the child process.
        "resume_parse_isolated": overrides.get("env") == "production",
    }
    defaults.update(overrides)
    return Settings(**defaults)  # type: ignore[arg-type]


@asynccontextmanager
async def neon_session_factory() -> AsyncIterator[
    tuple[AsyncEngine, async_sessionmaker[AsyncSession]]
]:
    engine = create_db_engine(load_dev_db_url(), pool_size=4, max_overflow=4)
    factory = create_session_factory(engine)
    try:
        yield engine, factory
    finally:
        await engine.dispose()


def make_sample_plan(role_title: str = "Senior Backend Engineer") -> InterviewPlan:
    return InterviewPlan(
        role_title=role_title,
        requirements=[
            Requirement(
                id="R1",
                text="Distributed caching with Redis",
                jd_quote="Experience scaling Redis caches in production",
                priority="must",
            ),
            Requirement(
                id="R2",
                text="Kubernetes deployments",
                jd_quote="Operate microservices on Kubernetes",
                priority="nice",
            ),
        ],
        evidence_map=[
            EvidenceItem(
                req_id="R1",
                resume_quote="Cut API p95 by 40% with Redis read-through caching",
                status="strong_claim",
            ),
            EvidenceItem(
                req_id="R2",
                resume_quote=None,
                status="not_in_resume",
            ),
        ],
        topics=[
            Topic(
                id="T1",
                name="Redis caching architecture",
                requirement_ids=["R1"],
                weight=2,
                applicable_checks=["own_actions", "mechanism", "result"],
                anchors={
                    "1": "Mentions Redis vaguely",
                    "2": "Describes basic cache setup",
                    "3": "Explains eviction and invalidation clearly",
                    "4": "Covers failure modes and measured impact",
                },
                opening_question=(
                    "SECRET_EXACT_Q1: Walk me through how you designed the Redis cache."
                ),
                probe_angles=["invalidation", "stampede", "metrics"],
                budget_s=150,
                max_followups=2,
                question_kind="open",
            ),
            Topic(
                id="T2",
                name="Container orchestration",
                requirement_ids=["R2"],
                weight=1,
                applicable_checks=["mechanism", "judgement"],
                anchors={
                    "1": "No orchestration exposure",
                    "2": "Basic container concepts",
                    "3": "Handles rollouts and probes",
                    "4": "Operates multi-zone clusters",
                },
                opening_question=(
                    "SECRET_EXACT_Q2: How would you handle a bad rollout on Kubernetes?"
                ),
                probe_angles=["probes", "rollback", "quotas"],
                budget_s=120,
                max_followups=2,
                question_kind="open",
            ),
        ],
        keyterms=["Redis", "Kubernetes", "PostgreSQL"],
        candidate_brief=(
            "Backend engineer who built high-throughput APIs. Focuses on Python and caching."
        ),
        jd_digest="Hiring a backend engineer for Python services, Redis caching, and Kubernetes.",
        source="sample",
    )
