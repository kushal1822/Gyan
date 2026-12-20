"""Verifier fixtures per stress-test M12: provenance, segments, short units, and negation guard."""

from __future__ import annotations

import pytest

from app.assessment.transcript import freeze_candidate_turns
from app.assessment.verifier import verify_quote
from app.core.types import Quote, TurnRecord


def _sample_turns() -> list[TurnRecord]:
    return [
        TurnRecord(
            seq=1,
            role="interviewer",
            text="Walk me through the Kafka payment settlement rebuild at KaveriPay.",
            spoken_text="Walk me through the Kafka payment settlement rebuild at KaveriPay.",
            topic_id="T3",
        ),
        TurnRecord(
            seq=2,
            role="candidate",
            # Single turn assembled from two Gnani STT segments split by a mid-sentence pause
            text=(
                "I rebuilt the Kafka consumer service with 32 partitions. "
                "Then I added a dead-letter retry queue with exponential backoff, "
                "which cut end-to-end lag from four minutes to twenty-two seconds."
            ),
            topic_id="T3",
            segment_ids=["seg-101", "seg-102"],
            audio_ms=12_400,
        ),
        TurnRecord(
            seq=3,
            role="interviewer",
            text="How did you handle Redis cache stampede protection?",
            spoken_text="How did you handle Redis cache stampede protection?",
            topic_id="T1",
        ),
        TurnRecord(
            seq=4,
            role="candidate",
            text="Honestly we never reduced latency on that cache path without manual restarts.",
            topic_id="T1",
            segment_ids=["seg-103"],
            audio_ms=4_500,
        ),
        TurnRecord(
            seq=5,
            role="candidate",
            text="we never reduced latency",
            topic_id="T1",
            segment_ids=["seg-104"],
            audio_ms=1_800,
        ),
        TurnRecord(
            seq=6,
            role="candidate",
            text="Yes, I owned it.",
            topic_id="T2",
            segment_ids=["seg-105"],
            audio_ms=1_200,
        ),
        TurnRecord(
            seq=7,
            role="candidate",
            text="I didn't configure Horizontal Pod Autoscaling in production at all.",
            topic_id="T1",
            segment_ids=["seg-106"],
            audio_ms=3_400,
        ),
        TurnRecord(
            seq=8,
            role="candidate",
            text=(
                "We shipped it. Later I tuned PostgreSQL composite indexes "
                "and PgBouncer transaction pooling."
            ),
            topic_id="T3",
            segment_ids=["seg-107", "seg-108"],
            audio_ms=6_000,
        ),
    ]


def test_exact_quote_returns_stored_span_and_offsets() -> None:
    frozen = freeze_candidate_turns(_sample_turns())
    # Model alters case & punctuation slightly; verifier still renders exact stored text
    res = verify_quote(
        frozen,
        2,
        "i added a dead letter retry queue with exponential backoff",
    )
    assert res.ok is True
    assert isinstance(res.quote, Quote)
    assert res.quote.turn_seq == 2
    stored = frozen.by_seq[2].text
    assert stored[res.quote.start : res.quote.end] == res.quote.text
    assert res.quote.text == "I added a dead-letter retry queue with exponential backoff"


def test_forged_quote_rejected() -> None:
    frozen = freeze_candidate_turns(_sample_turns())
    res = verify_quote(
        frozen,
        2,
        "I migrated the settlement pipeline onto Apache Pulsar and Flink",
    )
    assert res.ok is False
    assert res.quote is None
    assert res.reason == "not_found"


def test_wrong_turn_and_interviewer_turn_rejected() -> None:
    frozen = freeze_candidate_turns(_sample_turns())
    # Candidate quote cited against the wrong candidate turn
    wrong = verify_quote(
        frozen,
        4,
        "I rebuilt the Kafka consumer service with 32 partitions",
    )
    assert wrong.ok is False
    assert wrong.reason == "not_found"

    # Interviewer turn cannot be cited
    intv = verify_quote(
        frozen,
        1,
        "Walk me through the Kafka payment settlement rebuild at KaveriPay",
    )
    assert intv.ok is False
    assert intv.reason == "turn_not_found"

    # Nonexistent turn seq
    missing = verify_quote(frozen, 99, "I rebuilt the Kafka consumer service")
    assert missing.ok is False
    assert missing.reason == "turn_not_found"


def test_resume_only_quote_rejected() -> None:
    frozen = freeze_candidate_turns(_sample_turns())
    # Quote comes from the résumé, never spoken by candidate in transcript
    res = verify_quote(
        frozen,
        2,
        "reducing checkout database CPU from 78% to 34% during peak sale traffic",
    )
    assert res.ok is False
    assert res.reason == "not_found"


def test_negation_flip_rejected_short_and_long_and_contractions() -> None:
    frozen = freeze_candidate_turns(_sample_turns())

    # Exact fixture from spec: "we never reduced latency" vs quote "reduced latency"
    short_flip = verify_quote(frozen, 5, "reduced latency")
    assert short_flip.ok is False
    assert short_flip.reason == "negation_omitted"

    # 5+ token span whose preceding negator ("never") is omitted
    long_flip = verify_quote(
        frozen,
        4,
        "reduced latency on that cache path without manual restarts",
    )
    assert long_flip.ok is False
    assert long_flip.reason == "negation_omitted"

    # Contraction negator ("didn't") within 3 tokens before span omitted
    contraction_flip = verify_quote(
        frozen,
        7,
        "configure Horizontal Pod Autoscaling in production at all",
    )
    assert contraction_flip.ok is False
    assert contraction_flip.reason == "negation_omitted"

    # Including the negator honestly IS accepted
    honest = verify_quote(frozen, 5, "we never reduced latency")
    assert honest.ok is True
    assert honest.quote is not None
    assert honest.quote.text == "we never reduced latency"

    honest_contraction = verify_quote(
        frozen,
        7,
        "I didn't configure Horizontal Pod Autoscaling in production",
    )
    assert honest_contraction.ok is True
    assert honest_contraction.quote is not None
    assert "didn't" in honest_contraction.quote.text


