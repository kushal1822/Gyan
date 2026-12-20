"""Unit tests for fixed speech helpers, TagParser, TTS sanitizer, and ReplyChunker."""

from __future__ import annotations

from app.core.types import EvidenceItem, InterviewPlan, Requirement, Topic
from app.interview.live import (
    CACHED_PHRASES,
    ParsedTag,
    ReplyChunker,
    TagParser,
    closing_text,
    greeting_text,
    sanitize_for_tts,
)


def _sample_plan(role_title: str = "Senior Backend Engineer") -> InterviewPlan:
    return InterviewPlan(
        role_title=role_title,
        requirements=[
            Requirement(
                id="R1",
                text="Operate Kafka pipelines at scale",
                jd_quote="experience operating Kafka at scale",
                priority="must",
            ),
        ],
        evidence_map=[
            EvidenceItem(
                req_id="R1",
                resume_quote="Owned the payments event pipeline on Kafka",
                status="strong_claim",
            ),
        ],
        topics=[
            Topic(
                id="T1",
                name="Kafka pipeline at Finlytics",
                requirement_ids=["R1"],
                weight=2,
                applicable_checks=["own_actions", "mechanism", "result", "judgement"],
                anchors={"1": "vague", "2": "partial", "3": "solid", "4": "deep"},
                opening_question=(
                    "You owned the Kafka payments pipeline at Finlytics. "
                    "Walk me through a tricky issue you fixed."
                ),
                probe_angles=["own_actions", "measurement", "failure_handling"],
                budget_s=120,
                max_followups=2,
                question_kind="open",
            ),
        ],
        keyterms=["Finlytics", "Kafka"],
        candidate_brief="Backend engineer with 3 years on Kafka pipelines at Finlytics.",
        jd_digest="Senior backend role focused on Kafka, Kubernetes, and on-call ownership.",
    )


def test_cached_phrases_contains_all_required_keys_and_exact_strings() -> None:
    required_keys = {
        "welcome_back",
        "take_your_time",
        "missed_that",
        "keep_to_interview",
        "wrap_warning",
        "bridge_next",
        "one_moment",
        "typed_mode",
    }
    assert required_keys <= set(CACHED_PHRASES)
    for key in required_keys:
        assert isinstance(CACHED_PHRASES[key], str)
        assert CACHED_PHRASES[key].strip()
    assert CACHED_PHRASES["missed_that"] == "Sorry, I missed that. Could you say it again?"
    assert CACHED_PHRASES["bridge_next"] == "Thanks, let's move on."
    assert CACHED_PHRASES["take_your_time"] == "Take your time."


def test_greeting_text_includes_disclosure_controls_and_stays_under_45_words() -> None:
    text = greeting_text(_sample_plan())
    words = text.split()
    lower = text.lower()

    assert len(words) <= 45
    assert "gyan" in lower
    assert "ai" in lower
    assert "practice" in lower
    assert "hiring" in lower
    assert "transcript" in lower
    assert "audio" in lower
    assert "space" in lower
    assert "done" in lower
    assert "interrupt" in lower
    assert "gnani" not in lower
    assert "?" not in text


def test_greeting_text_stays_under_45_words_with_very_long_role_title() -> None:
    long_role = (
        "Principal Distinguished Staff Platform Infrastructure Distributed Systems "
        "Reliability Cloud Architect Engineer Level Seven"
    )
    text = greeting_text(_sample_plan(role_title=long_role))
    assert len(text.split()) <= 45
    assert "gyan" in text.lower()


def test_greeting_text_expands_csharp_dotnet_and_nodejs_role_titles() -> None:
    assert "C sharp Developer" in greeting_text(_sample_plan(role_title="C# Developer"))
    assert "dot net Engineer" in greeting_text(_sample_plan(role_title=".NET Engineer"))
    assert "Node J S Backend Engineer" in greeting_text(
        _sample_plan(role_title="Node.js Backend Engineer")
    )


