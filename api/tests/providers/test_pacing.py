"""Contract tests for the process-wide Gnani request pacer and socket budget."""

from __future__ import annotations

import asyncio

import pytest

from app.providers.pacing import (
    GnaniPacer,
    GnaniSocketBudgetError,
    get_gnani_pacer,
    reset_gnani_pacer,
)


class FakeClock:
    def __init__(self, start: float = 100.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, delay: float) -> None:
        self.sleeps.append(delay)
        self.now += delay
        await asyncio.sleep(0)


async def test_pacer_spaces_consecutive_requests_by_min_interval_plus_jitter() -> None:
    clock = FakeClock(start=10.0)
    jitters = iter([0.05, 0.02, 0.0])
    pacer = GnaniPacer(
        min_interval_ms=1100,
        socket_budget=18,
        clock=clock,
        sleep=clock.sleep,
        jitter_fn=lambda: next(jitters),
    )

    times: list[float] = []
    for _ in range(3):
        await pacer.wait_request_slot()
        times.append(clock.now)

    assert times[0] == pytest.approx(10.0)
    assert times[1] == pytest.approx(11.15)
    assert times[2] == pytest.approx(12.27)
    assert clock.sleeps == [pytest.approx(1.15), pytest.approx(1.12)]


async def test_pacer_serializes_concurrent_callers_fifo() -> None:
    clock = FakeClock(start=0.0)
    pacer = GnaniPacer(
        min_interval_ms=1100,
        socket_budget=18,
        clock=clock,
        sleep=clock.sleep,
        jitter_fn=lambda: 0.0,
    )

    acquired_at: list[float] = []

    async def worker() -> None:
        await pacer.wait_request_slot()
        acquired_at.append(clock.now)

    await asyncio.gather(worker(), worker(), worker())

    assert len(acquired_at) == 3
    assert acquired_at[0] == pytest.approx(0.0)
    assert acquired_at[1] - acquired_at[0] >= 1.1 - 1e-9
    assert acquired_at[2] - acquired_at[1] >= 1.1 - 1e-9


async def test_pacer_cancellation_while_waiting_does_not_burn_next_slot() -> None:
    clock = FakeClock(start=0.0)
    gate = asyncio.Event()

    async def blocking_sleep(delay: float) -> None:
        clock.sleeps.append(delay)
        await gate.wait()

    pacer = GnaniPacer(
        min_interval_ms=1000,
        socket_budget=18,
        clock=clock,
        sleep=blocking_sleep,
        jitter_fn=lambda: 0.0,
    )

    await pacer.wait_request_slot()  # t=0.0 -> next slot at 1.0
    waiter = asyncio.create_task(pacer.wait_request_slot())
    await asyncio.sleep(0)
    waiter.cancel()
    with pytest.raises(asyncio.CancelledError):
        await waiter

    # Advance past the 1.0 slot; a subsequent caller should proceed immediately.
    clock.now = 1.5
    await pacer.wait_request_slot()
    assert clock.now == pytest.approx(1.5)


def test_socket_budget_enforces_cap_and_idempotent_release() -> None:
    pacer = GnaniPacer(min_interval_ms=0, socket_budget=2)

    lease1 = pacer.acquire_socket()
    lease2 = pacer.acquire_socket()
    assert pacer.active_sockets == 2

    with pytest.raises(GnaniSocketBudgetError):
        pacer.acquire_socket()

    lease1.release()
    lease1.release()  # idempotent
    assert pacer.active_sockets == 1

    lease3 = pacer.acquire_socket()
    assert pacer.active_sockets == 2

    lease2.release()
    lease3.release()
    assert pacer.active_sockets == 0


def test_process_wide_singleton_returns_same_instance() -> None:
    reset_gnani_pacer()
    try:
        p1 = get_gnani_pacer()
        p2 = get_gnani_pacer()
        assert p1 is p2
    finally:
        reset_gnani_pacer()
