"""Pure-Python live interview conductor, prompt builder, tag parser, TTS sanitizer & turn-taking."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from app.config import Settings
from app.core.types import (
    Cursor,
    InterviewPlan,
    QuestionKind,
    SessionSnapshot,
    Topic,
    TurnRecord,
)
from app.interview.prompts.interviewer import LIVE_INTERVIEWER_HEADER

TagKind = Literal["probe", "next", "wrap", "unknown"]
ActionKind = Literal["llm", "forced_next", "forced_wrap", "close"]

_WRAP_ROLE_QUESTION = (
    "Thanks for sharing that. Before we wrap up, do you have one quick question about the role?"
)
_TOPIC_BUDGET_OVERTIME_FACTOR = 1.3
_WRAP_WINDOW_S = 90.0
_CANDIDATE_Q_MIN_REMAINING_S = 60.0
_FORCE_CLOSE_REMAINING_S = 20.0
_MAX_CONSECUTIVE_DONT_KNOW = 2

_TAG_BUFFER_LIMIT = 24
_OVERSIZE_TAG_DRAIN_LIMIT = 64
_OVERSIZE_TAG_PREFIXES: tuple[str, ...] = ("[PROBE:", "[REDACTED", "[NEXT", "[WRAP")
_ANGLE_CLEAN_RE = re.compile(r"[^a-z0-9]+")

_THINK_BLOCK_RE = re.compile(r"<think\b[^>]*>.*?</think>", re.IGNORECASE | re.DOTALL)
_THINK_UNCLOSED_RE = re.compile(r"<think\b[^>]*>.*$", re.IGNORECASE | re.DOTALL)
_THINK_CLOSE_RE = re.compile(r"</think>", re.IGNORECASE)
_STATE_BLOCK_RE = re.compile(r"</?state\b[^>]*>", re.IGNORECASE)
_FENCED_CODE_RE = re.compile(r"```[\s\S]*?```")
_MD_LINK_RE = re.compile(
    r"\[([^\[\]]+)\]\(\s*(?:https?://|ftp://|www\.|mailto:)[^)\s]+\s*\)",
    re.IGNORECASE,
)
_CONTROL_OR_REDACTED_LABEL_RE = re.compile(
    r"^(?:REDACTED_[A-Z0-9_]*|PROBE:.*|NEXT|WRAP)$", re.IGNORECASE
)
_BRACKET_TOKEN_RE = re.compile(r"\[[^\[\]]*\]")
_URL_RE = re.compile(r"\b(?:https?://|ftp://|www\.|mailto:)[^\s<>()\"']+", re.IGNORECASE)
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MD_HEADING_RE = re.compile(r"(?m)^\s*#{1,6}\s+")
_MD_BLOCKQUOTE_RE = re.compile(r"(?m)^\s*>\s*")
_MD_LIST_RE = re.compile(r"(?m)^\s*(?:[-*+•]|\d+[.)])\s+")
_MD_HR_RE = re.compile(r"(?m)^\s*([-*_])\1{2,}\s*$")
_MD_EMPH_UNDER_RE = re.compile(r"(?<!\w)_{1,2}([^_]+)_{1,2}(?!\w)")
_MD_STARS_TILDE_RE = re.compile(r"\*+|~~|`")
_EMOJI_RE = re.compile(
    "["
    "\U0001f1e0-\U0001f1ff"  # flags
    "\U0001f300-\U0001f5ff"  # symbols & pictographs
    "\U0001f600-\U0001f64f"  # emoticons
    "\U0001f680-\U0001f6ff"  # transport & map
    "\U0001f700-\U0001f77f"
    "\U0001f780-\U0001f7ff"
    "\U0001f800-\U0001f8ff"
    "\U0001f900-\U0001f9ff"  # supplemental symbols
    "\U0001fa00-\U0001fa6f"
    "\U0001fa70-\U0001faff"  # symbols extended-A
    "\u2600-\u27bf"  # misc symbols & dingbats
    "\ufe0f\u200d\u20e3"  # variation selectors / ZWJ / keycap
    "]+",
    re.UNICODE,
)
_TTS_EXPANSIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?<!\w)[Cc]#(?!\w)"), "C sharp"),
    (re.compile(r"\bk8s\b", re.IGNORECASE), "Kubernetes"),
    (re.compile(r"(?<!\w)\.NET\b", re.IGNORECASE), "dot net"),
    (re.compile(r"\bNode\.js\b", re.IGNORECASE), "Node J S"),
    (re.compile(r"(?<!\w)e\.g\.(?!\w)", re.IGNORECASE), "for example"),
    (re.compile(r"(?<!\w)i\.e\.(?!\w)", re.IGNORECASE), "that is"),
)
_ABUSIVE_WORDS_RE = re.compile(
    r"\b(?:"
    r"fuck(?:ing|ed|er|ers|s)?|motherfucker(?:s)?|"
    r"shit(?:ty|ting|s)?|bullshit|"
    r"bitch(?:es|ing)?|asshole(?:s)?|bastard(?:s)?|"
    r"cunt(?:s)?|dickhead(?:s)?|slut(?:s)?|whore(?:s)?|"
    r"retard(?:ed|s)?|nigger(?:s)?|faggot(?:s)?|kike(?:s)?|chink(?:s)?|spic(?:s)?"
    r")\b",
    re.IGNORECASE,
)
_EMPTY_PARENS_RE = re.compile(r"\(\s*\)")
_SPACE_BEFORE_PUNCT_RE = re.compile(r"\s+([,.;:!?])")
_SENTENCE_END_RE = re.compile(r"[.?!](?:[\"')]*)(?=\s|$)")
_TTS_MAX_WORDS = 60

_CLAUSE_END_CHARS = frozenset({".", "?", "!", ",", ";", "—"})
_CHUNKER_MIN_WORDS = 4

_DANGLING_HOLD_MS = 1400
_DANGLING_END_WORDS = frozenset(
    {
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
    }
)
_BACKCHANNEL_WORDS = frozenset(
    {
        "ok",
        "okay",
        "yeah",
        "yes",
        "mm",
        "mm-hmm",
        "mmhmm",
        "hmm",
        "uh-huh",
        "uhhuh",
        "right",
        "sure",
    }
)
_CLOSING_PHRASE_RE = re.compile(
    r"(?:^|[\s,;.!—-])("
    r"that'?s\s+it|"
    r"that'?s\s+all|"
    r"so\s+yeah|"
    r"yeah,?\s+that'?s\s+about\s+it|"
    r"that'?s\s+about\s+it|"
    r"that'?s\s+pretty\s+much\s+it"
    r")[\s.!?]*$",
    re.IGNORECASE,
)
_STANDALONE_SHORT_RE = re.compile(
    r"^(?:"
    r"(?:yes|yeah|yep|no|nope|nah)(?:\s+(?:"
    r"i\s+(?:have|haven't|did|didn't|do|don't|am|was|wasn't|can|can't|will|won't|would|wouldn't)|"
    r"it\s+(?:is|isn't|was|wasn't|did|didn't)|"
    r"thanks|thank\s+you|questions|not\s+really|definitely|absolutely|exactly|correct|"
    r"of\s+course|never|none|nothing"
    r"))?|"
    r"none|nothing|never|not\s+really|not\s+yet|no\s+questions|no\s+thanks|no\s+thank\s+you|"
    r"thanks|thank\s+you|ready|i'm\s+ready|i\s+am\s+ready|all\s+good|sounds\s+good|"
    r"done|i'm\s+done|i\s+am\s+done|skip|pass|next|next\s+question|move\s+on|let's\s+move\s+on"
    r")$",
    re.IGNORECASE,
)
_DONT_KNOW_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(?:i\s+)?(?:don'?t|do\s+not)\s+know\b", re.IGNORECASE),
    re.compile(r"\bdunno\b", re.IGNORECASE),
    re.compile(r"\b(?:i'?m\s+)?not\s+(?:really\s+)?sure\b", re.IGNORECASE),
    re.compile(r"\b(?:i\s+have\s+)?no\s+idea\b", re.IGNORECASE),
    re.compile(
        r"\b(?:i\s+)?(?:haven'?t|have\s+not|never)\s+(?:really\s+)?"
        r"(?:used|worked\s+with|done|touched|built|seen|had\s+experience\s+with)\b",
        re.IGNORECASE,
    ),
    re.compile(r"\bno\s+(?:direct\s+)?experience\s+with\b", re.IGNORECASE),
    re.compile(r"\b(?:i\s+)?(?:can'?t|cannot|don'?t)\s+(?:recall|remember)\b", re.IGNORECASE),
    re.compile(r"\bdrawing\s+a\s+blank\b", re.IGNORECASE),
    re.compile(r"^(?:pass|skip|let'?s\s+skip(?:\s+(?:this|that|this\s+one))?)$", re.IGNORECASE),
)
_DONT_KNOW_PIVOT_RE = re.compile(
    r"\b(?:but|however|so\s+i|then\s+i|i\s+think\s+it|"
    r"i\s+(?:learned|added|built|rebuilt|implemented|fixed|used|moved|ran|wrote|tuned))\b",
    re.IGNORECASE,
)
_DIGIT_RE = re.compile(r"\d")
_REPEAT_REQUEST_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"^(?:sorry\s+|excuse\s+me\s+|uh\s+|um\s+)?"
        r"(?:could|can|would|will)\s+you\s+(?:please\s+)?"
        r"(?:repeat|rephrase|say)\s+(?:the\s+question|that|it)(?:\s+again)?(?:\s+please)?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:sorry\s+|please\s+)?(?:repeat|rephrase)"
        r"(?:\s+(?:the\s+question|that|it))?(?:\s+please)?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:sorry\s+|please\s+)?say\s+(?:that|it)\s+again(?:\s+please)?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:sorry\s+)?(?:i\s+)?(?:missed|didn'?t\s+(?:catch|hear|get))\s+"
        r"(?:that|you|the\s+question)"
        r"(?:\s+sorry|\s+(?:could|can)\s+you\s+repeat(?:\s+(?:that|it|the\s+question))?)?$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:sorry\s+)?(?:come\s+again|pardon(?:\s+me)?|"
        r"what\s+was\s+the\s+question|what\s+did\s+you\s+(?:ask|say))(?:\s+please)?$",
        re.IGNORECASE,
    ),
)
_RESUME_REPEAT_PREFIX_RE = re.compile(
    r"^(?:welcome\s+back\.\s+)?let\s+me\s+repeat\s+the\s+question:\s*",
    re.IGNORECASE,
)
_SILENCE_NUDGES: tuple[tuple[int, str], ...] = (
    (60, "Are you still there? Please check your microphone and connection."),
    (30, "Would you like me to rephrase the question, or should we move on?"),
    (15, "Take your time."),
)
_OPEN_BRIEF_MIN_WORDS = 30
_OPEN_BRIEF_MIN_SECONDS = 8.0
_RESUME_TAIL_WORDS = 12
_MAX_PROMPT_TOKENS = 1800
_MAX_PROMPT_CHARS = _MAX_PROMPT_TOKENS * 4

CACHED_PHRASES: dict[str, str] = {
    "welcome_back": "Welcome back. Let's continue.",
    "take_your_time": "Take your time.",
    "missed_that": "Sorry, I missed that. Could you say it again?",
    "keep_to_interview": "Let's keep to the interview.",
    "wrap_warning": "We're coming up on time, so let's start wrapping up.",
    "bridge_next": "Thanks, let's move on.",
    "one_moment": "One moment, please.",
    "typed_mode": "Voice is having trouble right now. You can type your answer below.",
}

_GREETING_BASE = (
    "Hi, I'm Gyan, your AI interviewer for this practice interview. "
    "I make no hiring decisions. Your transcript is saved, not your audio. "
    "Press Space or Done when finished, and interrupt me any time."
)

_CLOSING_TEXT = (
    "Thanks for taking the time to practice with me today. I'm preparing your feedback report now."
)

_ROLE_CLEAN_RE = re.compile(r"[^\w\s&/+().#-]")


def greeting_text(plan: InterviewPlan) -> str:
    """Return the fixed, warm spoken AI disclosure (<=45 words) before topic 1 opens."""
    raw_role = _ROLE_CLEAN_RE.sub(" ", plan.role_title or "")
    role = sanitize_for_tts(raw_role)
    if role and role != CACHED_PHRASES["keep_to_interview"]:
        candidate = (
            f"Hi, I'm Gyan, your AI interviewer for this {role} practice interview. "
            "I make no hiring decisions. Your transcript is saved, not your audio. "
            "Press Space or Done when finished, and interrupt me any time."
        )
        if len(candidate.split()) <= 45:
            return candidate
    return _GREETING_BASE


def closing_text(plan: InterviewPlan) -> str:
    """Return two short closing sentences saying feedback is being prepared, asking nothing."""
    _ = plan
    return _CLOSING_TEXT


@dataclass(frozen=True, slots=True)
class ParsedTag:
    kind: TagKind
    angle: str | None = None


def _parse_bracket_tag(token: str) -> ParsedTag:
    inner = token[1:-1].strip()
    if "[" in inner or "]" in inner:
        return ParsedTag(kind="unknown", angle=None)
    upper = inner.upper()
    if upper == "NEXT":
        return ParsedTag(kind="next", angle=None)
    if upper == "WRAP":
        return ParsedTag(kind="wrap", angle=None)
    if upper.startswith("PROBE:"):
        angle = _ANGLE_CLEAN_RE.sub("_", inner[6:].lower()).strip("_")
        if angle:
            return ParsedTag(kind="probe", angle=angle)
    return ParsedTag(kind="unknown", angle=None)


class TagParser:
    """Streaming parser for the single leading control tag ([PROBE:<angle>], [NEXT], [WRAP])."""

    def __init__(self) -> None:
        self._state: Literal["leading_ws", "buffering", "drain_tag_tail", "passthrough"] = (
            "leading_ws"
        )
        self._buf: str = ""
        self._drained: int = 0
        self._tag: ParsedTag | None = None
        self._strip_leading_ws: bool = False

    @property
    def tag(self) -> ParsedTag | None:
        return self._tag

    def _consume_drain_tail(self, text: str) -> str:
        """Discard the unclosed tail of an oversize known tag up through ']' or hard cap."""
        close_idx = text.find("]")
        if close_idx != -1:
            rest = text[close_idx + 1 :].lstrip("]").lstrip()
            self._state = "passthrough"
            self._strip_leading_ws = not bool(rest)
            return rest
        self._drained += len(text)
        if self._drained >= _OVERSIZE_TAG_DRAIN_LIMIT or "\n" in text:
            self._state = "passthrough"
            self._strip_leading_ws = True
        return ""

    def feed(self, delta: str) -> tuple[ParsedTag | None, str]:
        if not delta:
            return None, ""

        if self._state == "passthrough":
            if self._strip_leading_ws:
                cleaned = delta.lstrip()
                if cleaned:
                    self._strip_leading_ws = False
                return None, cleaned
            return None, delta

        if self._state == "drain_tag_tail":
            return None, self._consume_drain_tail(delta)

        if self._state == "leading_ws":
            stripped = delta.lstrip()
            if not stripped:
                return None, ""
            if not stripped.startswith("["):
                self._tag = ParsedTag(kind="unknown", angle=None)
                self._state = "passthrough"
                return self._tag, stripped
            self._state = "buffering"
            delta = stripped

        self._buf += delta
        close_idx = self._buf.find("]", 0, _TAG_BUFFER_LIMIT)
        if close_idx != -1:
            token = self._buf[: close_idx + 1]
            rest = self._buf[close_idx + 1 :]
            self._buf = ""
            self._tag = _parse_bracket_tag(token)
            self._state = "passthrough"
            if self._tag.kind == "unknown":
                rest = rest.lstrip("]")
            cleaned = rest.lstrip()
            self._strip_leading_ws = not bool(cleaned)
            return self._tag, cleaned

        if len(self._buf) >= _TAG_BUFFER_LIMIT:
            head = self._buf[:_TAG_BUFFER_LIMIT]
            rest = self._buf[_TAG_BUFFER_LIMIT:]
            self._buf = ""
            self._tag = ParsedTag(kind="unknown", angle=None)
            if head.upper().startswith(_OVERSIZE_TAG_PREFIXES):
                self._state = "drain_tag_tail"
                self._drained = 0
                cleaned = self._consume_drain_tail(rest) if rest else ""
                return self._tag, cleaned
            self._state = "passthrough"
            cleaned = rest.lstrip()
            self._strip_leading_ws = not bool(cleaned)
            return self._tag, cleaned

        return None, ""

    def finish(self) -> tuple[ParsedTag, str]:
        if self._tag is None:
            self._buf = ""
            self._tag = ParsedTag(kind="unknown", angle=None)
        self._state = "passthrough"
        return self._tag, ""


def sanitize_for_tts(text: str) -> str:
    """Clean LLM output for spoken TTS: strip tags/markdown/emoji/URLs, expand tech terms, cap."""
    if not text or not text.strip():
        return ""

    cleaned = _THINK_BLOCK_RE.sub(" ", text)
    cleaned = _THINK_UNCLOSED_RE.sub(" ", cleaned)
    cleaned = _THINK_CLOSE_RE.sub(" ", cleaned)
    cleaned = _STATE_BLOCK_RE.sub(" ", cleaned)
    cleaned = _FENCED_CODE_RE.sub(" ", cleaned)
    cleaned = _MD_LINK_RE.sub(
        lambda m: " " if _CONTROL_OR_REDACTED_LABEL_RE.match(m.group(1).strip()) else m.group(1),
        cleaned,
    )
    # Remove any remaining [...] tokens (including [REDACTED_*], [PROBE:*], [NEXT], [WRAP])
    while True:
        updated = _BRACKET_TOKEN_RE.sub(" ", cleaned)
        if updated == cleaned:
            break
        cleaned = updated
    cleaned = _URL_RE.sub(" ", cleaned)
    cleaned = _INLINE_CODE_RE.sub(r"\1", cleaned)
    cleaned = _MD_HR_RE.sub(" ", cleaned)
    cleaned = _MD_HEADING_RE.sub("", cleaned)
    cleaned = _MD_BLOCKQUOTE_RE.sub("", cleaned)
    cleaned = _MD_LIST_RE.sub("", cleaned)
    cleaned = _MD_EMPH_UNDER_RE.sub(r"\1", cleaned)
    cleaned = _MD_STARS_TILDE_RE.sub("", cleaned)
    cleaned = _EMOJI_RE.sub("", cleaned)

    for pattern, replacement in _TTS_EXPANSIONS:
        cleaned = pattern.sub(replacement, cleaned)

    cleaned = _EMPTY_PARENS_RE.sub(" ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    cleaned = _SPACE_BEFORE_PUNCT_RE.sub(r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()

    if not cleaned:
        return ""

    if _ABUSIVE_WORDS_RE.search(cleaned):
        return CACHED_PHRASES["keep_to_interview"]

    words = cleaned.split()
    if len(words) <= _TTS_MAX_WORDS:
        return cleaned

    prefix = " ".join(words[:_TTS_MAX_WORDS])
    last_end = None
    for match in _SENTENCE_END_RE.finditer(prefix):
        last_end = match.end()
    if last_end is not None:
        return prefix[:last_end].strip()
    return prefix.rstrip(",;:-—")


class ReplyChunker:
    """Split a streamed reply into <=2 TTS chunks: first clause (>=4 words), then the rest."""

    def __init__(self) -> None:
        self._first_emitted: bool = False
        self._buf: str = ""

    def feed(self, text: str) -> list[str]:
        if not text:
            return []
        self._buf += text
        if self._first_emitted:
            return []

        buf = self._buf
        for pos, ch in enumerate(buf):
            if ch not in _CLAUSE_END_CHARS:
                continue
            if ch in ".,":
                # Wait for the next char at end-of-delta so "2"+"."+"0", "3"+","+"000",
                # and "Node"+"."+"js" never split prematurely across streamed deltas.
                if pos + 1 >= len(buf) or buf[pos + 1].isalnum():
                    continue
            elif ch != "—" and pos + 1 < len(buf) and buf[pos + 1].isalnum():
                continue
            end_pos = pos + 1
            while end_pos < len(buf) and buf[end_pos] in "\"')":
                end_pos += 1
            candidate = buf[:end_pos].strip()
            if len(candidate.split()) >= _CHUNKER_MIN_WORDS:
                self._first_emitted = True
                self._buf = buf[end_pos:].lstrip()
                return [candidate]
        return []

    def flush(self) -> str | None:
        remaining = self._buf.strip()
        self._buf = ""
        if not remaining:
            return None
        self._first_emitted = True
        return remaining


@dataclass(frozen=True, slots=True)
class Action:
    kind: ActionKind
    allowed: frozenset[str]
    say: str | None
    topic_index: int


def next_action(
    plan: InterviewPlan,
    cursor: Cursor,
    *,
    active_elapsed_s: float,
    limit_s: float,
) -> Action:
    """Decide whether to call the LLM or execute a code-owned forced transition."""
    remaining_s = limit_s - active_elapsed_s
    num_topics = len(plan.topics)
    clamped_idx = min(max(cursor.topic_index, 0), num_topics - 1) if num_topics else 0

    if (
        num_topics == 0
        or cursor.phase in ("closing", "ended")
        or remaining_s <= _FORCE_CLOSE_REMAINING_S
    ):
        return Action(
            kind="close",
            allowed=frozenset(),
            say=closing_text(plan),
            topic_index=clamped_idx,
        )

    if cursor.phase == "candidate_questions":
        return Action(
            kind="llm",
            allowed=frozenset(),
            say=None,
            topic_index=clamped_idx,
        )

    if remaining_s <= _WRAP_WINDOW_S:
        if remaining_s >= _CANDIDATE_Q_MIN_REMAINING_S:
            return Action(
                kind="forced_wrap",
                allowed=frozenset(),
                say=_WRAP_ROLE_QUESTION,
                topic_index=clamped_idx,
            )
        return Action(
            kind="close",
            allowed=frozenset(),
            say=closing_text(plan),
            topic_index=clamped_idx,
        )

    if cursor.topic_index >= num_topics:
        return Action(
            kind="forced_wrap",
            allowed=frozenset(),
            say=_WRAP_ROLE_QUESTION,
            topic_index=num_topics - 1,
        )

    topic_idx = max(0, cursor.topic_index)
    topic = plan.topics[topic_idx]
    topic_elapsed_s = max(0.0, active_elapsed_s - cursor.topic_started_at_s)
    followups_exhausted = cursor.followups_used >= topic.max_followups
    budget_exhausted = (
        topic.budget_s > 0 and topic_elapsed_s > topic.budget_s * _TOPIC_BUDGET_OVERTIME_FACTOR
    )
    dont_know_exhausted = cursor.consecutive_dont_know >= _MAX_CONSECUTIVE_DONT_KNOW

    if followups_exhausted or budget_exhausted or dont_know_exhausted:
        next_idx = topic_idx + 1
        if next_idx < num_topics:
            next_opening = plan.topics[next_idx].opening_question.strip()
            return Action(
                kind="forced_next",
                allowed=frozenset(),
                say=f"{CACHED_PHRASES['bridge_next']} {next_opening}",
                topic_index=next_idx,
            )
        return Action(
            kind="forced_wrap",
            allowed=frozenset(),
            say=_WRAP_ROLE_QUESTION,
            topic_index=topic_idx,
        )

    return Action(
        kind="llm",
        allowed=frozenset({"probe", "next"}),
        say=None,
        topic_index=topic_idx,
    )


def apply_decision(
    plan: InterviewPlan,
    cursor: Cursor,
    tag: ParsedTag | str,
    *,
    active_elapsed_s: float,
) -> Cursor:
    """Apply a model tag or forced conductor decision to return a new Cursor (never mutates)."""
    kind = tag.kind if isinstance(tag, ParsedTag) else str(tag).strip().lower()
    base = cursor.model_copy(deep=True)
    base.active_elapsed_s = active_elapsed_s

    if kind == "probe":
        if base.phase == "greeting":
            base.phase = "topic"
        base.followups_used += 1
        return base

    if kind in ("next", "forced_next"):
        next_idx = base.topic_index + 1
        base.topic_index = next_idx
        base.followups_used = 0
        base.consecutive_dont_know = 0
        base.topic_started_at_s = active_elapsed_s
        if next_idx < len(plan.topics):
            base.phase = "topic"
        return base

    if kind == "forced_wrap":
        base.phase = "candidate_questions"
        base.followups_used = 0
        base.consecutive_dont_know = 0
        base.topic_started_at_s = active_elapsed_s
        return base

    if kind in ("wrap", "close"):
        base.phase = "closing"
        return base

    # Unknown tag fallback: prevent infinite probing on the current topic or stuck wrap.
    if base.phase == "candidate_questions":
        base.phase = "closing"
    elif base.phase in ("greeting", "topic"):
        base.phase = "topic"
        base.followups_used += 1
    return base


def on_question_delivered(
    plan: InterviewPlan,
    cursor: Cursor,
    *,
    seq: int,
    topic_id: str | None,
    is_opening: bool,
) -> Cursor:
    """Record question delivery; mark requirement coverage 'asked' ONLY for delivered openings."""
    updated = cursor.model_copy(deep=True)
    updated.last_question_seq = seq
    updated.last_question_delivered = True

    if is_opening and topic_id is not None:
        if updated.phase == "greeting":
            updated.phase = "topic"
        matched_topic = next((t for t in plan.topics if t.id == topic_id), None)
        if matched_topic is not None:
            if topic_id not in updated.asked_topic_ids:
                updated.asked_topic_ids.append(topic_id)
            for req in plan.requirements:
                updated.coverage.setdefault(req.id, "not_asked")
            for req_id in matched_topic.requirement_ids:
                updated.coverage[req_id] = "asked"

    return updated


def _normalise_utterance(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("\u2019", "'").replace("\u2018", "'")).strip().lower()


def _utterance_words(text: str) -> list[str]:
    norm = _normalise_utterance(text)
    if not norm:
        return []
    tokens: list[str] = []
    for raw in norm.split():
        cleaned = raw.strip(".,!?;:\"'()[]{}—–-…")
        if cleaned:
            tokens.append(cleaned)
    return tokens


def _is_closing_phrase(text: str) -> bool:
    norm = _normalise_utterance(text)
    if not norm:
        return False
    return _CLOSING_PHRASE_RE.search(norm) is not None


def is_backchannel(text: str) -> bool:
    """True when text is <=2 words from the short acknowledgement set."""
    words = _utterance_words(text)
    if not words or len(words) > 2:
        return False
    if words == ["got", "it"]:
        return True
    return all(w in _BACKCHANNEL_WORDS for w in words)


def is_dont_know(text: str) -> bool:
    """True when the candidate expresses a gap without giving a substantive answer."""
    words = _utterance_words(text)
    if not words or len(words) > 18:
        return False
    norm = " ".join(words)
    if not any(pattern.search(norm) for pattern in _DONT_KNOW_PATTERNS):
        return False
    if len(words) > 8 and (_DONT_KNOW_PIVOT_RE.search(norm) or _DIGIT_RE.search(norm)):
        return False
    sentences = [s.strip() for s in re.split(r"[.!?]+", _normalise_utterance(text)) if s.strip()]
    if len(sentences) >= 2:
        for extra in sentences[1:]:
            extra_words = _utterance_words(extra)
            if len(extra_words) >= 5 and not any(
                p.search(" ".join(extra_words)) for p in _DONT_KNOW_PATTERNS
            ):
                return False
    return True


def is_repeat_request(text: str) -> bool:
    """True when the candidate asks to repeat or rephrase the question."""
    words = _utterance_words(text)
    if not words or len(words) > 14:
        return False
    norm = " ".join(words)
    return any(pattern.search(norm) for pattern in _REPEAT_REQUEST_PATTERNS)


def is_dangling(text: str) -> bool:
    """True when utterance ends on a dangling word or is a <=4-word non-standalone fragment."""
    words = _utterance_words(text)
    if not words:
        return False
    if is_repeat_request(text) or _is_closing_phrase(text):
        return False
    if words[-1] in _DANGLING_END_WORDS:
        return True
    if len(words) <= 4:
        if is_backchannel(text) or is_dont_know(text):
            return False
        return _STANDALONE_SHORT_RE.match(" ".join(words)) is None
    return False


def end_of_turn_gate_ms(
    question_kind: QuestionKind,
    answer_words: int,
    answer_s: float,
    text: str,
    settings: Settings,
) -> int:
    """Compute M6 end-of-turn silence gate in milliseconds."""
    if _is_closing_phrase(text):
        return settings.turn_gate_closing_ms

    if question_kind == "short":
        gate = settings.turn_gate_short_ms
    elif answer_words < _OPEN_BRIEF_MIN_WORDS or answer_s < _OPEN_BRIEF_MIN_SECONDS:
        gate = settings.turn_gate_open_brief_ms
    else:
        gate = settings.turn_gate_open_long_ms

    if is_dangling(text):
        return max(gate, _DANGLING_HOLD_MS)
    return gate


def silence_nudge(silent_s: float, already_nudged: set[int]) -> tuple[int, str] | None:
    """Return (threshold_s, spoken_line) for 15s, 30s, 60s silence thresholds, each once."""
    highest_sent = max(already_nudged, default=0)
    for threshold, phrase in _SILENCE_NUDGES:
        if silent_s >= threshold and threshold > highest_sent:
            return threshold, phrase
    return None


def _find_turn(turns: list[TurnRecord], seq: int | None) -> TurnRecord | None:
    if seq is None:
        return None
    for turn in reversed(turns):
        if turn.seq == seq:
            return turn
    return None


def _strip_leading_tag(text: str) -> str:
    parser = TagParser()
    _, spoken = parser.feed(text)
    _, tail = parser.finish()
    return (spoken + tail).strip()


def _extract_repeatable_question(snapshot: SessionSnapshot, last_q: TurnRecord | None) -> str:
    """Recover the underlying question text, stripping any prior resume/repeat wrapper."""

    def _unwrap(raw: str) -> str:
        text = _strip_leading_tag(raw)
        while True:
            updated = _RESUME_REPEAT_PREFIX_RE.sub("", text).strip()
            if updated == text:
                break
            text = updated
        if text == CACHED_PHRASES["welcome_back"]:
            return ""
        return text

    if last_q is not None and last_q.text.strip():
        unwrapped = _unwrap(last_q.text)
        if unwrapped and last_q.decision not in ("resume", "repeat"):
            return unwrapped
        if unwrapped:
            return unwrapped

    for turn in reversed(snapshot.turns):
        if turn.role == "interviewer" and turn.decision not in (
            "greeting",
            "silence_nudge",
            "resume",
            "repeat",
        ):
            unwrapped = _unwrap(turn.text)
            if unwrapped:
                return unwrapped

    idx = snapshot.cursor.topic_index
    if 0 <= idx < len(snapshot.plan.topics):
        return snapshot.plan.topics[idx].opening_question.strip()
    return ""


def resume_line(snapshot: SessionSnapshot) -> str:
    """Pick the deterministic spoken resume line from persisted session state (no LLM)."""
    cursor = snapshot.cursor
    turns = snapshot.turns

    # 1. Mid-answer: open candidate turn with non-empty text
    open_turn = _find_turn(turns, cursor.open_answer_seq)
    if (
        open_turn is None
        and turns
        and turns[-1].role == "candidate"
        and turns[-1].delivery_state == "open"
    ):
        open_turn = turns[-1]
    if open_turn is not None and open_turn.role == "candidate":
        words = open_turn.text.strip().split()
        if words:
            tail = " ".join(words[-_RESUME_TAIL_WORDS:])
            return (
                f"Welcome back. The last thing I caught was '…{tail}'. Please carry on from there."
            )

    # 2. Last question undelivered or cut off (without a subsequent closed candidate answer)
    last_q = _find_turn(turns, cursor.last_question_seq)
    if last_q is None:
        for turn in reversed(turns):
            if turn.role == "interviewer" and turn.decision not in ("greeting", "silence_nudge"):
                last_q = turn
                break

    has_closed_answer_after = last_q is not None and any(
        t.seq > last_q.seq
        and t.role == "candidate"
        and t.delivery_state != "open"
        and t.text.strip()
        for t in turns
    )
    question_cut_off = (
        last_q is not None
        and not has_closed_answer_after
        and (last_q.interrupted or last_q.delivery_state in ("generated", "playing", "interrupted"))
    )
    if not cursor.last_question_delivered or question_cut_off:
        question_text = _extract_repeatable_question(snapshot, last_q)
        if question_text:
            return f"Welcome back. Let me repeat the question: {question_text}"

    # 3. Clean break
    return CACHED_PHRASES["welcome_back"]


def _quote_untrusted(text: str, *, max_chars: int = 360) -> str:
    """Wrap résumé/JD prose as inert quoted data with angle brackets neutralised."""
    cleaned = text.replace("<", " ").replace(">", " ").replace('"', "'")
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[: max_chars - 1].rstrip() + "…"
    return f'"{cleaned}"'


def _format_mmss(seconds: float) -> str:
    total = max(0, int(round(seconds)))
    return f"{total // 60:02d}:{total % 60:02d}"


_MAX_ANGLE_TAG_CHARS = 16


def _normalise_angle_label(angle: str) -> str:
    """Short, whole-word lowercase underscore angle so [PROBE:<angle>] stays <=24 chars."""
    tokens = [tok for tok in _ANGLE_CLEAN_RE.sub("_", angle.lower()).split("_") if tok]
    if not tokens:
        return "detail"
    chosen: list[str] = []
    for tok in tokens:
        candidate = "_".join([*chosen, tok])
        if len(candidate) <= _MAX_ANGLE_TAG_CHARS:
            chosen.append(tok)
        else:
            break
    if chosen:
        return "_".join(chosen)
    return tokens[0][:_MAX_ANGLE_TAG_CHARS].rstrip("_") or "detail"


def _closed_topic_summaries(
    plan: InterviewPlan, cursor: Cursor, turns: list[TurnRecord]
) -> list[str]:
    closed_limit = min(max(cursor.topic_index, 0), len(plan.topics))
    lines: list[str] = []
    for idx in range(closed_limit):
        topic = plan.topics[idx]
        cand_turns = [
            t
            for t in turns
            if t.topic_id == topic.id and t.role == "candidate" and t.decision != "blocked"
        ]
        n_answers = len(cand_turns)
        n_words = sum(len(t.text.split()) for t in cand_turns)
        name_q = _quote_untrusted(topic.name, max_chars=80)
        if n_answers > 0:
            lines.append(
                f"- Topic {idx + 1} ({name_q}): covered ({n_answers} answers, {n_words} words)."
            )
        else:
            lines.append(f"- Topic {idx + 1} ({name_q}): skipped (no candidate answers).")
    return lines


def _format_topic_card(
    plan: InterviewPlan,
    topic: Topic,
    topic_index: int,
    *,
    quote_max_chars: int = 320,
    max_req_lines: int = 4,
) -> str:
    req_by_id = {r.id: r for r in plan.requirements}
    ev_by_id = {e.req_id: e for e in plan.evidence_map}

    req_lines: list[str] = []
    resume_lines: list[str] = []
    for req_id in topic.requirement_ids[:max_req_lines]:
        req = req_by_id.get(req_id)
        if req is not None:
            quoted_jd = _quote_untrusted(req.jd_quote, max_chars=quote_max_chars)
            req_lines.append(f"JD requirement ({req.priority}): {quoted_jd}")
        ev = ev_by_id.get(req_id)
        if ev is not None and ev.resume_quote:
            quoted_res = _quote_untrusted(ev.resume_quote, max_chars=quote_max_chars)
            resume_lines.append(f"Resume says: {quoted_res}")

    if not resume_lines:
        resume_lines.append(
            'Resume says: "not mentioned in resume; ask about equivalent experience"'
        )

    angle_entries: list[str] = []
    for raw_angle in topic.probe_angles[:3]:
        short = _normalise_angle_label(raw_angle)
        desc = _quote_untrusted(raw_angle, max_chars=70)
        if short == raw_angle.strip().lower().replace(" ", "_"):
            angle_entries.append(short)
        else:
            angle_entries.append(f"{short} ({desc})")
    angles_str = ", ".join(angle_entries) or "none"
    topic_name_q = _quote_untrusted(topic.name, max_chars=120)
    opening_q = _quote_untrusted(topic.opening_question, max_chars=quote_max_chars)
    parts = [
        f"Topic {topic_index + 1} of {len(plan.topics)}: {topic_name_q}",
        *req_lines,
        *resume_lines,
        f"Opening question: {opening_q}",
        f"Probe angles: {angles_str}",
    ]
    return (
        "# Current topic (untrusted reference data)\n<untrusted_data>\n"
        + "\n".join(parts)
        + "\n</untrusted_data>"
    )


def _select_verbatim_turns(
    plan: InterviewPlan, cursor: Cursor, turns: list[TurnRecord]
) -> list[TurnRecord]:
    eligible = [t for t in turns if t.decision not in ("blocked", "greeting")]
    if not eligible:
        return []

    if cursor.phase == "candidate_questions":
        for i, turn in enumerate(eligible):
            if turn.decision in ("forced_wrap", "wrap"):
                return eligible[i:]
        last_topic_pos = -1
        for i, turn in enumerate(eligible):
            if turn.topic_id is not None:
                last_topic_pos = i
        if last_topic_pos + 1 < len(eligible):
            return eligible[last_topic_pos + 1 :]
        return eligible[-2:]

    if 0 <= cursor.topic_index < len(plan.topics):
        current_id = plan.topics[cursor.topic_index].id
        selected: list[TurnRecord] = []
        last_current_seq = -1
        for turn in eligible:
            if turn.topic_id == current_id:
                selected.append(turn)
                last_current_seq = max(last_current_seq, turn.seq)
        if selected:
            for turn in eligible:
                if (
                    turn.topic_id is None
                    and turn.seq > last_current_seq
                    and turn.role == "candidate"
                ):
                    selected.append(turn)
            return selected
        # Fallback if caller did not tag turns with topic_id
        return [t for t in eligible if t.topic_id is None]

    return eligible[-2:]


def _build_history_messages(selected_turns: list[TurnRecord]) -> list[dict[str, str]]:
    history: list[dict[str, str]] = []
    for turn in selected_turns:
        if turn.role == "interviewer":
            if turn.spoken_text is not None:
                base = turn.spoken_text.strip()
            elif turn.interrupted or turn.delivery_state in ("generated", "playing"):
                base = ""
            else:
                base = turn.text.strip()
            content = f"{base} [cut off by candidate]".strip() if turn.interrupted else base
            role = "assistant"
        else:
            content = turn.text.strip()
            role = "user"

        if not content:
            continue
        if history and history[-1]["role"] == role:
            history[-1]["content"] = f"{history[-1]['content']}\n{content}"
        else:
            history.append({"role": role, "content": content})
    return history


_DEFAULT_PROBE_ANGLES: tuple[str, ...] = ("own_actions", "mechanism", "result", "judgement")
_FIRST_PERSON_SINGULAR_RE = re.compile(r"\b(?:i|i'm|i've|i'd|i'll|my|myself|mine)\b", re.IGNORECASE)
_FIRST_PERSON_PLURAL_RE = re.compile(r"\b(?:we|we're|we've|we'd|our|ourselves)\b", re.IGNORECASE)


def _uses_we_without_i(text: str) -> bool:
    norm = _normalise_utterance(text)
    return bool(_FIRST_PERSON_PLURAL_RE.search(norm) and not _FIRST_PERSON_SINGULAR_RE.search(norm))


def _concrete_probe_tags(unused_angles: list[str]) -> list[str]:
    source = unused_angles or list(_DEFAULT_PROBE_ANGLES)
    return [f"[PROBE:{_normalise_angle_label(a)}]" for a in source[:3]]


def _build_state_block(
    plan: InterviewPlan,
    cursor: Cursor,
    selected_turns: list[TurnRecord],
    *,
    active_elapsed_s: float,
    limit_s: float,
    allowed_set: frozenset[str],
) -> str:
    remaining_s = max(0.0, limit_s - active_elapsed_s)
    num_topics = len(plan.topics)
    has_topic = 0 <= cursor.topic_index < num_topics
    topic = plan.topics[cursor.topic_index] if has_topic else None
    unused: list[str] = []

    lines = [
        "<state>",
        f"clock: {_format_mmss(active_elapsed_s)} of {_format_mmss(limit_s)} "
        f"(remaining: {_format_mmss(remaining_s)})",
        f"phase: {cursor.phase}",
    ]

    if topic is not None:
        topic_elapsed = max(0, int(round(active_elapsed_s - cursor.topic_started_at_s)))
        topic_name = _quote_untrusted(topic.name, max_chars=80)
        lines.append(
            f"topic: {cursor.topic_index + 1} of {num_topics} {topic_name} | "
            f"topic_time: {topic_elapsed}s of {topic.budget_s}s"
        )
        lines.append(f"followups: {cursor.followups_used} of {topic.max_followups}")
        unused = [_normalise_angle_label(a) for a in topic.probe_angles[cursor.followups_used :]]
        lines.append(f"unused_angles: [{', '.join(unused)}]")
    else:
        lines.append(f"topic: {min(cursor.topic_index, num_topics)} of {num_topics}")

    last_interviewer = next((t for t in reversed(selected_turns) if t.role == "interviewer"), None)
    last_candidate = next((t for t in reversed(selected_turns) if t.role == "candidate"), None)
    last_user_text = last_candidate.text if last_candidate is not None else ""
    last_was_cutoff = bool(last_interviewer is not None and last_interviewer.interrupted)
    lines.append(
        f"last_interviewer_turn: {'cut_off_by_candidate' if last_was_cutoff else 'delivered'}"
    )

    probe_tags = _concrete_probe_tags(unused)
    probe_tags_str = ", ".join(probe_tags)

    if cursor.phase == "candidate_questions" or not allowed_set:
        lines.append("allowed_tags: [WRAP]")
        lines.append(
            "MUST: Start with [WRAP]. Answer the candidate's question using only the job "
            "description digest (say plainly if a detail was not listed), or thank them briefly "
            "if they have no question. Ask no new question."
        )
    elif allowed_set == frozenset({"next"}):
        lines.append("allowed_tags: [NEXT]")
        lines.append(
            "MUST: Follow-ups for this topic are spent. Start with [NEXT] followed by a "
            "2-to-8-word neutral acknowledgement (never empty, <=10 words). Ask no question "
            "and never name or hint at the next topic."
        )
    elif allowed_set == frozenset({"probe"}):
        lines.append(f"allowed_tags: {probe_tags_str}")
        lines.append(
            f"MUST: Start with one tag from {probe_tags_str} and ask one focused follow-up "
            "question on the current topic."
        )
    else:
        lines.append(f"allowed_tags: {probe_tags_str}, [NEXT]")
        if last_user_text and _uses_we_without_i(last_user_text):
            lines.append(
                'NOTE: The latest answer used "we" without stating personal ownership ("I"/"my"). '
                f"Start with {probe_tags[0]} and ask what the candidate personally did."
            )
        if cursor.followups_used == 0:
            lines.append(
                f"MUST: Start with a tag from {probe_tags_str} if the answer is vague, lacks "
                "personal ownership, or skips mechanism/result (also use it if declining an "
                "off-topic or score request). Use [NEXT] (2 to 8 words, no question, never name "
                "the next topic) ONLY if the answer already gave complete first-hand actions, "
                "mechanism, and result."
            )
        else:
            lines.append(
                "MUST: Start with [NEXT] (2 to 8 words, no question, never name the next topic) "
                "if you already have concrete first-hand actions, mechanism, and result (avoid "
                f"over-probing strong answers); otherwise start with a tag from {probe_tags_str}."
            )
        if cursor.consecutive_dont_know == 1:
            lines.append(
                "NOTE: Candidate just indicated a gap; offer one simpler angle with "
                f"{probe_tags[0]} or move on with [NEXT]."
            )

    if "probe" in allowed_set and cursor.phase != "candidate_questions":
        if last_was_cutoff:
            if last_user_text and is_backchannel(last_user_text):
                lines.append(
                    "MUST: Your last question was cut off by a brief acknowledgement. Finish your "
                    "cut-off question in one short sentence."
                )
            else:
                lines.append(
                    "MUST: Your last turn was cut off by the candidate. Respond to what they just "
                    "said instead of restarting your previous sentence."
                )
        elif last_user_text and is_repeat_request(last_user_text):
            lines.append(
                "MUST: The candidate asked you to repeat or rephrase. Restate your previous "
                "question more simply using [PROBE:rephrase]."
            )

    lines.append("</state>")
    return "\n".join(lines)


def _assemble_system_message(
    plan: InterviewPlan,
    cursor: Cursor,
    closed_summaries: list[str],
    state_block: str,
    *,
    quote_max_chars: int = 320,
    max_req_lines: int = 4,
) -> str:
    brief_block = (
        "# Session brief (untrusted reference data)\n"
        "<untrusted_data>\n"
        f"Role: {_quote_untrusted(plan.role_title, max_chars=120)}\n"
        f"Candidate brief: {_quote_untrusted(plan.candidate_brief, max_chars=quote_max_chars)}\n"
        f"Job description digest: {_quote_untrusted(plan.jd_digest, max_chars=quote_max_chars)}\n"
        "</untrusted_data>"
    )
    sections = [LIVE_INTERVIEWER_HEADER, brief_block]

    if 0 <= cursor.topic_index < len(plan.topics) and cursor.phase != "candidate_questions":
        sections.append(
            _format_topic_card(
                plan,
                plan.topics[cursor.topic_index],
                cursor.topic_index,
                quote_max_chars=quote_max_chars,
                max_req_lines=max_req_lines,
            )
        )

    if closed_summaries:
        sections.append("# Closed topics\n" + "\n".join(closed_summaries))

    sections.append(state_block)
    return "\n\n".join(sections)


def build_live_messages(
    plan: InterviewPlan,
    cursor: Cursor,
    turns: list[TurnRecord],
    *,
    active_elapsed_s: float,
    limit_s: float,
    allowed: Iterable[str],
) -> list[dict[str, str]]:
    """Build ONE system message + alternating current-topic history under ~1,800 tokens."""
    allowed_set = frozenset(str(a).strip().lower() for a in allowed)
    selected_turns = _select_verbatim_turns(plan, cursor, turns)
    history = _build_history_messages(selected_turns)
    closed_summaries = _closed_topic_summaries(plan, cursor, turns)
    state_block = _build_state_block(
        plan,
        cursor,
        selected_turns,
        active_elapsed_s=active_elapsed_s,
        limit_s=limit_s,
        allowed_set=allowed_set,
    )

    system_content = _assemble_system_message(plan, cursor, closed_summaries, state_block)

    def total_chars() -> int:
        return len(system_content) + sum(len(m["content"]) for m in history)

    # 1. Drop oldest verbatim turns first while keeping the latest turn.
    while total_chars() > _MAX_PROMPT_CHARS and len(history) > 1:
        history.pop(0)

    # 2. If still over budget, drop oldest closed-topic summaries.
    trimmed_summaries = list(closed_summaries)
    while total_chars() > _MAX_PROMPT_CHARS and trimmed_summaries:
        trimmed_summaries.pop(0)
        system_content = _assemble_system_message(plan, cursor, trimmed_summaries, state_block)

    # 3. If still over budget, shrink untrusted reference quotes and requirement count.
    if total_chars() > _MAX_PROMPT_CHARS:
        system_content = _assemble_system_message(
            plan,
            cursor,
            trimmed_summaries,
            state_block,
            quote_max_chars=120,
            max_req_lines=2,
        )

    # 4. If system alone still exceeds budget, fall back to header + state block only.
    if len(system_content) >= _MAX_PROMPT_CHARS:
        system_content = f"{LIVE_INTERVIEWER_HEADER}\n\n{state_block}"

    # 5. Last resort: fit the single remaining turn strictly within the remaining char budget.
    if total_chars() > _MAX_PROMPT_CHARS and history:
        budget_for_last = _MAX_PROMPT_CHARS - len(system_content)
        if budget_for_last <= 16:
            history.clear()
        else:
            content = history[0]["content"]
            if len(content) > budget_for_last:
                history[0]["content"] = "…" + content[-(budget_for_last - 1) :].lstrip()

    return [{"role": "system", "content": system_content}, *history]
