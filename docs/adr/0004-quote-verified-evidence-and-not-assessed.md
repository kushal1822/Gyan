---
status: accepted
date: 2026-12-18
---

# 0004. Whole-turn quote verification, code-computed levels, and "not assessed"

Gyan evaluates each job-description requirement using four binary checks (`own_actions`, `mechanism`, `result`, `judgement`), computes practice levels (1–4) and headline statuses strictly in code (`api/app/assessment/levels.py`), verifies every cited quote deterministically against the stored transcript (`api/app/assessment/verifier.py`), and forces unasked or under-sampled requirements to `not_assessed`. There is no 0–100 score.

A single 0–100 number conceals rubric leniency, penalises candidates for topics cut short by the session clock, and lets models paraphrase or invent supporting quotes. Requiring `evidence` before `met` in the assessor schema, checking quotes in a Pydantic AI `output_validator` (with one `ModelRetry`), and rendering the exact stored character slice (`turn.text[start:end]`) guarantees every shown quote actually appears verbatim in the candidate's transcript.

Exact rules enforced in code:
- **Whole-turn matching:** Quotes are matched as contiguous normalized token runs against the full joined candidate turn (surviving Gnani's mid-answer segment splits) with no fuzzy matching, because fuzzy matching can pass a flipped negation.
- **Negation guard & minimum length:** Any proposed quote with a negator (`not`, `never`, `no`, `without`, `didn't`, etc.) within 3 tokens before the matched span is rejected if it omits that negator. Quotes must span at least 5 tokens (or the entire sentence unit/turn if shorter).
- **Code-computed levels & coverage guard:** A check counts as `met` only with at least one verified quote. Level 1 = no applicable core checks (`not_demonstrated`), Level 2 = partial core checks (`partial`), Level 3 = all applicable core checks (`demonstrated`), Level 4 = all applicable core checks plus `judgement` (`demonstrated`). If a requirement was never asked (and has no verified quote) or received fewer than 15 candidate words, code forces `not_assessed` (`level = None`).

## Considered Options

- **0–100 composite score (common in B2C mock-interview tools):** Rejected as an uncalibrated vanity metric that conflates unasked topics with weak performance.
- **Fuzzy string matching (`rapidfuzz`) or single-segment matching:** Fuzzy matching risks accepting negated claims; single-segment matching drops valid evidence whenever Gnani splits an answer at a natural pause.

## Consequences

- Short 3- or 5-minute sessions honestly surface `"Demonstrated X of Y requirements · Z not assessed"` rather than inventing scores for skipped requirements.
- Quotes are labelled `"as transcribed"` and levels `"practice judgement"`: code proves the words exist verbatim in the stored ASR transcript, not that speech recognition was error-free or that a practice level predicts a hiring outcome.