def test_closing_text_is_two_short_sentences_with_no_question() -> None:
    text = closing_text(_sample_plan())
    assert "?" not in text
    assert "feedback" in text.lower()
    sentences = [s.strip() for s in text.split(".") if s.strip()]
    assert len(sentences) == 2
    assert len(text.split()) <= 30


# ---------------------------------------------------------------- TagParser


def _run_tag_parser(deltas: list[str]) -> tuple[list[ParsedTag], ParsedTag, str]:
    parser = TagParser()
    emitted_tags: list[ParsedTag] = []
    chunks: list[str] = []
    for delta in deltas:
        tag, speakable = parser.feed(delta)
        if tag is not None:
            emitted_tags.append(tag)
        if speakable:
            chunks.append(speakable)
    final_tag, tail = parser.finish()
    if tail:
        chunks.append(tail)
    return emitted_tags, final_tag, "".join(chunks)


def test_tag_parser_handles_probe_split_across_deltas_and_normalises_angle() -> None:
    deltas = [
        " ",
        "[",
        "PRO",
        "BE:",
        "Failure",
        " ",
        "Handling",
        "]",
        "  ",
        "How did ",
        "it recover?",
    ]
    emitted, final_tag, spoken = _run_tag_parser(deltas)

    expected = ParsedTag(kind="probe", angle="failure_handling")
    assert emitted == [expected]
    assert final_tag == expected
    assert spoken == "How did it recover?"


def test_tag_parser_accepts_exact_24_char_probe_tag() -> None:
    raw = "[PROBE:failure_handling] What broke first?"
    assert len("[PROBE:failure_handling]") == 24
    emitted, final_tag, spoken = _run_tag_parser([raw])

    assert emitted == [ParsedTag(kind="probe", angle="failure_handling")]
    assert final_tag == ParsedTag(kind="probe", angle="failure_handling")
    assert spoken == "What broke first?"


def test_tag_parser_accepts_next_and_wrap_tags() -> None:
    emitted_n, final_n, spoken_n = _run_tag_parser(["[NEXT] Got it, thanks."])
    assert emitted_n == [ParsedTag(kind="next", angle=None)]
    assert final_n == ParsedTag(kind="next", angle=None)
    assert spoken_n == "Got it, thanks."

    emitted_w, final_w, spoken_w = _run_tag_parser(["\n[wrap] ", "Thanks for your time."])
    assert emitted_w == [ParsedTag(kind="wrap", angle=None)]
    assert final_w == ParsedTag(kind="wrap", angle=None)
    assert spoken_w == "Thanks for your time."


def test_tag_parser_flows_immediately_when_first_non_ws_char_is_not_bracket() -> None:
    parser = TagParser()
    assert parser.feed("   ") == (None, "")
    tag, text = parser.feed("Tell me about ")
    assert tag == ParsedTag(kind="unknown", angle=None)
    assert text == "Tell me about "
    assert parser.feed("your cache.") == (None, "your cache.")
    assert parser.finish() == (ParsedTag(kind="unknown", angle=None), "")


def test_tag_parser_drops_junk_and_empty_probe_tags_without_speaking_them() -> None:
    for raw, expected_spoken in [
        ("[JUNK] Tell me more.", "Tell me more."),
        ("[REDACTED_EMAIL] Walk me through it.", "Walk me through it."),
        ("[PROBE:] What happened?", "What happened?"),
        ("[NEXT:extra] Okay.", "Okay."),
    ]:
        emitted, final_tag, spoken = _run_tag_parser([raw])
        assert emitted == [ParsedTag(kind="unknown", angle=None)]
        assert final_tag == ParsedTag(kind="unknown", angle=None)
        assert spoken == expected_spoken
        assert "[" not in spoken


