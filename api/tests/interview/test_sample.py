"""Tests for the bundled fictional sample persona, hand-written plan, and demo files."""

from __future__ import annotations

import re
from pathlib import Path

from app.core.types import InterviewPlan
from app.interview.documents import extract_text, redact_contacts
from app.interview.sample import load_sample

REPO_ROOT = Path(__file__).resolve().parents[3]
SAMPLES_DIR = REPO_ROOT / "samples"


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", text.lower())).strip()


def test_load_sample_returns_valid_hand_written_plan_with_verified_quotes() -> None:
    resume_text, jd_text, plan = load_sample()

    assert isinstance(plan, InterviewPlan)
    assert plan.source == "sample"
    assert len(resume_text) >= 800
    assert len(jd_text) >= 600

    norm_jd = _norm(jd_text)
    norm_resume = _norm(resume_text)

    assert 4 <= len(plan.requirements) <= 8
    req_ids = {r.id for r in plan.requirements}
    for req in plan.requirements:
        assert req.jd_quote.strip()
        assert _norm(req.jd_quote) in norm_jd, f"jd_quote not in JD: {req.jd_quote!r}"

    ev_by_req = {e.req_id: e for e in plan.evidence_map}
    assert set(ev_by_req) == req_ids
    statuses = {e.status for e in plan.evidence_map}
    assert {"strong_claim", "weak_claim", "not_in_resume"} <= statuses

    for ev in plan.evidence_map:
        if ev.status == "not_in_resume":
            assert ev.resume_quote is None
        else:
            assert ev.resume_quote is not None and ev.resume_quote.strip()
            assert _norm(ev.resume_quote) in norm_resume, (
                f"resume_quote not in resume: {ev.resume_quote!r}"
            )


def test_sample_plan_rubric_budgets_order_and_keyterms() -> None:
    _, _, plan = load_sample()

    # 5-minute default sample session (sessions.py: duration_min=5) -> 3 topics, ~80% of 300s = 240s
    assert len(plan.topics) == 3
    total_budget = sum(t.budget_s for t in plan.topics)
    assert 225 <= total_budget <= 255
    assert plan.topics[0].budget_s + plan.topics[1].budget_s < 210

    for topic in plan.topics:
        assert topic.requirement_ids
        assert len(topic.opening_question.split()) <= 30
        assert len(topic.probe_angles) == 3
        assert set(topic.anchors.keys()) == {"1", "2", "3", "4"}
        for anchor_text in topic.anchors.values():
            assert 1 <= len(anchor_text.split()) <= 20
        assert topic.applicable_checks

    # Ordering: must+weak_claim first, must+not_in_resume second, flagship third
    ev_by_req = {e.req_id: e.status for e in plan.evidence_map}
    assert any(ev_by_req[rid] == "weak_claim" for rid in plan.topics[0].requirement_ids)
    assert any(ev_by_req[rid] == "not_in_resume" for rid in plan.topics[1].requirement_ids)
    assert any(ev_by_req[rid] == "strong_claim" for rid in plan.topics[2].requirement_ids)

    # Keyterms: <=40, ASCII, no newlines
    assert 10 <= len(plan.keyterms) <= 40
    for term in plan.keyterms:
        assert term.isascii()
        assert "\n" not in term and "\r" not in term
    lower_terms = {t.lower() for t in plan.keyterms}
    assert {"kafka", "kubernetes", "redis", "kaveripay"} <= lower_terms

    # Candidate brief: 2 sentences, no contact details
    assert redact_contacts(plan.candidate_brief) == plan.candidate_brief
    sentences = [s.strip() for s in re.split(r"[.!?]+", plan.candidate_brief) if s.strip()]
    assert len(sentences) == 2

    # JD digest <= 60 words
    assert len(plan.jd_digest.split()) <= 60


def test_generated_sample_files_exist_and_round_trip_through_extract_text() -> None:
    _, jd_text, plan = load_sample()

    pdf_path = SAMPLES_DIR / "sample-resume.pdf"
    docx_path = SAMPLES_DIR / "sample-resume.docx"
    jd_path = SAMPLES_DIR / "sample-jd.txt"

    assert pdf_path.is_file(), f"Missing {pdf_path}"
    assert docx_path.is_file(), f"Missing {docx_path}"
    assert jd_path.is_file(), f"Missing {jd_path}"

    pdf_res = extract_text(pdf_path.read_bytes(), pdf_path.name)
    assert pdf_res.kind == "pdf"
    assert pdf_res.pages is not None and 1 <= pdf_res.pages <= 10
    assert len(pdf_res.text) >= 200

    docx_res = extract_text(docx_path.read_bytes(), docx_path.name)
    assert docx_res.kind == "docx"
    assert len(docx_res.text) >= 200

    norm_pdf = _norm(pdf_res.text)
    norm_docx = _norm(docx_res.text)
    for ev in plan.evidence_map:
        if ev.resume_quote:
            assert _norm(ev.resume_quote) in norm_pdf, (
                f"resume_quote missing after PDF round-trip: {ev.resume_quote!r}"
            )
            assert _norm(ev.resume_quote) in norm_docx, (
                f"resume_quote missing after DOCX round-trip: {ev.resume_quote!r}"
            )

    assert _norm(jd_path.read_text(encoding="utf-8")) == _norm(jd_text)
