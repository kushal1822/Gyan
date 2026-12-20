"""Deterministic quote verifier per stress-test M12: whole-turn matching + negation guard."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from app.assessment.transcript import FrozenTranscript, FrozenTurn, tokenize_with_spans
from app.core.types import Quote

MIN_QUOTE_TOKENS = 5
NEGATION_LOOKBACK_TOKENS = 6

# Words that sit between a negator and the verb without changing the meaning; they do not
# count towards the lookback ("I didn't actually really design ...").
NEGATION_LOOKBACK_FILLERS: frozenset[str] = frozenset(
    {
        "actually",
        "really",
        "personally",
        "ever",
        "even",
        "just",
        "quite",
        "totally",
        "fully",
        "directly",
    }
)

# Normalized forms of negators (apostrophes stripped by normalize_token).
NEGATORS: frozenset[str] = frozenset(
    {
        "not",
        "never",
        "no",
        "none",
        "nothing",
        "nor",
        "neither",
        "cannot",
        "didnt",
        "wasnt",
        "couldnt",
        "havent",
        "without",
        "dont",
        "cant",
        "doesnt",
        "isnt",
        "arent",
        "werent",
        "wont",
        "wouldnt",
        "shouldnt",
        "hasnt",
        "hadnt",
    }
)

_REDACTED_RE = re.compile(r"\[REDACTED_[A-Z0-9_]+\]")

RejectReason = Literal[
    "turn_not_found",
    "empty_quote",
    "not_found",
    "negation_omitted",
    "too_short",
]


@dataclass(frozen=True, slots=True)
class VerifyResult:
    ok: bool
    quote: Quote | None = None
    reason: RejectReason | None = None


def _negated_before(turn: FrozenTurn, start_idx: int) -> bool:
    """Whether a negator precedes token `start_idx` within the same sentence unit."""
    unit_start = next((s for s, e in turn.unit_token_ranges if s <= start_idx < e), 0)
    counted = 0
    idx = start_idx - 1
    while idx >= unit_start and counted < NEGATION_LOOKBACK_TOKENS:
        norm = turn.tokens[idx].norm
        if norm in NEGATORS:
            return True
        if norm not in NEGATION_LOOKBACK_FILLERS:
            counted += 1
        idx -= 1
    return False


def verify_quote(
    transcript: FrozenTranscript,
    turn_seq: int,
    quote_text: str,
) -> VerifyResult:
    """Verify a model-proposed quote against a frozen candidate turn.

    - Matches against the WHOLE candidate turn (all Gnani segments joined),
      with case and punctuation stripped.
    - Rejects if a negator omitted from the quote sits up to 6 tokens before the matched span
      in the same sentence (filler adverbs are not counted).
    - Requires >= 5 tokens, or the entire sentence unit / turn if shorter.
    - Renders `Quote.text` strictly from the stored transcript using exact character offsets.
    """
    turn = transcript.by_seq.get(turn_seq)
    if turn is None:
        return VerifyResult(ok=False, reason="turn_not_found")

    if not quote_text or not quote_text.strip():
        return VerifyResult(ok=False, reason="empty_quote")
    if _REDACTED_RE.search(quote_text):
        return VerifyResult(ok=False, reason="not_found")

    q_tokens = tokenize_with_spans(quote_text)
    if not q_tokens:
        return VerifyResult(ok=False, reason="empty_quote")

    q_norms = [t.norm for t in q_tokens]
    t_norms = [t.norm for t in turn.tokens]
    m = len(q_norms)
    n = len(t_norms)

    if m > n:
        return VerifyResult(ok=False, reason="not_found")

    match_starts = [i for i in range(n - m + 1) if t_norms[i : i + m] == q_norms]
    if not match_starts:
        return VerifyResult(ok=False, reason="not_found")

    saw_negation_omitted = False
    saw_too_short = False

    for start_idx in match_starts:
        end_idx = start_idx + m
        if _negated_before(turn, start_idx):
            saw_negation_omitted = True
            continue

        is_whole_turn = start_idx == 0 and end_idx == n
        is_whole_unit = (start_idx, end_idx) in turn.unit_token_ranges
        if m < MIN_QUOTE_TOKENS and not (is_whole_turn or is_whole_unit):
            saw_too_short = True
            continue

        char_start = turn.tokens[start_idx].start
        char_end = turn.tokens[end_idx - 1].end
        return VerifyResult(
            ok=True,
            quote=Quote(
                turn_seq=turn.seq,
                text=turn.text[char_start:char_end],
                start=char_start,
                end=char_end,
            ),
            reason=None,
        )

    if saw_negation_omitted:
        return VerifyResult(ok=False, reason="negation_omitted")
    if saw_too_short:
        return VerifyResult(ok=False, reason="too_short")
    return VerifyResult(ok=False, reason="not_found")