def test_tag_parser_drops_unclosed_bracket_after_24_chars_and_releases_rest() -> None:
    # 24 chars of unclosed bracket buffer followed by speakable text
    prefix_24 = "[abcdefghijklmnopqrstuvw"
    assert len(prefix_24) == 24
    emitted, final_tag, spoken = _run_tag_parser([prefix_24[:10], prefix_24[10:] + "Hello there."])

    assert emitted == [ParsedTag(kind="unknown", angle=None)]
    assert final_tag == ParsedTag(kind="unknown", angle=None)
    assert spoken == "Hello there."


def test_tag_parser_drops_oversize_probe_tags_and_double_brackets_without_leaking_tail() -> None:
    for deltas, expected_spoken in [
        (["[PROBE:personal_contribution] Which part did you build?"], "Which part did you build?"),
        (
            ["[PROBE:personal_", "contribution", "] ", "Which part did you build?"],
            "Which part did you build?",
        ),
        (["[PROBE:trade_off_reasoning] Why Redis?"], "Why Redis?"),
        (["[[NEXT]] Okay."], "Okay."),
    ]:
        emitted, final_tag, spoken = _run_tag_parser(deltas)
        assert emitted == [ParsedTag(kind="unknown", angle=None)]
        assert final_tag == ParsedTag(kind="unknown", angle=None)
        assert spoken == expected_spoken
        assert "]" not in spoken


def test_tag_parser_finish_drops_truncated_unclosed_bracket_and_handles_empty() -> None:
    emitted, final_tag, spoken = _run_tag_parser(["[PRO", "BE:res"])
    assert emitted == []
    assert final_tag == ParsedTag(kind="unknown", angle=None)
    assert spoken == ""

    emitted2, final_tag2, spoken2 = _run_tag_parser(["", "   "])
    assert emitted2 == []
    assert final_tag2 == ParsedTag(kind="unknown", angle=None)
    assert spoken2 == ""


# ---------------------------------------------------------------- sanitize_for_tts


def test_sanitize_strips_redacted_tags_think_blocks_markdown_emoji_and_urls() -> None:
    raw = (
        "<think>I should probe ownership now.</think>\n"
        "[PROBE:own_actions] **Got it** 🚀! Contact [REDACTED_EMAIL] or see "
        "[the docs](https://example.com/docs) and www.internal.test/runbook.\n"
        "- Check `pgBouncer` pooling\n"
        "```python\nprint('secret')\n```\n"
        "What did *you* personally change?"
    )
    cleaned = sanitize_for_tts(raw)

    assert "I should probe" not in cleaned
    assert "REDACTED" not in cleaned
    assert "PROBE" not in cleaned
    assert "[" not in cleaned and "]" not in cleaned
    assert "https://" not in cleaned and "www.internal.test" not in cleaned
    assert "🚀" not in cleaned
    assert "**" not in cleaned and "`" not in cleaned and "```" not in cleaned
    assert "print('secret')" not in cleaned
    assert "Got it" in cleaned
    assert "the docs" in cleaned
    assert "pgBouncer" in cleaned
    assert "What did you personally change?" in cleaned


def test_sanitize_strips_unclosed_think_block() -> None:
    assert sanitize_for_tts("Got it. <think>trailing thought never closed") == "Got it."


def test_sanitize_expands_tech_terms_and_abbreviations_without_false_positives() -> None:
    raw = "You used C#, k8s, .NET, and Node.js, e.g. for queues, i.e. async jobs."
    cleaned = sanitize_for_tts(raw)
    assert cleaned == (
        "You used C sharp, Kubernetes, dot net, and Node J S, "
        "for example for queues, that is async jobs."
    )

    # Ensure word boundaries prevent corrupting normal words
    safe = sanitize_for_tts("Check the peg. Eat the pie. Visit mynet.")
    assert "for example" not in safe
    assert "that is" not in safe
    assert "dot net" not in safe


