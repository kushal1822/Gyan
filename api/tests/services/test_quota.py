from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any

import pytest
from sqlalchemy import delete, select

from app.models import DailyUsage
from app.services.quota import PostgresLedger, excluded_from_demo_reserve
from tests.services._db_helpers import make_test_settings, neon_session_factory


@dataclass
class _StoredRow:
    day: date
    provider: str
    requests: int = 0
    tokens: int = 0
    units: int = 0


class _FakeDailyUsageStore:
    """In-memory fake backing PostgresLedger's SELECT and batched UPSERT calls."""

    def __init__(self) -> None:
        self.rows: dict[tuple[date, str], _StoredRow] = {}
        self.select_calls: int = 0
        self.write_calls: int = 0
        self.fail_next_writes: int = 0
        self.fail_next_reads: int = 0

    def seed(
        self, day: date, provider: str, *, requests: int = 0, tokens: int = 0, units: int = 0
    ) -> None:
        self.rows[(day, provider)] = _StoredRow(
            day=day, provider=provider, requests=requests, tokens=tokens, units=units
        )

    def make_session_factory(self) -> Any:
        store = self

        class _ScalarResult:
            def __init__(self, items: list[_StoredRow]) -> None:
                self._items = items

            def all(self) -> list[_StoredRow]:
                return list(self._items)

        class _ExecResult:
            def __init__(self, items: list[_StoredRow]) -> None:
                self._items = items

            def scalars(self) -> _ScalarResult:
                return _ScalarResult(self._items)

        class _Tx:
            async def __aenter__(self) -> _Tx:
                return self

            async def __aexit__(self, *args: object) -> bool:
                return False

        class _Session:
            async def __aenter__(self) -> _Session:
                return self

            async def __aexit__(self, *args: object) -> bool:
                return False

            def begin(self) -> _Tx:
                return _Tx()

            async def execute(self, stmt: Any) -> _ExecResult:
                compiled = stmt.compile()
                sql = str(compiled).lstrip().upper()
                params = compiled.params

                if sql.startswith("SELECT"):
                    store.select_calls += 1
                    if store.fail_next_reads > 0:
                        store.fail_next_reads -= 1
                        raise OSError("simulated DB read error")
                    target_day = next(iter(params.values()))
                    matching = [r for (d, _), r in store.rows.items() if d == target_day]
                    return _ExecResult(matching)

                if sql.startswith("INSERT"):
                    store.write_calls += 1
                    if store.fail_next_writes > 0:
                        store.fail_next_writes -= 1
                        raise OSError("simulated DB write error")

                    multi = getattr(stmt, "_multi_values", None)
                    if multi:
                        batch = [
                            {
                                (k.name if hasattr(k, "name") else str(k)): v
                                for k, v in entry.items()
                            }
                            for group in multi
                            for entry in group
                        ]
                    else:
                        batch = [
                            {
                                "day": params["day"],
                                "provider": params["provider"],
                                "requests": params["requests"],
                                "tokens": params["tokens"],
                                "units": params["units"],
                            }
                        ]
                    for entry in batch:
                        key = (entry["day"], entry["provider"])
                        cur = store.rows.get(key)
                        if cur is None:
                            cur = _StoredRow(day=entry["day"], provider=entry["provider"])
                            store.rows[key] = cur
                        cur.requests += int(entry["requests"])
                        cur.tokens += int(entry["tokens"])
                        cur.units += int(entry["units"])
                    return _ExecResult([])

                raise AssertionError(f"Unexpected SQL in fake store: {sql}")

        return _Session


async def test_try_reserve_makes_zero_db_calls_after_warmup() -> None:
    store = _FakeDailyUsageStore()
    day = date(2099, 4, 1)
    store.seed(day, "groq-qwen", requests=1, tokens=200)
    fixed_utc = datetime(2099, 4, 1, 6, 0, 0, tzinfo=UTC)
    settings = make_test_settings(groq_daily_request_cap=5, demo_reserve_groq_requests=1)

    ledger = PostgresLedger(store.make_session_factory(), settings, clock=lambda: fixed_utc)
    await ledger.warm_up()
    assert store.select_calls == 1
    assert store.write_calls == 0

    # Hot-path reservations, records, and budget checks must hit zero DB calls.
    assert await ledger.try_reserve("groq-qwen", requests=1) is True
    assert await ledger.try_reserve("groq-qwen", requests=1) is True
    assert await ledger.try_reserve("evon", requests=1, tokens=500) is True
    assert await ledger.try_reserve("gnani-tts", requests=1) is True
    await ledger.record("groq-qwen", tokens=300)
    await ledger.record("gnani-tts", units=120)
    assert await ledger.has_budget_for_any(["groq-qwen", "evon"]) is True

    assert store.select_calls == 1
    assert store.write_calls == 0


