"""Wire-protocol constants (FROZEN; mirrors docs/protocol.md and web/src/lib/protocol.ts)."""

from __future__ import annotations

UPLINK_SAMPLE_RATE = 16_000
UPLINK_FRAME_BYTES = 1_024  # 512 samples PCM16 LE mono = 32 ms
UPLINK_FRAME_SECONDS = 0.032
DOWNLINK_SAMPLE_RATE = 24_000
DOWNLINK_HEADER_BYTES = 8  # [gen: uint32 LE][seq: uint32 LE]
AUTH_TIMEOUT_S = 3.0
DONE_SPEAKING_TIMEOUT_S = 2.5
TEXT_ANSWER_MAX_CHARS = 2_000

CLOSE_SUPERSEDED = 4001
CLOSE_AUTH = 4401
CLOSE_NOT_FOUND = 4404
CLOSE_NOT_LIVE = 4409
CLOSE_CAPACITY = 4429

NOTICE_CODES = frozenset(
    {
        "not_saved_yet",
        "degraded_llm",
        "typed_mode",
        "capacity",
        "headphones_recommended",
        "stt_reconnecting",
        "time_warning",
        "input_blocked",
    }
)
SERVER_STATES = frozenset(
    {"greeting", "listening", "user_speaking", "thinking", "speaking", "paused", "ending"}
)
NOTICE_VERSION = "v1"


def downlink_header(gen: int, seq: int) -> bytes:
    return gen.to_bytes(4, "little") + seq.to_bytes(4, "little")
