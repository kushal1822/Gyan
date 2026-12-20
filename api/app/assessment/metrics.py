"""Pure-Python delivery metrics and latency percentiles derived from persisted turns."""

from __future__ import annotations

import math
from collections.abc import Sequence

from app.core.types import DeliveryMetrics, TurnRecord

_DELAY_MS_KEYS = (
    "response_delay_ms",
    "candidate_response_delay_ms",
    "user_response_delay_ms",
    "answer_delay_ms",
    "turn_gap_ms",
)


def _percentile(values: list[float], pct: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    k = (len(ordered) - 1) * pct / 100.0
    lo = math.floor(k)
    hi = math.ceil(k)
    return round(ordered[lo] + (ordered[hi] - ordered[lo]) * (k - lo), 1)


def _as_positive_float(val: object) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    fval = float(val)
    if math.isnan(fval) or math.isinf(fval) or fval < 0:
        return None
    return fval


def compute_delivery_metrics(
    turns: Sequence[TurnRecord],
    *,
    active_elapsed_s: float | None = None,
) -> DeliveryMetrics:
    """Compute observational delivery metrics from turns without inventing missing timing."""
    answers = 0
    interruptions = 0
    timed_words = 0
    cand_audio_ms = 0
    intv_audio_ms = 0
    longest_ms: int | None = None
    delays_s: list[float] = []
    timestamps = []

    for turn in turns:
        if turn.created_at is not None:
            timestamps.append(turn.created_at)

        if turn.role == "interviewer":
            if turn.interrupted:
                interruptions += 1
            if turn.audio_ms is not None and turn.audio_ms > 0:
                intv_audio_ms += turn.audio_ms
            continue

        if turn.role != "candidate":
            continue
        if not turn.text or not turn.text.strip():
            continue

        answers += 1
        words = len(turn.text.split())
        if turn.audio_ms is not None and turn.audio_ms > 0:
            timed_words += words
            cand_audio_ms += turn.audio_ms
            if longest_ms is None or turn.audio_ms > longest_ms:
                longest_ms = turn.audio_ms

        lat = turn.latency or {}
        delay_sec: float | None = None
        if "response_delay_s" in lat:
            delay_sec = _as_positive_float(lat.get("response_delay_s"))
        else:
            for key in _DELAY_MS_KEYS:
                if key in lat:
                    ms_val = _as_positive_float(lat.get(key))
                    if ms_val is not None:
                        delay_sec = ms_val / 1000.0
                        break
        if delay_sec is not None:
            delays_s.append(delay_sec)

    wpm: float | None = None
    if cand_audio_ms > 0 and timed_words > 0:
        wpm = round(timed_words / (cand_audio_ms / 60_000.0), 1)

    longest_answer_s: float | None = (
        round(longest_ms / 1000.0, 1) if longest_ms is not None else None
    )

    talk_ratio: float | None = None
    if cand_audio_ms > 0:
        cand_s = cand_audio_ms / 1000.0
        if active_elapsed_s is not None and active_elapsed_s > 0:
            talk_ratio = round(min(1.0, cand_s / active_elapsed_s), 2)
        elif intv_audio_ms > 0:
            talk_ratio = round(cand_audio_ms / (cand_audio_ms + intv_audio_ms), 2)
        elif len(timestamps) >= 2:
            span_s = (max(timestamps) - min(timestamps)).total_seconds()
            if span_s > 0:
                talk_ratio = round(min(1.0, cand_s / max(span_s, cand_s)), 2)

    avg_delay_s: float | None = round(sum(delays_s) / len(delays_s), 2) if delays_s else None

    return DeliveryMetrics(
        words_per_minute=wpm,
        talk_ratio=talk_ratio,
        avg_response_delay_s=avg_delay_s,
        longest_answer_s=longest_answer_s,
        answers=answers,
        interruptions=interruptions,
    )


def compute_latency_summary(turns: Sequence[TurnRecord]) -> dict[str, float | int | None]:
    """Compute p50/p90 turn latency (ms) preferring ear_to_ear_ms over server_total_ms."""
    ear_values: list[float] = []
    server_values: list[float] = []

    for turn in turns:
        lat = turn.latency or {}
        e2e = _as_positive_float(lat.get("ear_to_ear_ms"))
        if e2e is not None:
            ear_values.append(e2e)
        srv = _as_positive_float(lat.get("server_total_ms"))
        if srv is not None:
            server_values.append(srv)

    chosen = ear_values if ear_values else server_values
    return {
        "p50_ms": _percentile(chosen, 50),
        "p90_ms": _percentile(chosen, 90),
        "n": len(chosen),
    }