async def test_background_flusher_persists_batched_increments_and_shutdown_flushes() -> None:
    store = _FakeDailyUsageStore()
    day = date(2099, 4, 2)
    fixed_utc = datetime(2099, 4, 2, 6, 0, 0, tzinfo=UTC)
    settings = make_test_settings(groq_daily_request_cap=10, evon_daily_token_cap=5000)

    ledger = PostgresLedger(
        store.make_session_factory(),
        settings,
        clock=lambda: fixed_utc,
        flush_interval_s=0.05,
    )
    await ledger.start()
    try:
        assert await ledger.try_reserve("groq-qwen", requests=1) is True
        await ledger.record("groq-qwen", tokens=450)
        assert await ledger.try_reserve("evon", requests=1, tokens=800) is True
        await ledger.record("gnani-tts", units=250)

        for _ in range(30):
            if store.write_calls >= 1:
                break
            await asyncio.sleep(0.02)

        assert store.write_calls == 1
        assert store.rows[(day, "groq-qwen")].requests == 1
        assert store.rows[(day, "groq-qwen")].tokens == 450
        assert store.rows[(day, "evon")].requests == 1
        assert store.rows[(day, "evon")].tokens == 800
        assert store.rows[(day, "gnani-tts")].units == 250

        # Additional increment right before shutdown must be flushed by shutdown().
        assert await ledger.try_reserve("groq-qwen", requests=1) is True
        await ledger.record("groq-qwen", tokens=150)
    finally:
        await ledger.shutdown()

    assert store.rows[(day, "groq-qwen")].requests == 2
    assert store.rows[(day, "groq-qwen")].tokens == 600


async def test_flush_failure_logs_and_retries_without_raising_or_losing_deltas(
    caplog: pytest.LogCaptureFixture,
) -> None:
    store = _FakeDailyUsageStore()
    store.fail_next_writes = 1
    day = date(2099, 4, 3)
    fixed_utc = datetime(2099, 4, 3, 6, 0, 0, tzinfo=UTC)
    settings = make_test_settings(groq_daily_request_cap=5)

    ledger = PostgresLedger(store.make_session_factory(), settings, clock=lambda: fixed_utc)
    await ledger.warm_up()
    assert await ledger.try_reserve("groq-qwen", requests=1) is True
    await ledger.record("groq-qwen", tokens=250)

    # First flush fails in DB: must log and NOT raise.
    with caplog.at_level(logging.WARNING, logger="app.services.quota"):
        await ledger.flush()
    assert "OSError" in caplog.text
    assert (day, "groq-qwen") not in store.rows

    # Additional usage while retry is pending combines cleanly without double-counting.
    assert await ledger.try_reserve("groq-qwen", requests=1) is True
    await ledger.record("groq-qwen", tokens=350)

    await ledger.flush()
    assert store.rows[(day, "groq-qwen")].requests == 2
    assert store.rows[(day, "groq-qwen")].tokens == 600

    # Subsequent flush is a no-op (no double-write).
    writes_before = store.write_calls
    await ledger.flush()
    assert store.write_calls == writes_before


async def test_restart_reloads_persisted_totals_and_ist_midnight_rolls_over() -> None:
    store = _FakeDailyUsageStore()
    # 18:29:59 UTC == 23:59:59 IST on 2099-04-10; 18:30:01 UTC == 00:00:01 IST on 2099-04-11.
    current_utc = datetime(2099, 4, 10, 18, 29, 59, tzinfo=UTC)
    settings = make_test_settings(
        groq_daily_request_cap=3,
        demo_reserve_groq_requests=1,
        evon_daily_token_cap=1000,
        demo_reserve_evon_tokens=300,
    )

    ledger1 = PostgresLedger(store.make_session_factory(), settings, clock=lambda: current_utc)
    assert await ledger1.try_reserve("groq-qwen", requests=1) is True
    assert await ledger1.try_reserve("groq-qwen", requests=1) is True
    await ledger1.record("evon", tokens=600)
    await ledger1.shutdown()

    # Simulated process restart: fresh PostgresLedger instance against same DB store.
    ledger2 = PostgresLedger(store.make_session_factory(), settings, clock=lambda: current_utc)
    assert await ledger2.try_reserve("groq-qwen", requests=1) is True
    assert await ledger2.try_reserve("groq-qwen", requests=1) is False
    assert await ledger2.has_budget_for_any(["groq-qwen"]) is False
    assert await ledger2.has_budget_for_any(["groq-qwen", "groq-gpt-oss-20b"]) is True
    assert await ledger2.try_reserve("evon", requests=1, tokens=401) is False
    assert await ledger2.try_reserve("evon", requests=1, tokens=400) is True

    # Roll past 00:00 IST -> fresh day bucket with full quota.
    current_utc = datetime(2099, 4, 10, 18, 30, 1, tzinfo=UTC)
    assert await ledger2.try_reserve("groq-qwen", requests=1) is True
    assert await ledger2.try_reserve("evon", requests=1, tokens=900) is True


