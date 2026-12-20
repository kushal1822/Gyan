"""Service seams between work packages (FROZEN; change only via the main session).

Owners:
- Journal, QuotaLedger, SessionAdmission → persistence/REST package (app/services/).
- LlmRouter, SttLink, TtsLink → providers package (app/providers/).
- Conductor helpers (pure) → app/interview/live.py.
- Planner, Assessor → app/interview/planner.py, app/assessment/.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any, Literal, Protocol

from app.core.types import Cursor, InterviewPlan, Report, SessionSnapshot, SessionStatus, TurnRecord

Provider = Literal[
    "evon", "groq-qwen", "groq-gpt-oss-20b", "groq-gpt-oss-120b", "gnani-tts", "gnani-stt"
]


class StaleEpochError(Exception):
    """A write carried an epoch older than the session's current connection_epoch."""


class Journal(Protocol):
    async def attach(self, session_id: str, owner_key_hash: str) -> SessionSnapshot:
        """Check owner/consent/status, bump connection_epoch (CAS), mark live; return snapshot."""

    async def upsert_turn(self, session_id: str, epoch: int, turn: TurnRecord) -> None:
        """Idempotent on (session_id, seq); raises StaleEpochError on a stale epoch."""

    async def save_cursor(self, session_id: str, epoch: int, cursor: Cursor) -> None: ...

    async def set_status(
        self, session_id: str, epoch: int, status: SessionStatus, end_reason: str | None = None
    ) -> None: ...

    async def record_event(
        self, session_id: str | None, type_: str, payload: dict[str, Any]
    ) -> None:
        """Telemetry only; payload must never hold transcript text or secrets."""


class QuotaLedger(Protocol):
    async def try_reserve(self, provider: Provider, *, requests: int = 1, tokens: int = 0) -> bool:
        """False if the persisted daily cap would be exceeded (non-demo traffic keeps a reserve)."""

    async def record(
        self, provider: Provider, *, requests: int = 0, tokens: int = 0, units: int = 0
    ) -> None:
        """units = TTS characters or STT seconds for Gnani providers."""


class LlmRouter(Protocol):
    def stream_reply(
        self, messages: list[dict[str, str]], *, max_tokens: int = 150
    ) -> AsyncIterator[str]:
        """Yield content deltas from the first provider that produces a token before the deadline.
        Fails over at most once and only before the first yielded token. Raises LlmUnavailable."""


class LlmUnavailable(Exception):
    def __init__(self, reason: Literal["quota", "timeout", "error", "content_filter"]) -> None:
        super().__init__(reason)
        self.reason = reason


class Planner(Protocol):
    async def build_plan(
        self, resume_text: str, jd_text: str, prefs: dict[str, Any]
    ) -> InterviewPlan: ...


class Assessor(Protocol):
    async def assess(self, plan: InterviewPlan, turns: list[TurnRecord]) -> Report: ...