@pytest.mark.parametrize(
    ("negator", "sentence", "omitted_quote"),
    [
        (
            "not",
            "We did not ship the autoscaler to production yet",
            "ship the autoscaler to production yet",
        ),
        (
            "no",
            "There was no automatic rollback on failed readiness checks",
            "automatic rollback on failed readiness checks",
        ),
        (
            "wasn't",
            "I wasn't responsible for the on-call rotation at KaveriPay",
            "responsible for the on-call rotation at KaveriPay",
        ),
        (
            "couldn't",
            "We couldn't replicate the cache stampede in staging environment",
            "replicate the cache stampede in staging environment",
        ),
        (
            "haven't",
            "I haven't led architecture design reviews across platform teams",
            "led architecture design reviews across platform teams",
        ),
        (
            "without",
            "We deployed without running load tests against the database",
            "running load tests against the database",
        ),
        (
            "don't",
            "We don't use Horizontal Pod Autoscaling for batch workers",
            "use Horizontal Pod Autoscaling for batch workers",
        ),
        (
            "can't",
            "I can't confirm the exact p99 latency after deploy",
            "confirm the exact p99 latency after deploy",
        ),
    ],
)
def test_negation_guard_covers_all_required_negators(
    negator: str, sentence: str, omitted_quote: str
) -> None:
    frozen = freeze_candidate_turns([TurnRecord(seq=2, role="candidate", text=sentence)])
    res = verify_quote(frozen, 2, omitted_quote)
    assert res.ok is False, f"Expected negation guard to reject omitted {negator!r}"
    assert res.reason == "negation_omitted"


def test_quote_spanning_two_gnani_segments_of_one_turn_passes() -> None:
    frozen = freeze_candidate_turns(_sample_turns())
    # Spans across the period separating Gnani segment 1 and segment 2
    res = verify_quote(
        frozen,
        2,
        "consumer service with 32 partitions then I added a dead-letter retry queue",
    )
    assert res.ok is True
    assert res.quote is not None
    assert res.quote.text == (
        "consumer service with 32 partitions. Then I added a dead-letter retry queue"
    )
    assert frozen.by_seq[2].text[res.quote.start : res.quote.end] == res.quote.text


def test_short_unit_passes_when_whole_unit_and_rejects_partial_short_quote() -> None:
    frozen = freeze_candidate_turns(_sample_turns())

    # Whole short turn (<5 tokens) accepted
    whole_turn = verify_quote(frozen, 6, "Yes, I owned it.")
    assert whole_turn.ok is True
    assert whole_turn.quote is not None
    assert whole_turn.quote.text == "Yes, I owned it"

    # Whole short sentence unit ("We shipped it.") inside a longer turn accepted
    whole_unit = verify_quote(frozen, 8, "We shipped it")
    assert whole_unit.ok is True
    assert whole_unit.quote is not None
    assert whole_unit.quote.text == "We shipped it"

    # Partial short quote (<5 tokens, not a whole unit) rejected
    partial = verify_quote(frozen, 2, "exponential backoff")
    assert partial.ok is False
    assert partial.reason == "too_short"


def test_evon_redacted_placeholder_quote_rejected() -> None:
    frozen = freeze_candidate_turns(_sample_turns())
    res = verify_quote(
        frozen,
        2,
        "I rebuilt the [REDACTED_ORG] consumer service with 32 partitions",
    )
    assert res.ok is False
    assert res.reason == "not_found"


def test_short_unit_ending_in_digit_and_cannot_negator() -> None:
    turns = [
        TurnRecord(
            seq=2,
            role="candidate",
            text="We hit 1800. Then I batched database writes in the settlement consumer.",
        ),
        TurnRecord(
            seq=4,
            role="candidate",
            text="Honestly I cannot say I owned the Kafka consumer rebalancing logic myself.",
        ),
    ]
    frozen = freeze_candidate_turns(turns)

    short_num = verify_quote(frozen, 2, "We hit 1800")
    assert short_num.ok is True
    assert short_num.quote is not None
    assert short_num.quote.text == "We hit 1800"

    cannot_flip = verify_quote(frozen, 4, "I owned the Kafka consumer rebalancing logic myself")
    assert cannot_flip.ok is False
    assert cannot_flip.reason == "negation_omitted"


def test_a_negator_in_the_previous_sentence_does_not_block_the_quote() -> None:
    frozen = freeze_candidate_turns(
        [TurnRecord(seq=2, role="candidate", text="I'm not sure. I led the migration")]
    )
    res = verify_quote(frozen, 2, "I led the migration")
    assert res.ok is True
    assert res.quote is not None
    assert res.quote.text == "I led the migration"


def test_fillers_between_the_negator_and_the_quote_do_not_hide_it() -> None:
    frozen = freeze_candidate_turns(
        [
            TurnRecord(
                seq=2,
                role="candidate",
                text="I didn't actually really personally design the retry pipeline for payments",
            ),
            TurnRecord(
                seq=4,
                role="candidate",
                text="We never once in the first quarter shipped the autoscaler to production",
            ),
        ]
    )
    hidden = verify_quote(frozen, 2, "design the retry pipeline for payments")
    assert hidden.ok is False
    assert hidden.reason == "negation_omitted"

    six_back = verify_quote(frozen, 4, "shipped the autoscaler to production")
    assert six_back.ok is False
    assert six_back.reason == "negation_omitted"