def test_sanitize_caps_at_60_words_on_sentence_boundary() -> None:
    s1 = " ".join(f"word{i}" for i in range(25)) + "."
    s2 = " ".join(f"term{i}" for i in range(25)) + "?"
    s3 = " ".join(f"extra{i}" for i in range(25)) + "."
    cleaned = sanitize_for_tts(f"{s1} {s2} {s3}")

    assert len(cleaned.split()) == 50
    assert cleaned.endswith("?")
    assert "extra0" not in cleaned

    # Run-on with no sentence boundary still hard-caps at <=60 words
    run_on = " ".join(f"tok{i}" for i in range(85))
    capped = sanitize_for_tts(run_on)
    assert len(capped.split()) <= 60


def test_sanitize_replaces_abusive_reply_with_cached_phrase_without_tech_false_positives() -> None:
    assert (
        sanitize_for_tts("That was a fucking terrible architecture.")
        == CACHED_PHRASES["keep_to_interview"]
    )
    # Normal engineering terms must pass untouched
    tech = "Did you kill the stale worker process and abort the retry class?"
    assert sanitize_for_tts(tech) == tech


# ---------------------------------------------------------------- ReplyChunker


def test_reply_chunker_splits_at_first_clause_with_at_least_four_words_and_caps_at_two() -> None:
    chunker = ReplyChunker()
    text = "Got it. In the Kafka pipeline, how did you measure lag? What broke next? Why?"
    chunks: list[str] = []
    for word in text.split(" "):
        chunks.extend(chunker.feed(word + " "))
    tail = chunker.flush()
    if tail is not None:
        chunks.append(tail)

    assert len(chunks) == 2
    assert chunks[0] == "Got it. In the Kafka pipeline,"
    assert chunks[1] == "how did you measure lag? What broke next? Why?"
    assert chunker.flush() is None


def test_reply_chunker_supports_em_dash_semicolon_and_ignores_numbers_and_decimals() -> None:
    chunker = ReplyChunker()
    out = chunker.feed("Version 2.0 handled 3,000 requests—how did you scale it? And why?")
    tail = chunker.flush()
    assert out == ["Version 2.0 handled 3,000 requests—"]
    assert tail == "how did you scale it? And why?"

    c2 = ReplyChunker()
    out2 = c2.feed("You rebuilt the service; what metric proved it worked?")
    assert out2 == ["You rebuilt the service;"]
    assert c2.flush() == "what metric proved it worked?"


def test_reply_chunker_does_not_split_decimal_or_thousands_across_delta_boundaries() -> None:
    c1 = ReplyChunker()
    chunks1: list[str] = []
    for delta in ("We moved to version 2", ".", "0 last year, right?"):
        chunks1.extend(c1.feed(delta))
    tail1 = c1.flush()
    if tail1 is not None:
        chunks1.append(tail1)
    assert chunks1 == ["We moved to version 2.0 last year,", "right?"]

    c2 = ReplyChunker()
    chunks2: list[str] = []
    for delta in ("You handled about 3", ",", "000 requests per second there?"):
        chunks2.extend(c2.feed(delta))
    tail2 = c2.flush()
    if tail2 is not None:
        chunks2.append(tail2)
    assert chunks2 == ["You handled about 3,000 requests per second there?"]

    c3 = ReplyChunker()
    chunks3: list[str] = []
    for delta in ("You rebuilt the Node", ".", "js service; how did it scale?"):
        chunks3.extend(c3.feed(delta))
    tail3 = c3.flush()
    if tail3 is not None:
        chunks3.append(tail3)
    assert chunks3 == ["You rebuilt the Node.js service;", "how did it scale?"]


def test_reply_chunker_short_or_empty_replies() -> None:
    c_short = ReplyChunker()
    assert c_short.feed("Tell me more.") == []
    assert c_short.flush() == "Tell me more."
    assert c_short.flush() is None

    c_empty = ReplyChunker()
    assert c_empty.feed("   ") == []
    assert c_empty.flush() is None
