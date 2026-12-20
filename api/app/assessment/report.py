"""Assemble the final Report from verified RequirementResults and turns."""

from __future__ import annotations

from collections.abc import Sequence

from app.assessment.metrics import compute_delivery_metrics, compute_latency_summary
from app.core.types import Check, Headline, Quote, Report, RequirementResult, TurnRecord

HONESTY_NOTES: tuple[str, ...] = (
    "Quotes are verified in code to be words you said as transcribed by speech recognition, "
    "not that the assessment judgement or transcription itself is right.",
    "Levels (1-4) and statuses are practice judgements against this rubric, not hiring scores.",
)

_CHECK_PRIORITY: tuple[Check, ...] = ("own_actions", "mechanism", "result", "judgement")


def _first_verified_quote(req: RequirementResult) -> Quote | None:
    for check in req.checks:
        if check.met and check.evidence:
            return check.evidence[0]
    return None


def _first_missing_check(req: RequirementResult) -> str:
    by_name = {c.name: c for c in req.checks}
    for name in _CHECK_PRIORITY:
        chk = by_name.get(name)
        if chk is not None and not (chk.met and chk.evidence):
            return name
    for chk in req.checks:
        if not (chk.met and chk.evidence):
            return chk.name
    return "evidence"


def assemble_report(
    requirements: Sequence[RequirementResult],
    turns: Sequence[TurnRecord],
    *,
    verified_ratio: float | None,
    model: str | None,
    prompt_version: str | None,
    active_elapsed_s: float | None = None,
    extra_notes: Sequence[str] = (),
) -> Report:
    """Build the final Report object deterministically in code (no extra LLM call)."""
    req_list = list(requirements)
    headline = Headline(
        demonstrated=sum(1 for r in req_list if r.status == "demonstrated"),
        partial=sum(1 for r in req_list if r.status == "partial"),
        not_demonstrated=sum(1 for r in req_list if r.status == "not_demonstrated"),
        not_assessed=sum(1 for r in req_list if r.status == "not_assessed"),
        total=len(req_list),
    )

    # Top-3 strengths: only requirements with verified quotes, highest level & must-priority first.
    strength_candidates: list[tuple[tuple[int, int, int], RequirementResult, Quote]] = []
    for req in req_list:
        if req.status not in ("demonstrated", "partial"):
            continue
        quote = _first_verified_quote(req)
        if quote is None:
            continue
        rank = (
            0 if req.status == "demonstrated" else 1,
            -(req.level or 0),
            0 if req.priority == "must" else 1,
        )
        strength_candidates.append((rank, req, quote))
    strength_candidates.sort(key=lambda item: item[0])

    strengths = [
        {
            "req_id": req.req_id,
            "note": (req.strength_note or f"Demonstrated concrete evidence on {req.text}.").strip(),
            "quote": quote,
        }
        for _, req, quote in strength_candidates[:3]
    ]

    # Top-3 gaps: assessed requirements with missing checks (never penalize not_assessed).
    gap_candidates: list[tuple[tuple[int, int, int], RequirementResult]] = []
    for req in req_list:
        if req.status == "not_assessed":
            continue
        if req.status == "not_demonstrated":
            tier = 0
        elif req.status == "partial":
            tier = 1
        elif (
            req.status == "demonstrated"
            and (req.level or 0) < 4
            and (req.stronger_answer_outline or req.drill)
        ):
            tier = 2
        else:
            continue
        rank = (
            tier,
            0 if req.priority == "must" else 1,
            req.level or 0,
        )
        gap_candidates.append((rank, req))
    gap_candidates.sort(key=lambda item: item[0])

    gaps = [
        {
            "req_id": req.req_id,
            "said": _first_verified_quote(req),
            "missing_check": _first_missing_check(req),
            "outline": (req.stronger_answer_outline or req.gap_note or "").strip(),
            "drill": (req.drill or "").strip(),
        }
        for _, req in gap_candidates[:3]
    ]

    delivery = compute_delivery_metrics(turns, active_elapsed_s=active_elapsed_s)
    latency = compute_latency_summary(turns)

    notes = list(HONESTY_NOTES)
    must_reqs = [r for r in req_list if r.priority == "must"]
    assessed_must = [r for r in must_reqs if r.status != "not_assessed"]
    if must_reqs and len(assessed_must) * 2 < len(must_reqs):
        notes.append(
            "Fewer than half of the must-have requirements were assessed; treat this report "
            "as partial practice coverage rather than an overall rating."
        )
    for note in extra_notes:
        if note and note not in notes:
            notes.append(note)

    return Report(
        headline=headline,
        requirements=req_list,
        strengths=strengths,
        gaps=gaps,
        delivery=delivery,
        latency=latency,
        verified_ratio=round(verified_ratio, 3) if verified_ratio is not None else None,
        model=model,
        prompt_version=prompt_version,
        notes=notes,
    )
