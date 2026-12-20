"""Unit tests for M6 turn-taking helpers and silence nudge ladder."""

from __future__ import annotations

import pytest
from pydantic import SecretStr

from app.config import Settings
from app.interview.live import (
    CACHED_PHRASES,
    end_of_turn_gate_ms,
    is_backchannel,
    is_dangling,
    is_dont_know,
    is_repeat_request,
    silence_nudge,
)


def _settings(**overrides: int) -> Settings:
    return Settings(
        _env_file=None,
        ticket_secret=SecretStr("t"),
        status_token=SecretStr("s"),
        **overrides,
    )


@pytest.mark.parametrize(
    "word",
    [
        "and",
        "but",
        "so",
        "um",
        "uh",
        "the",
        "a",
        "to",
        "of",
        "with",
        "for",
        "was",
        "is",
        "because",
        "like",
        "which",
        "that",
    ],
)
def test_is_dangling_detects_all_spec_dangling_end_words(word: str) -> None:
    assert is_dangling(f"I rebuilt the Kafka payments consumer service {word}") is True
    assert is_dangling(f"I rebuilt the Kafka payments consumer service {word}.") is True
    assert is_dangling(f"I rebuilt the Kafka payments consumer service {word}...") is True


def test_is_dangling_detects_short_non_standalone_fragments_but_not_standalone_replies() -> None:
    for fragment in (
        "In my last role",
        "Let me think",
        "Good question",
        "At Finlytics",
        "Well, basically",
        "The database layer",
    ):
        assert is_dangling(fragment) is True, fragment

    for standalone in (
        "Yes, I have.",
        "No.",
        "No, thanks.",
        "Okay.",
        "Got it.",
        "That's it.",
        "I don't know.",
        "Can you repeat that?",
        "No questions.",
        "I'm ready.",
        "I rebuilt the Kafka consumer service with batching and cut end-to-end lag.",
        "",
        "   ",
    ):
        assert is_dangling(standalone) is False, standalone


def test_is_backchannel_accepts_up_to_two_backchannel_words_and_rejects_others() -> None:
    for phrase in (
        "ok",
        "Okay.",
        "yeah!",
        "Yes",
        "mm",
        "mm-hmm",
        "Hmm.",
        "uh-huh",
        "Right.",
        "sure",
        "Got it.",
        "Yeah, okay.",
        "ok sure",
    ):
        assert is_backchannel(phrase) is True, phrase

    for phrase in (
        "",
        "got",
        "it",
        "yes I did",
        "yeah okay sure",
        "I built the pipeline",
    ):
        assert is_backchannel(phrase) is False, phrase


def test_is_dont_know_matches_honest_gaps_without_false_positive_on_long_answers() -> None:
    for gap in (
        "I don't know.",
        "Honestly, I'm not sure about that.",
        "No idea, sorry.",
        "I haven't worked with Kubernetes before.",
        "I've never used Redis.",
        "I can't recall the details.",
        "Pass.",
        "Let's skip this one.",
    ):
        assert is_dont_know(gap) is True, gap

    substantive = (
        "I'm not sure of the exact millisecond number, but I rebuilt the consumer service "
        "with database write batching and a retry queue using exponential backoff, which "
        "cut end-to-end lag from five minutes to under thirty seconds."
    )
    assert is_dont_know(substantive) is False
    assert is_dont_know("I owned the Kafka pipeline at Finlytics.") is False
    # Hedged but substantive answers must NOT be misclassified as gaps
    for hedged in (
        "Not sure about exact numbers. I added batching and backoff, and lag dropped "
        "from five minutes to thirty seconds.",
        "I never used Kafka before that job, so I learned it and rebuilt the consumer "
        "with batching and retries.",
        "I don't remember the exact p99, I think it went from 400 ms to 60 ms "
        "after I added the index.",
    ):
        assert is_dont_know(hedged) is False, hedged


def test_is_repeat_request_matches_rephrase_and_repeat_without_false_positives() -> None:
    for req in (
        "Could you repeat that?",
        "Can you repeat the question?",
        "Say that again, please.",
        "Could you rephrase the question?",
        "Sorry, I missed that.",
        "I didn't catch that.",
        "Pardon?",
        "Come again?",
        "What was the question?",
    ):
        assert is_repeat_request(req) is True, req

    for normal_answer in (
        "We had to repeat the migration twice on the staging cluster before prod.",
        "We missed that deadline by two days, so I added an alert.",
        "I missed that edge case in review, so I added a regression test.",
        "I didn't get that promotion, but I led the migration anyway.",
        "Then I had to repeat it for every region.",
    ):
        assert is_repeat_request(normal_answer) is False, normal_answer


def test_end_of_turn_gate_ms_covers_short_open_closing_and_dangling_rules() -> None:
    s = _settings()
    complete = "I rebuilt the consumer service with batching and cut lag to thirty seconds."

    assert end_of_turn_gate_ms("short", 4, 2.0, "Yes, I have.", s) == s.turn_gate_short_ms
    assert end_of_turn_gate_ms("short", 5, 2.0, "Yes, I worked with", s) == 1400

    # Open brief: <30 words OR <8s
    assert end_of_turn_gate_ms("open", 20, 12.0, complete, s) == s.turn_gate_open_brief_ms
    assert end_of_turn_gate_ms("open", 40, 5.0, complete, s) == s.turn_gate_open_brief_ms

    # Open long and complete: >=30 words AND >=8s
    assert end_of_turn_gate_ms("open", 40, 12.0, complete, s) == s.turn_gate_open_long_ms

    # Open long but dangling -> max(gate, 1400)
    assert end_of_turn_gate_ms("open", 40, 12.0, "I chose Redis over Memcached because", s) == 1400

    # Custom high gate stays above 1400
    high = _settings(turn_gate_open_long_ms=1750)
    assert (
        end_of_turn_gate_ms("open", 40, 12.0, "I chose Redis over Memcached because", high) == 1750
    )

    # Closing phrases override to turn_gate_closing_ms
    for closing in (
        "I added batching and exponential backoff, that's it.",
        "And that's all.",
        "We cut lag to thirty seconds, so yeah.",
        "Yeah, that's about it.",
    ):
        assert end_of_turn_gate_ms("open", 10, 3.0, closing, s) == s.turn_gate_closing_ms

    # Closing phrase followed by a dangling word is NOT closing
    assert end_of_turn_gate_ms("open", 40, 12.0, "That's it and", s) == 1400


def test_silence_nudge_fires_15_30_60_each_once_and_never_goes_backwards() -> None:
    nudged: set[int] = set()
    assert silence_nudge(0.0, nudged) is None
    assert silence_nudge(14.9, nudged) is None

    res15 = silence_nudge(15.0, nudged)
    assert res15 == (15, CACHED_PHRASES["take_your_time"])
    assert nudged == set()  # pure: does not mutate caller's set

    nudged.add(15)
    assert silence_nudge(25.0, nudged) is None

    res30 = silence_nudge(30.0, nudged)
    assert res30 is not None
    assert res30[0] == 30
    assert "rephrase" in res30[1].lower()
    assert "move on" in res30[1].lower()

    nudged.add(30)
    assert silence_nudge(59.9, nudged) is None

    res60 = silence_nudge(60.0, nudged)
    assert res60 is not None
    assert res60[0] == 60
    assert "connection" in res60[1].lower()

    nudged.add(60)
    assert silence_nudge(120.0, nudged) is None

    # Jump straight to 35s with no prior nudges -> fires 30, then never falls back to 15
    jumped = silence_nudge(35.0, set())
    assert jumped is not None and jumped[0] == 30
    assert silence_nudge(36.0, {30}) is None
