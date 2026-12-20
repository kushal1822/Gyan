"""Bundled fictional sample persona, JD, and hand-written verified InterviewPlan."""

from __future__ import annotations

from pathlib import Path

from app.core.types import EvidenceItem, InterviewPlan, Requirement, Topic

_DATA_DIR = Path(__file__).resolve().parent / "sample_data"


def _build_sample_plan() -> InterviewPlan:
    return InterviewPlan(
        role_title="Senior Backend Engineer (Platform & Payments)",
        requirements=[
            Requirement(
                id="R1",
                text=(
                    "Operate high-throughput Apache Kafka event pipelines "
                    "with retries and backpressure"
                ),
                jd_quote=(
                    "Design and operate event-driven systems with Apache Kafka at "
                    "production scale, including consumer backpressure, retry semantics, "
                    "and poison-message isolation."
                ),
                priority="must",
            ),
            Requirement(
                id="R2",
                text=(
                    "Run Kubernetes workloads in production with autoscaling "
                    "and zero-downtime rollouts"
                ),
                jd_quote=(
                    "Operate Kubernetes in production with Horizontal Pod Autoscaling, "
                    "readiness probes, and zero-downtime rolling deployments."
                ),
                priority="must",
            ),
            Requirement(
                id="R3",
                text="Design Redis caching with TTL, invalidation, and stampede protection",
                jd_quote=(
                    "Architect distributed caching with Redis, including TTL design, "
                    "cache invalidation strategies, and stale-read or stampede protection."
                ),
                priority="must",
            ),
            Requirement(
                id="R4",
                text="Tune PostgreSQL query performance, indexing, and connection pooling",
                jd_quote=(
                    "Drive PostgreSQL performance tuning, schema indexing, "
                    "and connection pooling under high write concurrency."
                ),
                priority="must",
            ),
            Requirement(
                id="R5",
                text="Own 24/7 production on-call rotations, SLO alerting, and postmortems",
                jd_quote=(
                    "Own 24/7 production on-call rotations, SLO alerting thresholds, "
                    "and blameless incident postmortems with measurable follow-up actions."
                ),
                priority="must",
            ),
            Requirement(
                id="R6",
                text="Mentor junior engineers and lead architecture design reviews",
                jd_quote=(
                    "Mentor junior engineers through code reviews and lead architecture "
                    "design reviews across platform teams."
                ),
                priority="nice",
            ),
        ],
        evidence_map=[
            EvidenceItem(
                req_id="R1",
                resume_quote=(
                    "Owned the payments settlement event pipeline on Apache Kafka "
                    "(32-partition topics, consumer group batching, and a dead-letter retry "
                    "queue with exponential backoff), cutting end-to-end settlement lag from "
                    "4 minutes 40 seconds to 22 seconds at 1,800 events per second."
                ),
                status="strong_claim",
            ),
            EvidenceItem(
                req_id="R2",
                resume_quote=(
                    "Deployed backend services to Kubernetes with Helm charts and Prometheus "
                    "dashboards for staging and routine production releases."
                ),
                status="weak_claim",
            ),
            EvidenceItem(
                req_id="R3",
                resume_quote=(
                    "Introduced a Redis Cluster read-through cache for merchant routing rules, "
                    "lowering p99 lookup latency from 68 ms to 9 ms with a 94% cache hit ratio."
                ),
                status="weak_claim",
            ),
            EvidenceItem(
                req_id="R4",
                resume_quote=(
                    "Tuned PostgreSQL ledger queries with composite partial indexes and PgBouncer "
                    "transaction pooling, reducing checkout database CPU from 78% to 34% during "
                    "peak sale traffic."
                ),
                status="strong_claim",
            ),
            EvidenceItem(
                req_id="R5",
                resume_quote=None,
                status="not_in_resume",
            ),
            EvidenceItem(
                req_id="R6",
                resume_quote=None,
                status="not_in_resume",
            ),
        ],
        topics=[
            Topic(
                id="T1",
                name="Production Kubernetes & Redis Caching at KaveriPay",
                requirement_ids=["R2", "R3"],
                weight=2,
                applicable_checks=["own_actions", "mechanism", "result", "judgement"],
                anchors={
                    "1": (
                        "Names Kubernetes or Redis tools without explaining rollout probes, "
                        "TTLs, or stale reads."
                    ),
                    "2": (
                        "Describes basic Helm deploys or Redis reads but omits ownership "
                        "or failure handling."
                    ),
                    "3": (
                        "Explains own Helm rollout safeguards and Redis invalidation with "
                        "concrete production results."
                    ),
                    "4": (
                        "Covers implementation, verified results, and trade-offs across "
                        "cache consistency and safe rollbacks."
                    ),
                },
                opening_question=(
                    "At KaveriPay you deployed services on Kubernetes with Helm and added a "
                    "Redis routing cache. How did you handle cache invalidation and rollout "
                    "safety in production?"
                ),
                probe_angles=[
                    "cache invalidation and stale-read handling",
                    "readiness probes, HPA, and zero-downtime rollbacks",
                    "cache stampede or Redis node failover trade-offs",
                ],
                budget_s=80,
                max_followups=2,
                question_kind="open",
            ),
            Topic(
                id="T2",
                name="On-Call Ownership, Incident Response & Technical Leadership",
                requirement_ids=["R5", "R6"],
                weight=2,
                applicable_checks=["own_actions", "mechanism", "result", "judgement"],
                anchors={
                    "1": (
                        "Gives generic on-call advice with no concrete outage example, "
                        "alerting signal, or own action."
                    ),
                    "2": (
                        "Recounts an incident or support task but omits root-cause mechanism "
                        "or lasting follow-up."
                    ),
                    "3": (
                        "Details personal triage steps, root cause, mitigation outcome, and "
                        "concrete alert or runbook changes."
                    ),
                    "4": (
                        "Combines structured incident ownership with SLO trade-offs, "
                        "postmortem actions, and team mentoring."
                    ),
                },
                opening_question=(
                    "This role owns 24/7 production on-call and incident postmortems. "
                    "Tell me about the toughest outage you helped diagnose, and what you "
                    "personally changed afterwards."
                ),
                probe_angles=[
                    "personal triage steps and alerting signals used",
                    "postmortem follow-up actions that prevented recurrence",
                    "mentoring or design-review experience across the team",
                ],
                budget_s=75,
                max_followups=2,
                question_kind="open",
            ),
            Topic(
                id="T3",
                name="Kafka Settlement Pipeline & PostgreSQL Tuning at KaveriPay",
                requirement_ids=["R1", "R4"],
                weight=2,
                applicable_checks=["own_actions", "mechanism", "result", "judgement"],
                anchors={
                    "1": (
                        "Mentions Kafka or Postgres broadly without explaining lag causes, "
                        "personal changes, or measurement."
                    ),
                    "2": (
                        "Cites lag or CPU numbers but skips personal ownership or how "
                        "batching and pooling worked."
                    ),
                    "3": (
                        "Walks through personal changes to Kafka batching, retry queues, and "
                        "PgBouncer with measured results."
                    ),
                    "4": (
                        "Adds clear trade-offs on poison messages, duplicate delivery, "
                        "partition scaling, and index overhead."
                    ),
                },
                opening_question=(
                    "Walk me through the Kafka payment settlement rebuild at KaveriPay that "
                    "cut lag to 22 seconds. Which changes did you personally own across "
                    "Kafka and Postgres?"
                ),
                probe_angles=[
                    "poison-message isolation and dead-letter retry semantics",
                    "PgBouncer transaction pooling and composite partial index trade-offs",
                    "how settlement lag and database CPU were measured",
                ],
                budget_s=85,
                max_followups=2,
                question_kind="open",
            ),
        ],
        keyterms=[
            "Rohan Deshmukh",
            "KaveriPay",
            "NilaGrid",
            "VerveLedger",
            "Apache Kafka",
            "Kafka",
            "Kubernetes",
            "Helm",
            "Redis",
            "Redis Cluster",
            "PostgreSQL",
            "Postgres",
            "PgBouncer",
            "FastAPI",
            "Prometheus",
            "OpenTelemetry",
            "Docker",
            "HPA",
            "SLO",
            "DLQ",
            "backpressure",
            "exponential backoff",
            "readiness probe",
            "cache invalidation",
            "cache stampede",
            "p99",
            "postmortem",
            "partitioning",
            "consumer lag",
            "transaction pooling",
        ],
        candidate_brief=(
            "Rohan Deshmukh is a backend engineer with three years of experience across "
            "KaveriPay and NilaGrid Systems building Kafka settlement pipelines, Redis caches, "
            "and PostgreSQL services. His resume shows strong Kafka and Postgres results but "
            "limited detail on production Kubernetes resilience, 24/7 on-call ownership, "
            "and mentoring."
        ),
        jd_digest=(
            "VerveLedger Technologies is hiring a Senior Backend Engineer for Platform and "
            "Payments. Must-haves include operating Apache Kafka event pipelines at scale, "
            "production Kubernetes with autoscaling and zero-downtime rollouts, Redis caching "
            "with invalidation, PostgreSQL tuning with connection pooling, and 24/7 on-call "
            "SLOs and postmortems. Mentoring and leading design reviews are nice to have."
        ),
        source="sample",
    )


def load_sample() -> tuple[str, str, InterviewPlan]:
    """Return the bundled fictional (resume_text, jd_text, hand_written_plan) without LLM calls."""
    resume_text = (_DATA_DIR / "resume.txt").read_text(encoding="utf-8").strip()
    jd_text = (_DATA_DIR / "jd.txt").read_text(encoding="utf-8").strip()
    return resume_text, jd_text, _build_sample_plan()
