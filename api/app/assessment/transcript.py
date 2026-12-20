"""Freeze candidate turns into a normalized token view with char offsets into stored text."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass

from app.core.types import TurnRecord

_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:['\u2019][A-Za-z0-9]+)*")
_UNIT_BREAK_RE = re.compile(r"(?:\.(?!\d)|[!?;\n])+")


@dataclass(frozen=True, slots=True)
class TokenSpan:
    norm: str
    raw: str
    start: int
    end: int


@dataclass(frozen=True, slots=True)
class FrozenTurn:
    seq: int
    text: str
    topic_id: str | None
    segment_ids: tuple[str, ...]
    audio_ms: int | None
    tokens: tuple[TokenSpan, ...]
    unit_token_ranges: tuple[tuple[int, int], ...]
    asked_question: str | None = None

    @property
    def word_count(self) -> int:
        return len(self.tokens)


@dataclass(frozen=True, slots=True)
class FrozenTranscript:
    turns: tuple[FrozenTurn, ...]
    by_seq: dict[int, FrozenTurn]
    total_candidate_words: int


def normalize_token(raw: str) -> str:
    """Normalize a single token: lowercase, strip apostrophes/punctuation."""
    return raw.replace("\u2019", "").replace("'", "").lower()


def tokenize_with_spans(text: str) -> tuple[TokenSpan, ...]:
    """Tokenize text into normalized tokens while preserving exact char offsets in `text`."""
    spans: list[TokenSpan] = []
    for match in _TOKEN_RE.finditer(text):
        raw = match.group(0)
        norm = normalize_token(raw)
        if norm:
            spans.append(TokenSpan(norm=norm, raw=raw, start=match.start(), end=match.end()))
    return tuple(spans)


def _compute_unit_token_ranges(
    text: str, tokens: tuple[TokenSpan, ...]
) -> tuple[tuple[int, int], ...]:
    """Partition token indices into sentence/clause units delimited by . ! ? ; or newline."""
    if not tokens:
        return ()

    break_positions = [m.start() for m in _UNIT_BREAK_RE.finditer(text)]
    if not break_positions:
        return ((0, len(tokens)),)

    ranges: list[tuple[int, int]] = []
    unit_start = 0
    break_idx = 0
    for tok_idx, tok in enumerate(tokens):
        while break_idx < len(break_positions) and break_positions[break_idx] < tok.start:
            if tok_idx > unit_start:
                ranges.append((unit_start, tok_idx))
                unit_start = tok_idx
            break_idx += 1
    if unit_start < len(tokens):
        ranges.append((unit_start, len(tokens)))
    return tuple(ranges)


def freeze_candidate_turns(turns: Sequence[TurnRecord]) -> FrozenTranscript:
    """Freeze finalised candidate turns into an immutable, offset-indexed transcript.

    Interviewer turns are never indexed in `by_seq` so they can never be cited as candidate
    evidence; the immediately preceding interviewer spoken question is attached only as context.
    """
    ordered = sorted(turns, key=lambda t: t.seq)
    frozen_turns: list[FrozenTurn] = []
    by_seq: dict[int, FrozenTurn] = {}
    last_interviewer_q: str | None = None
    total_words = 0

    for turn in ordered:
        if turn.role == "interviewer":
            spoken = (turn.spoken_text or turn.text or "").strip()
            if spoken:
                last_interviewer_q = spoken
            continue

        if turn.role != "candidate":
            continue
        if turn.delivery_state == "discarded":
            continue
        if not turn.text or not turn.text.strip():
            continue

        tokens = tokenize_with_spans(turn.text)
        if not tokens:
            continue

        units = _compute_unit_token_ranges(turn.text, tokens)
        ft = FrozenTurn(
            seq=turn.seq,
            text=turn.text,
            topic_id=turn.topic_id,
            segment_ids=tuple(turn.segment_ids),
            audio_ms=turn.audio_ms,
            tokens=tokens,
            unit_token_ranges=units,
            asked_question=last_interviewer_q,
        )
        frozen_turns.append(ft)
        by_seq[ft.seq] = ft
        total_words += ft.word_count

    return FrozenTranscript(
        turns=tuple(frozen_turns),
        by_seq=by_seq,
        total_candidate_words=total_words,
    )
