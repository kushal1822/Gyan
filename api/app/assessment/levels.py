"""Deterministic rubric level (1..4) and status mapping computed strictly in code."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Literal

from app.assessment.transcript import FrozenTranscript
from app.core.types import (
    Check,
    CheckResult,
    Cursor,
    InterviewPlan,
    RequirementStatus,
    TurnRecord,
)

MIN_WORDS_FOR_ASSESSMENT = 15
CORE_CHECKS: tuple[Check, ...] = ("own_actions", "mechanism", "result")
JUDGEMENT_CHECK: Check = "judgement"
NotAssessableReason = Literal["not_asked", "too_short", "cut_off"]


def compute_requirement_level(
    applicable_checks: Sequence[Check],
    checks: Sequence[CheckResult],
    *,
    not_assessable: NotAssessableReason | None = None,
    was_asked: bool = True,
    candidate_words: int = 0,
) -> tuple[RequirementStatus, int | None]:
    """Compute (status, level) deterministically from verified checks.

    Rules:
    - A check counts as met only if `met=True` AND it carries at least one verified Quote.
    - `not_assessed` (level=None) when:
        * the requirement was never asked AND has no verified quote anywhere, OR
        * the candidate said fewer than 15 words on it, OR
        * the assessor flagged `not_assessable` and there are no verified quotes.
    - Otherwise:
        * Level 1: none of applicable own_actions / mechanism / result met -> not_demonstrated
        * Level 2: some (not all) of applicable core checks met -> partial
        * Level 3: all applicable core checks met (without judgement) -> demonstrated
        * Level 4: all applicable core checks + judgement met -> demonstrated
    """
    met_verified: set[Check] = {c.name for c in checks if c.met and len(c.evidence) > 0}
    has_verified_quote = bool(met_verified)

    if not was_asked and not has_verified_quote:
        return "not_assessed", None
    if candidate_words < MIN_WORDS_FOR_ASSESSMENT:
        return "not_assessed", None
    if not_assessable is not None and not has_verified_quote:
        return "not_assessed", None

    applicable_set = set(applicable_checks)
    applicable_core = [c for c in CORE_CHECKS if c in applicable_set]
    judgement_met = (JUDGEMENT_CHECK in met_verified) and (JUDGEMENT_CHECK in applicable_set)

    if not applicable_core:
        if JUDGEMENT_CHECK in applicable_set:
            level = 4 if judgement_met else 1
        else:
            applicable_core = list(CORE_CHECKS)
            met_core = sum(1 for c in applicable_core if c in met_verified)
            level = 1 if met_core == 0 else (2 if met_core < len(applicable_core) else 3)
    else:
        met_core = sum(1 for c in applicable_core if c in met_verified)
        if met_core == 0:
            level = 1
        elif met_core < len(applicable_core):
            level = 2
        elif judgement_met:
            level = 4
        else:
            level = 3

    if level >= 3:
        status: RequirementStatus = "demonstrated"
    elif level == 2:
        status = "partial"
    else:
        status = "not_demonstrated"
    return status, level


def requirement_coverage(
    plan: InterviewPlan,
    turns: Sequence[TurnRecord],
    *,
    cursor: Cursor | None = None,
) -> dict[str, bool]:
    """Determine which requirements were asked, using cursor coverage or interviewer turns."""
    req_to_topics: dict[str, list[str]] = {r.id: [] for r in plan.requirements}
    for topic in plan.topics:
        for rid in topic.requirement_ids:
            req_to_topics.setdefault(rid, []).append(topic.id)

    asked_topics_from_turns: set[str] = set()
    for turn in turns:
        if turn.role == "interviewer" and turn.topic_id:
            if turn.delivery_state == "generated" and not turn.spoken_text:
                continue
            if (turn.spoken_text or turn.text or "").strip():
                asked_topics_from_turns.add(turn.topic_id)

    coverage: dict[str, bool] = {}
    for req in plan.requirements:
        tids = req_to_topics.get(req.id, [])
        if cursor is not None:
            if req.id in cursor.coverage:
                coverage[req.id] = cursor.coverage[req.id] == "asked"
                continue
            asked_from_cursor = any(
                tid in cursor.asked_topic_ids or cursor.coverage.get(tid) == "asked" for tid in tids
            )
            coverage[req.id] = asked_from_cursor or any(
                tid in asked_topics_from_turns for tid in tids
            )
        else:
            coverage[req.id] = any(tid in asked_topics_from_turns for tid in tids)
    return coverage


def candidate_words_for_requirement(
    req_id: str,
    plan: InterviewPlan,
    transcript: FrozenTranscript,
    cited_turn_seqs: Iterable[int],
    *,
    was_asked: bool,
) -> int:
    """Count candidate words on turns covering `req_id` plus any turns with verified quotes."""
    topic_ids = {t.id for t in plan.topics if req_id in t.requirement_ids}
    relevant_seqs: set[int] = set()

    any_turn_has_topic = any(t.topic_id is not None for t in transcript.turns)
    for ft in transcript.turns:
        if ft.topic_id is not None and ft.topic_id in topic_ids:
            relevant_seqs.add(ft.seq)

    for seq in cited_turn_seqs:
        if seq in transcript.by_seq:
            relevant_seqs.add(seq)

    if not relevant_seqs and not any_turn_has_topic and was_asked:
        # Fallback when turns carry no topic_id tags at all.
        return transcript.total_candidate_words

    return sum(transcript.by_seq[seq].word_count for seq in relevant_seqs)