async def test_caps_demo_reserve_tts_stt_global_llm_and_concurrency_unchanged() -> None:
    store = _FakeDailyUsageStore()
    fixed_utc = datetime(2099, 4, 12, 6, 0, 0, tzinfo=UTC)
    settings = make_test_settings(
        groq_daily_request_cap=5,
        demo_reserve_groq_requests=2,
        evon_daily_token_cap=1000,
        demo_reserve_evon_tokens=400,
        daily_llm_token_cap=1200,
        daily_tts_char_cap=500,
        daily_stt_seconds_cap=60,
    )
    ledger = PostgresLedger(store.make_session_factory(), settings, clock=lambda: fixed_utc)

    # Non-user traffic stops before demo reserve (Groq 5-2=3, Evon 1000-400=600).
    with excluded_from_demo_reserve():
        assert await ledger.try_reserve("groq-qwen", requests=1) is True
        assert await ledger.try_reserve("groq-qwen", requests=1) is True
        assert await ledger.try_reserve("groq-qwen", requests=1) is True
        assert await ledger.try_reserve("groq-qwen", requests=1) is False
        assert await ledger.has_budget_for_any(["groq-qwen"]) is False

        assert await ledger.try_reserve("evon", requests=1, tokens=600) is True
        assert await ledger.try_reserve("evon", requests=1, tokens=1) is False

    # User traffic can consume the remaining demo reserve.
    assert await ledger.has_budget_for_any(["groq-qwen"]) is True
    assert await ledger.try_reserve("groq-qwen", requests=1) is True
    assert await ledger.try_reserve("groq-qwen", requests=1) is True
    assert await ledger.try_reserve("groq-qwen", requests=1) is False

    # Concurrent reservations on a separate model never overshoot (before hitting global cap).
    results = await asyncio.gather(
        *(ledger.try_reserve("groq-gpt-oss-120b", requests=1) for _ in range(10))
    )
    assert sum(1 for ok in results if ok) == 5

    # Global LLM token cap (1200 total across providers: Evon has 600, Groq adds 400 -> 200 left).
    await ledger.record("groq-qwen", tokens=400)
    assert await ledger.try_reserve("evon", requests=1, tokens=201) is False
    assert await ledger.try_reserve("evon", requests=1, tokens=200) is True
    # Once global LLM token cap is reached, even another LLM model with request headroom is blocked.
    assert await ledger.try_reserve("groq-gpt-oss-20b", requests=1) is False

    # TTS char cap and STT seconds cap.
    assert await ledger.try_reserve("gnani-tts", requests=1) is True
    await ledger.record("gnani-tts", units=500)
    assert await ledger.try_reserve("gnani-tts", requests=1) is False

    assert await ledger.try_reserve("gnani-stt", requests=1) is True
    await ledger.record("gnani-stt", units=60)
    assert await ledger.try_reserve("gnani-stt", requests=1) is False


async def test_neon_integration_write_behind_flush_and_restart_reload() -> None:
    test_day = date(2099, 3, 15)
    fixed_utc = datetime(2099, 3, 15, 6, 0, 0, tzinfo=UTC)
    settings = make_test_settings(
        groq_daily_request_cap=3,
        demo_reserve_groq_requests=1,
        evon_daily_token_cap=1000,
        demo_reserve_evon_tokens=400,
        daily_tts_char_cap=500,
    )

    async def _cleanup(factory: Any) -> None:
        async with factory() as db, db.begin():
            await db.execute(delete(DailyUsage).where(DailyUsage.day == test_day))

    async with neon_session_factory() as (_, factory):
        await _cleanup(factory)
        try:
            ledger1 = PostgresLedger(
                factory, settings, clock=lambda: fixed_utc, flush_interval_s=60.0
            )
            await ledger1.start()
            await ledger1.warm_up()

            assert await ledger1.try_reserve("groq-qwen", requests=1) is True
            assert await ledger1.try_reserve("groq-qwen", requests=1) is True
            await ledger1.record("groq-qwen", tokens=300)
            assert await ledger1.try_reserve("evon", requests=1, tokens=550) is True
            await ledger1.record("gnani-tts", units=500)
            await ledger1.shutdown()

            async with factory() as db:
                rows = (
                    (await db.execute(select(DailyUsage).where(DailyUsage.day == test_day)))
                    .scalars()
                    .all()
                )
            by_provider = {r.provider: r for r in rows}
            assert by_provider["groq-qwen"].requests == 2
            assert by_provider["groq-qwen"].tokens == 300
            assert by_provider["evon"].tokens == 550
            assert by_provider["gnani-tts"].units == 500

            # Fresh ledger after simulated restart reloads persisted totals from Neon.
            ledger2 = PostgresLedger(factory, settings, clock=lambda: fixed_utc)
            with excluded_from_demo_reserve():
                # cap(3) - reserve(1) = 2 already used -> non-user blocked.
                assert await ledger2.try_reserve("groq-qwen", requests=1) is False
            assert await ledger2.try_reserve("groq-qwen", requests=1) is True
            assert await ledger2.try_reserve("groq-qwen", requests=1) is False
            assert await ledger2.try_reserve("gnani-tts", requests=1) is False
        finally:
            await _cleanup(factory)
