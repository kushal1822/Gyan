"""In-memory fakes for Journal, QuotaLedger, Admission, and ReportJobs (dev & tests)."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

from app.core.ports import Provider, StaleEpochError
from app.core.types import Cursor, SessionSnapshot, SessionStatus, TurnRecord


class SessionNotFoundError(LookupError):
    status_code = 404
    code = "not_found"


class SessionAuthError(PermissionError):
    status_code = 401
    code = "forbidden"


class SessionNotLiveError(RuntimeError):
    status_code = 409
    code = "not_live"


@dataclass
class _StoredSession:
    snapshot: SessionSnapshot
    owner_key_hash: str
    recording_consent: bool = True
    end_reason: str | None = None


class InMemoryJournal:
    """In-memory Journal adapter implementing ports.Journal with epoch fencing."""

    def __init__(self) -> None:
        self._sessions: dict[str, _StoredSession] = {}
        self.events: list[tuple[str | None, str, dict[str, Any]]] = []
        self.writes: list[tuple[str, str, int, Any]] = []

    def seed(
        self,
        snapshot: SessionSnapshot,
        *,
        owner_key: str,
        recording_consent: bool = True,
    ) -> None:
        key_hash = hashlib.sha256(owner_key.encode("utf-8")).hexdigest()
        self._sessions[snapshot.id] = _StoredSession(
            snapshot=snapshot.model_copy(deep=True),
            owner_key_hash=key_hash,
            recording_consent=recording_consent,
        )

    def get_stored(self, session_id: str) -> SessionSnapshot | None:
        row = self._sessions.get(session_id)
        return row.snapshot.model_copy(deep=True) if row is not None else None

    async def attach(self, session_id: str, owner_key_hash: str) -> SessionSnapshot:
        row = self._sessions.get(session_id)
        if row is None:
            raise SessionNotFoundError(f"Session {session_id} not found")
        if row.owner_key_hash != owner_key_hash or not row.recording_consent:
            raise SessionAuthError("Owner key mismatch or missing recording consent")
        if row.snapshot.status not in ("consented", "live", "paused"):
            raise SessionNotLiveError(f"Session status {row.snapshot.status} is not attachable")

        row.snapshot.epoch += 1
        row.snapshot.status = "live"
        return row.snapshot.model_copy(deep=True)

    def _check_epoch(self, session_id: str, epoch: int) -> _StoredSession:
        row = self._sessions.get(session_id)
        if row is None:
            raise SessionNotFoundError(f"Session {session_id} not found")
        if row.snapshot.epoch != epoch:
            raise StaleEpochError(f"Epoch {epoch} != current {row.snapshot.epoch}")
        return row

    def _ended(self, row: _StoredSession) -> bool:
        return row.snapshot.status in ("analyzing", "ready", "failed", "abandoned")

    async def upsert_turn(self, session_id: str, epoch: int, turn: TurnRecord) -> None:
        row = self._check_epoch(session_id, epoch)
        if self._ended(row):
            return
        copied = turn.model_copy(deep=True)
        turns = row.snapshot.turns
        for idx, existing in enumerate(turns):
            if existing.seq == copied.seq:
                turns[idx] = copied
                self.writes.append(("upsert_turn", session_id, epoch, copied.seq))
                return
        turns.append(copied)
        turns.sort(key=lambda t: t.seq)
        self.writes.append(("upsert_turn", session_id, epoch, copied.seq))

    async def save_cursor(self, session_id: str, epoch: int, cursor: Cursor) -> None:
        row = self._check_epoch(session_id, epoch)
        if self._ended(row):
            return
        row.snapshot.cursor = cursor.model_copy(deep=True)
        self.writes.append(("save_cursor", session_id, epoch, cursor.phase))

    async def set_status(
        self, session_id: str, epoch: int, status: SessionStatus, end_reason: str | None = None
    ) -> None:
        row = self._check_epoch(session_id, epoch)
        if self._ended(row):
            return
        row.snapshot.status = status
        if end_reason is not None:
            row.end_reason = end_reason
        self.writes.append(("set_status", session_id, epoch, status))

    async def record_event(
        self, session_id: str | None, type_: str, payload: dict[str, Any]
    ) -> None:
        self.events.append((session_id, type_, dict(payload)))


class InMemoryQuotaLedger:
    """In-memory QuotaLedger adapter for development and tests."""

    def __init__(self, *, deny_providers: set[str] | None = None) -> None:
        self._deny = deny_providers or set()
        self.usage: dict[str, dict[str, int]] = {}

    async def try_reserve(self, provider: Provider, *, requests: int = 1, tokens: int = 0) -> bool:
        if provider in self._deny:
            return False
        bucket = self.usage.setdefault(provider, {"requests": 0, "tokens": 0, "units": 0})
        bucket["requests"] += requests
        bucket["tokens"] += tokens
        return True

    async def record(
        self, provider: Provider, *, requests: int = 0, tokens: int = 0, units: int = 0
    ) -> None:
        bucket = self.usage.setdefault(provider, {"requests": 0, "tokens": 0, "units": 0})
        bucket["requests"] += requests
        bucket["tokens"] += tokens
        bucket["units"] += units


class InMemoryAdmission:
    """Single-process live session admission cap."""

    def __init__(self, max_live_sessions: int = 1) -> None:
        self._max = max(1, max_live_sessions)
        self._active: set[str] = set()

    def acquire(self, session_id: str, owner_key_hash: str | None = None) -> bool:
        if session_id in self._active:
            return True
        if len(self._active) >= self._max:
            return False
        self._active.add(session_id)
        return True

    def release(self, session_id: str) -> None:
        self._active.discard(session_id)

    @property
    def active_count(self) -> int:
        return len(self._active)


@dataclass
class InMemoryReportJobs:
    """Records enqueued post-interview report generation jobs."""

    enqueued: list[str] = field(default_factory=list)

    def enqueue(self, session_id: str) -> None:
        self.enqueued.append(session_id)


@dataclass
class DevRuntimeServices:
    journal: InMemoryJournal
    ledger: InMemoryQuotaLedger
    admission: InMemoryAdmission
    report_jobs: InMemoryReportJobs


def create_dev_services(*, max_live_sessions: int = 1) -> DevRuntimeServices:
    return DevRuntimeServices(
        journal=InMemoryJournal(),
        ledger=InMemoryQuotaLedger(),
        admission=InMemoryAdmission(max_live_sessions=max_live_sessions),
        report_jobs=InMemoryReportJobs(),
    )
