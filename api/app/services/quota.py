"""Write-behind persisted daily provider quota ledger in Neon Postgres (stress-test M3)."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import Settings
from app.core.ports import Provider
from app.models import DailyUsage

logger = logging.getLogger(__name__)

IST = timezone(timedelta(hours=5, minutes=30), "IST")

DEFAULT_FLUSH_INTERVAL_S = 2.0
_LOAD_RETRY_BACKOFF_S = 5.0

_GROQ_PROVIDERS = frozenset({"groq-qwen", "groq-gpt-oss-20b", "groq-gpt-oss-120b"})
_LLM_PROVIDERS = _GROQ_PROVIDERS | frozenset({"evon"})

# True for traffic that must leave the demo_reserve_* headroom alone: dev/eval runs and
# interviews built from the candidate's own documents. Only the sample interview may spend it.
reserve_excluded: ContextVar[bool] = ContextVar("gyan_reserve_excluded", default=False)


@contextmanager
def excluded_from_demo_reserve(excluded: bool = True) -> Iterator[None]:
    """Calls inside this block cannot use the demo_reserve_* headroom when `excluded`."""
    token = reserve_excluded.set(excluded)
    try:
        yield
    finally:
        reserve_excluded.reset(token)


@dataclass(slots=True)
class _Counts:
    requests: int = 0
    tokens: int = 0
    units: int = 0


class PostgresLedger:
    """Write-behind per-IST-day quota ledger backed by Neon `daily_usage`.

    Single uvicorn worker is the sole writer: today's totals are loaded once per IST day
    from Postgres, `try_reserve` and `record` mutate the in-process cache without awaiting
    DB I/O on the caller's path, and a background flusher batches additive upserts every
    ~2 s and on lifespan shutdown.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: Settings,
        *,
        clock: Callable[[], datetime] | None = None,
        flush_interval_s: float = DEFAULT_FLUSH_INTERVAL_S,
    ) -> None:
        self._session_factory = session_factory
        self._settings = settings
        self._clock = clock or (lambda: datetime.now(UTC))
        self._flush_interval_s = max(0.01, float(flush_interval_s))

        # Exact conservation: live total(day, provider) = _committed + _in_flight + _pending.
        self._committed: dict[date, dict[str, _Counts]] = {}
        self._loaded_days: set[date] = set()
        self._load_retry_after: dict[date, float] = {}
        self._pending: dict[tuple[date, str], _Counts] = {}
        self._in_flight: dict[tuple[date, str], _Counts] = {}

        self._flush_lock = asyncio.Lock()
        self._flusher_task: asyncio.Task[None] | None = None

    def current_day_ist(self) -> date:
        return self._clock().astimezone(IST).date()

    def _effective_caps(self, provider: str) -> tuple[int | None, int | None, int | None, int]:
        """Return (max_requests, max_tokens, max_units, max_global_llm_tokens) for provider."""
        excluded = reserve_excluded.get()
        s = self._settings
        global_llm_cap = (
            max(0, s.daily_llm_token_cap - s.demo_reserve_evon_tokens)
            if excluded
            else s.daily_llm_token_cap
        )

        if provider in _GROQ_PROVIDERS:
            max_req = (
                max(0, s.groq_daily_request_cap - s.demo_reserve_groq_requests)
                if excluded
                else s.groq_daily_request_cap
            )
            return max_req, None, None, global_llm_cap

        if provider == "evon":
            max_tok = (
                max(0, s.evon_daily_token_cap - s.demo_reserve_evon_tokens)
                if excluded
                else s.evon_daily_token_cap
            )
            return None, max_tok, None, global_llm_cap

        if provider == "gnani-tts":
            return None, None, s.daily_tts_char_cap, global_llm_cap

        if provider == "gnani-stt":
            return None, None, s.daily_stt_seconds_cap, global_llm_cap

        return None, None, None, global_llm_cap

    def _total_counts(self, day: date, provider: str) -> tuple[int, int, int]:
        base = self._committed.get(day, {}).get(provider)
        inflight = self._in_flight.get((day, provider))
        pend = self._pending.get((day, provider))
        req = (
            (base.requests if base else 0)
            + (inflight.requests if inflight else 0)
            + (pend.requests if pend else 0)
        )
        tok = (
            (base.tokens if base else 0)
            + (inflight.tokens if inflight else 0)
            + (pend.tokens if pend else 0)
        )
        units = (
            (base.units if base else 0)
            + (inflight.units if inflight else 0)
            + (pend.units if pend else 0)
        )
        return req, tok, units

    def _total_llm_tokens(self, day: date) -> int:
        total = 0
        for provider, counts in self._committed.get(day, {}).items():
            if provider in _LLM_PROVIDERS:
                total += counts.tokens
        for (d, provider), counts in self._in_flight.items():
            if d == day and provider in _LLM_PROVIDERS:
                total += counts.tokens
        for (d, provider), counts in self._pending.items():
            if d == day and provider in _LLM_PROVIDERS:
                total += counts.tokens
        return total

    def _add_pending(
        self, day: date, provider: str, requests: int, tokens: int, units: int
    ) -> None:
        if requests == 0 and tokens == 0 and units == 0:
            return
        key = (day, provider)
        entry = self._pending.get(key)
        if entry is None:
            entry = _Counts()
            self._pending[key] = entry
        entry.requests += requests
        entry.tokens += tokens
        entry.units += units

    def _prune_old_days(self, current_day: date) -> None:
        active_days = {current_day}
        active_days.update(d for d, _ in self._pending)
        active_days.update(d for d, _ in self._in_flight)
        for stale_day in [d for d in self._loaded_days if d < current_day and d not in active_days]:
            self._loaded_days.discard(stale_day)
            self._committed.pop(stale_day, None)
            self._load_retry_after.pop(stale_day, None)

    async def _ensure_loaded(self, day: date) -> None:
        if day in self._loaded_days:
            return
        retry_at = self._load_retry_after.get(day)
        if retry_at is not None and time.monotonic() < retry_at:
            return

        async with self._flush_lock:
            if day in self._loaded_days:
                return
            retry_at = self._load_retry_after.get(day)
            if retry_at is not None and time.monotonic() < retry_at:
                return
            try:
                async with self._session_factory() as db:
                    rows = (
                        (await db.execute(select(DailyUsage).where(DailyUsage.day == day)))
                        .scalars()
                        .all()
                    )
                self._committed[day] = {
                    row.provider: _Counts(
                        requests=int(row.requests),
                        tokens=int(row.tokens),
                        units=int(row.units),
                    )
                    for row in rows
                }
                self._loaded_days.add(day)
                self._load_retry_after.pop(day, None)
                self._prune_old_days(day)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._load_retry_after[day] = time.monotonic() + _LOAD_RETRY_BACKOFF_S
                logger.warning("Daily usage warm-up failed (%s)", type(exc).__name__)

    async def warm_up(self) -> None:
        """Load today's IST usage counters from Neon into the in-process cache."""
        await self._ensure_loaded(self.current_day_ist())

    async def start(self) -> None:
        """Start the periodic background flusher (and best-effort warm-up)."""
        if self._flusher_task is not None and not self._flusher_task.done():
            return
        self._flusher_task = asyncio.create_task(self._flush_loop(), name="quota-ledger-flusher")

    async def shutdown(self) -> None:
        """Stop the periodic flusher and perform a final best-effort DB flush."""
        task = self._flusher_task
        self._flusher_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await self.flush()

    async def _flush_loop(self) -> None:
        await self.warm_up()
        while True:
            await asyncio.sleep(self._flush_interval_s)
            await self.flush()

    async def flush(self) -> None:
        """Batch-upsert all pending deltas to Neon; logs and retries on DB error, never raises."""
        async with self._flush_lock:
            if not self._pending:
                return

            self._in_flight = self._pending
            self._pending = {}

            rows = [
                {
                    "day": day,
                    "provider": provider,
                    "requests": counts.requests,
                    "tokens": counts.tokens,
                    "units": counts.units,
                }
                for (day, provider), counts in sorted(self._in_flight.items())
                if counts.requests or counts.tokens or counts.units
            ]
            if not rows:
                self._in_flight = {}
                return

            stmt = pg_insert(DailyUsage).values(rows)
            upsert = stmt.on_conflict_do_update(
                index_elements=[DailyUsage.day, DailyUsage.provider],
                set_={
                    "requests": DailyUsage.requests + stmt.excluded.requests,
                    "tokens": DailyUsage.tokens + stmt.excluded.tokens,
                    "units": DailyUsage.units + stmt.excluded.units,
                },
            )
            try:
                async with self._session_factory() as db, db.begin():
                    await db.execute(upsert)
            except asyncio.CancelledError:
                self._restore_in_flight_to_pending()
                raise
            except Exception as exc:
                self._restore_in_flight_to_pending()
                logger.warning("Daily usage flush failed (%s); will retry", type(exc).__name__)
                return

            # Commit succeeded: fold flushed deltas into loaded day baselines.
            for (day, provider), delta in self._in_flight.items():
                if day in self._loaded_days:
                    day_map = self._committed.setdefault(day, {})
                    base = day_map.get(provider)
                    if base is None:
                        base = _Counts()
                        day_map[provider] = base
                    base.requests += delta.requests
                    base.tokens += delta.tokens
                    base.units += delta.units
            self._in_flight = {}
            self._prune_old_days(self.current_day_ist())

    def _restore_in_flight_to_pending(self) -> None:
        for (day, provider), delta in self._in_flight.items():
            self._add_pending(day, provider, delta.requests, delta.tokens, delta.units)
        self._in_flight = {}

    async def try_reserve(
        self,
        provider: Provider,
        *,
        requests: int = 1,
        tokens: int = 0,
        units: int = 0,
    ) -> bool:
        """Reserve quota from the in-process cache (0 DB calls after warm-up)."""
        req_delta = max(0, int(requests))
        tok_delta = max(0, int(tokens))
        unit_delta = max(0, int(units))

        day = self.current_day_ist()
        if day not in self._loaded_days:
            await self._ensure_loaded(day)

        max_req, max_tok, max_units, max_global_llm_tokens = self._effective_caps(provider)
        used_req, used_tok, used_units = self._total_counts(day, provider)

        if max_req is not None:
            if max_req <= 0:
                return False
            if (used_req + req_delta > max_req) if req_delta > 0 else (used_req >= max_req):
                return False

        if max_tok is not None:
            if max_tok <= 0:
                return False
            if (used_tok + tok_delta > max_tok) if tok_delta > 0 else (used_tok >= max_tok):
                return False

        if max_units is not None:
            if max_units <= 0:
                return False
            if (
                (used_units + unit_delta > max_units)
                if unit_delta > 0
                else (used_units >= max_units)
            ):
                return False

        if provider in _LLM_PROVIDERS:
            if max_global_llm_tokens <= 0:
                return False
            total_llm = self._total_llm_tokens(day)
            exceeded = (
                total_llm + tok_delta > max_global_llm_tokens
                if tok_delta > 0
                else total_llm >= max_global_llm_tokens
            )
            if exceeded:
                return False

        self._add_pending(day, provider, req_delta, tok_delta, unit_delta)
        return True

    async def record(
        self,
        provider: Provider,
        *,
        requests: int = 0,
        tokens: int = 0,
        units: int = 0,
    ) -> None:
        """Buffer actual post-call usage in memory for the background flusher (0 DB awaits)."""
        req_delta = max(0, int(requests))
        tok_delta = max(0, int(tokens))
        unit_delta = max(0, int(units))
        if req_delta == 0 and tok_delta == 0 and unit_delta == 0:
            return
        self._add_pending(self.current_day_ist(), provider, req_delta, tok_delta, unit_delta)

    async def has_budget_for_any(self, providers: Sequence[str]) -> bool:
        """Read-only check: True if at least one listed provider is still below its daily cap."""
        if not providers:
            return False
        day = self.current_day_ist()
        if day not in self._loaded_days:
            await self._ensure_loaded(day)

        total_llm_tokens = self._total_llm_tokens(day)

        for provider in providers:
            max_req, max_tok, max_units, max_global_llm_tokens = self._effective_caps(provider)
            used_req, used_tok, used_units = self._total_counts(day, provider)

            if max_req is not None and used_req >= max_req:
                continue
            if max_tok is not None and used_tok >= max_tok:
                continue
            if max_units is not None and used_units >= max_units:
                continue
            if provider in _LLM_PROVIDERS and total_llm_tokens >= max_global_llm_tokens:
                continue
            return True
        return False
