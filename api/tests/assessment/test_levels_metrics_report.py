"""Tests for deterministic level/status mapping, delivery/latency metrics, and report assembly."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from app.assessment.levels import compute_requirement_level, requirement_coverage
from app.assessment.metrics import compute_delivery_metrics, compute_latency_summary
from app.assessment.report import assemble_report
from app.core.types import (
    CheckResult,
    Cursor,
    Quote,
    RequirementResult,
    TurnRecord,
)
from app.interview.sample import load_sample


def _q(seq: int = 2, text: str = "I built the Kafka consumer with backoff") -> Quote:
    return Quote(turn_seq=seq, text=text, start=0, end=len(text))


def test_levels_and_status_mapping_all_levels() -> None:
    applicable = ["own_actions", "mechanism", "result", "judgement"]

    # Level 1: none of own_actions / mechanism / result met -> not_demonstrated
    status, level = compute_requirement_level(
        applicable,
        [
            CheckResult(name="own_actions", met=False, evidence=[]),
            CheckResult(name="mechanism", met=False, evidence=[]),
            CheckResult(name="result", met=False, evidence=[]),
            CheckResult(name="judgement", met=True, evidence=[_q()]),
        ],
        was_asked=True,
        candidate_words=45,
    )
    assert (status, level) == ("not_demonstrated", 1)

    # Level 2: some (not all) core checks met -> partial
    status, level = compute_requirement_level(
        applicable,
        [
            CheckResult(name="own_actions", met=True, evidence=[_q()]),
            CheckResult(name="mechanism", met=False, evidence=[]),
            CheckResult(name="result", met=True, evidence=[_q()]),
            CheckResult(name="judgement", met=False, evidence=[]),
        ],
        was_asked=True,
        candidate_words=45,
    )
    assert (status, level) == ("partial", 2)

    # Level 3: all applicable core checks met, no judgement -> demonstrated
    status, level = compute_requirement_level(
        applicable,
        [
            CheckResult(name="own_actions", met=True, evidence=[_q()]),
            CheckResult(name="mechanism", met=True, evidence=[_q()]),
            CheckResult(name="result", met=True, evidence=[_q()]),
            CheckResult(name="judgement", met=False, evidence=[]),
        ],
        was_asked=True,
        candidate_words=60,
    )
    assert (status, level) == ("demonstrated", 3)

    # Level 4: all applicable core checks + judgement -> demonstrated
    status, level = compute_requirement_level(
        applicable,
        [
            CheckResult(name="own_actions", met=True, evidence=[_q()]),
            CheckResult(name="mechanism", met=True, evidence=[_q()]),
            CheckResult(name="result", met=True, evidence=[_q()]),
            CheckResult(name="judgement", met=True, evidence=[_q()]),
        ],
        was_asked=True,
        candidate_words=80,
    )
    assert (status, level) == ("demonstrated", 4)


def test_levels_subset_applicable_checks_and_unverified_met_ignored() -> None:
    # Only mechanism + judgement applicable (conceptual question)
    status, level = compute_requirement_level(
        ["mechanism", "judgement"],
        [
            CheckResult(name="mechanism", met=True, evidence=[_q()]),
            CheckResult(name="judgement", met=False, evidence=[]),
        ],
        was_asked=True,
        candidate_words=30,
    )
    assert (status, level) == ("demonstrated", 3)

    # A check claiming met=True with empty evidence does not count
    status2, level2 = compute_requirement_level(
        ["own_actions", "mechanism", "result"],
        [
            CheckResult(name="own_actions", met=True, evidence=[]),
            CheckResult(name="mechanism", met=True, evidence=[]),
            CheckResult(name="result", met=True, evidence=[]),
        ],
        was_asked=True,
        candidate_words=30,
    )
    assert (status2, level2) == ("not_demonstrated", 1)

    # Judgement-only applicable_checks still evaluates cleanly
    status3, level3 = compute_requirement_level(
        ["judgement"],
        [CheckResult(name="judgement", met=True, evidence=[_q()])],
        was_asked=True,
        candidate_words=30,
    )
    assert (status3, level3) == ("demonstrated", 4)


def test_levels_not_assessed_rules() -> None:
    applicable = ["own_actions", "mechanism", "result", "judgement"]

    # Never asked and no verified quote -> not_assessed
    assert compute_requirement_level(applicable, [], was_asked=False, candidate_words=0) == (
        "not_assessed",
        None,
    )

    # Asked, but candidate spoke < 15 words -> not_assessed
    assert compute_requirement_level(
        applicable,
        [CheckResult(name="own_actions", met=True, evidence=[_q()])],
        was_asked=True,
        candidate_words=12,
    ) == ("not_assessed", None)

    # Never asked, BUT candidate spontaneously gave >= 15 words with verified quote -> assessed!
    status, level = compute_requirement_level(
        applicable,
        [CheckResult(name="own_actions", met=True, evidence=[_q()])],
        was_asked=False,
        candidate_words=28,
    )
    assert (status, level) == ("partial", 2)

    # Assessor marked cut_off with no verified quotes -> not_assessed
    assert compute_requirement_level(
        applicable,
        [],
        not_assessable="cut_off",
        was_asked=True,
        candidate_words=20,
    ) == ("not_assessed", None)


def test_requirement_coverage_uses_cursor_and_falls_back_to_turns() -> None:
    _, _, plan = load_sample()
    cursor = Cursor(
        asked_topic_ids=["T1"], coverage={"R2": "asked", "R3": "asked", "R5": "not_asked"}
    )
    cov = requirement_coverage(plan, [], cursor=cursor)
    assert cov["R2"] is True
    assert cov["R3"] is True
    assert cov["R5"] is False
    assert cov["R1"] is False

    turns = [
        TurnRecord(seq=1, role="interviewer", text="Q1", spoken_text="Q1", topic_id="T3"),
    ]
    cov2 = requirement_coverage(plan, turns, cursor=None)
    assert cov2["R1"] is True
    assert cov2["R4"] is True
    assert cov2["R2"] is False


def test_delivery_metrics_and_latency_summary() -> None:
    t0 = datetime(2026, 12, 18, 16, 0, 0, tzinfo=UTC)
    turns = [
        TurnRecord(
            seq=1,
            role="interviewer",
            text="Tell me about Kafka.",
            spoken_text="Tell me about Kafka.",
            audio_ms=3_000,
            interrupted=False,
            latency={"server_total_ms": 900.0, "ear_to_ear_ms": 1100.0},
            created_at=t0,
        ),
        TurnRecord(
            seq=2,
            role="candidate",
            text=" ".join(["word"] * 30),  # 30 words in 12 s = 150 WPM
            audio_ms=12_000,
            latency={"response_delay_ms": 1_200.0},
            created_at=t0 + timedelta(seconds=15),
        ),
        TurnRecord(
            seq=3,
            role="interviewer",
            text="How did you handle retries?",
            spoken_text="How did you handle",
            audio_ms=2_000,
            interrupted=True,
            latency={"server_total_ms": 1400.0, "ear_to_ear_ms": 1900.0},
            created_at=t0 + timedelta(seconds=18),
        ),
        TurnRecord(
            seq=4,
            role="candidate",
            text=" ".join(["word"] * 45),  # 45 words in 18 s = 150 WPM
            audio_ms=18_000,
            latency={"response_delay_ms": 800.0},
            created_at=t0 + timedelta(seconds=38),
        ),
    ]

    metrics = compute_delivery_metrics(turns, active_elapsed_s=60.0)
    assert metrics.answers == 2
    assert metrics.interruptions == 1
    assert metrics.words_per_minute == 150.0
    assert metrics.longest_answer_s == 18.0
    assert metrics.talk_ratio == 0.5
    assert metrics.avg_response_delay_s == 1.0

    lat = compute_latency_summary(turns)
    assert lat["n"] == 2
    assert lat["p50_ms"] == 1500.0
    assert lat["p90_ms"] == 1820.0


def test_assemble_report_headline_top3_strengths_gaps_and_honesty_notes() -> None:
    q1 = _q(2, "I rebuilt the Kafka consumer service with 32 partitions")
    q2 = _q(4, "I tuned PgBouncer transaction pooling on Postgres")
    q3 = _q(6, "I added a Redis read-through cache for routing rules")

    req_results = [
        RequirementResult(
            req_id="R1",
            text="Operate Kafka pipelines",
            priority="must",
            status="demonstrated",
            level=4,
            checks=[
                CheckResult(name="own_actions", met=True, evidence=[q1]),
                CheckResult(name="mechanism", met=True, evidence=[q1]),
                CheckResult(name="result", met=True, evidence=[q1]),
                CheckResult(name="judgement", met=True, evidence=[q1]),
            ],
            strength_note="Clear ownership and exponential backoff retry design.",
        ),
        RequirementResult(
            req_id="R2",
            text="Operate Kubernetes in production",
            priority="must",
            status="not_demonstrated",
            level=1,
            checks=[
                CheckResult(name="own_actions", met=False, evidence=[]),
                CheckResult(name="mechanism", met=False, evidence=[]),
                CheckResult(name="result", met=False, evidence=[]),
            ],
            gap_note="Missing own_actions and mechanism on HPA and readiness probes.",
            stronger_answer_outline="Describe your Helm rollout config and add [your metric].",
            drill="Explain one readiness-probe failure and how Kubernetes halted rollout.",
        ),
        RequirementResult(
            req_id="R3",
            text="Redis caching with invalidation",
            priority="must",
            status="partial",
            level=2,
            checks=[
                CheckResult(name="own_actions", met=True, evidence=[q3]),
                CheckResult(name="mechanism", met=False, evidence=[]),
                CheckResult(name="result", met=True, evidence=[q3]),
            ],
            strength_note="Named read-through cache with concrete latency drop.",
            gap_note="Missing mechanism for invalidation and stampede protection.",
            stronger_answer_outline=(
                "State your TTL and invalidation path for merchant routing updates."
            ),
            drill="Name the cache key, TTL, and one stale-read edge case.",
        ),
        RequirementResult(
            req_id="R4",
            text="PostgreSQL performance tuning",
            priority="must",
            status="demonstrated",
            level=3,
            checks=[
                CheckResult(name="own_actions", met=True, evidence=[q2]),
                CheckResult(name="mechanism", met=True, evidence=[q2]),
                CheckResult(name="result", met=True, evidence=[q2]),
                CheckResult(name="judgement", met=False, evidence=[]),
            ],
            strength_note="Explained PgBouncer pooling and composite partial indexes.",
        ),
        RequirementResult(
            req_id="R5",
            text="24/7 on-call ownership",
            priority="must",
            status="not_assessed",
            level=None,
            checks=[],
        ),
    ]

    report = assemble_report(
        req_results,
        [],
        verified_ratio=0.9,
        model="openai/gpt-oss-120b",
        prompt_version="assessor-v1",
    )

    assert report.headline.demonstrated == 2
    assert report.headline.partial == 1
    assert report.headline.not_demonstrated == 1
    assert report.headline.not_assessed == 1
    assert report.headline.total == 5

    # Top strengths (max 3), all carry verified Quote
    assert 1 <= len(report.strengths) <= 3
    assert report.strengths[0]["req_id"] == "R1"
    assert isinstance(report.strengths[0]["quote"], Quote)

    # Top gaps exclude not_assessed (R5), prioritize must not_demonstrated (R2) then partial (R3)
    gap_ids = [g["req_id"] for g in report.gaps]
    assert "R5" not in gap_ids
    assert gap_ids[:2] == ["R2", "R3"]
    assert report.gaps[0]["said"] is None
    assert report.gaps[0]["missing_check"] == "own_actions"
    assert report.gaps[1]["said"] == q3
    assert report.gaps[1]["missing_check"] == "mechanism"
    assert report.gaps[1]["outline"]
    assert report.gaps[1]["drill"]

    # Honesty notes present
    joined_notes = " ".join(report.notes).lower()
    assert "transcribed" in joined_notes
    assert "not" in joined_notes and "hiring" in joined_notes
    assert report.verified_ratio == 0.9
    assert report.model == "openai/gpt-oss-120b"
    assert report.prompt_version == "assessor-v1"
