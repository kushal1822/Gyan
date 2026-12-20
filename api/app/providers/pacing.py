"""Process-wide async pacer and socket budget for Gnani WebSockets and TTS requests."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import Awaitable, Callable

from app.config import Settings, get_settings

ClockFn = Callable[[], float]
SleepFn = Callable[[float], Awaitable[None]]
JitterFn = Callable[[], float]

DEFAULT_JITTER_MAX_S = 0.08


class GnaniSocketBudgetError(RuntimeError):
    """Raised when opening another Gnani WebSocket would exceed the configured socket budget."""


class SocketLease:
    """Idempotent lease for one concurrent Gnani WebSocket slot."""

    def __init__(self, pacer: GnaniPacer) -> None:
        self._pacer: GnaniPacer | None = pacer

    @property
    def active(self) -> bool:
        return self._pacer is not None

    def release(self) -> None:
        pacer = self._pacer
        if pacer is not None:
            self._pacer = None
            pacer._release_socket()


class GnaniPacer:
    """Spaces every Gnani handshake and TTS request and bounds concurrent Gnani sockets."""

    def __init__(
        self,
        *,
        min_interval_ms: int = 1100,
        socket_budget: int = 18,
        clock: ClockFn = time.monotonic,
        sleep: SleepFn = asyncio.sleep,
        jitter_fn: JitterFn | None = None,
    ) -> None:
        if min_interval_ms < 0:
            raise ValueError("min_interval_ms must be >= 0")
        if socket_budget < 1:
            raise ValueError("socket_budget must be >= 1")
        self._min_interval_s = min_interval_ms / 1000.0
        self._socket_budget = socket_budget
        self._clock = clock
        self._sleep = sleep
        self._jitter_fn: JitterFn = (
            jitter_fn
            if jitter_fn is not None
            else lambda: random.uniform(0.0, DEFAULT_JITTER_MAX_S)
        )
        self._slot_lock = asyncio.Lock()
        self._next_slot_at: float | None = None
        self._active_sockets = 0

    @property
    def active_sockets(self) -> int:
        return self._active_sockets

    @property
    def socket_budget(self) -> int:
        return self._socket_budget

    async def wait_request_slot(self) -> None:
        """Wait until the next paced Gnani handshake or TTS request slot is open."""
        async with self._slot_lock:
            now = self._clock()
            if self._next_slot_at is not None:
                wait_s = self._next_slot_at - now
                if wait_s > 0:
                    await self._sleep(wait_s)
                    now = self._clock()
            jitter = max(0.0, float(self._jitter_fn()))
            self._next_slot_at = now + self._min_interval_s + jitter

    def acquire_socket(self) -> SocketLease:
        """Reserve one Gnani WebSocket slot or raise GnaniSocketBudgetError."""
        if self._active_sockets >= self._socket_budget:
            raise GnaniSocketBudgetError(
                f"Gnani socket budget exhausted ({self._active_sockets}/{self._socket_budget})"
            )
        self._active_sockets += 1
        return SocketLease(self)

    def _release_socket(self) -> None:
        if self._active_sockets > 0:
            self._active_sockets -= 1


_DEFAULT_PACER: GnaniPacer | None = None


def get_gnani_pacer(settings: Settings | None = None) -> GnaniPacer:
    """Return the process-wide GnaniPacer singleton."""
    global _DEFAULT_PACER
    if _DEFAULT_PACER is None:
        cfg = settings if settings is not None else get_settings()
        _DEFAULT_PACER = GnaniPacer(
            min_interval_ms=cfg.gnani_min_request_interval_ms,
            socket_budget=cfg.gnani_socket_budget,
        )
    return _DEFAULT_PACER


def reset_gnani_pacer() -> None:
    """Reset the process-wide pacer singleton (intended for tests)."""
    global _DEFAULT_PACER
    _DEFAULT_PACER = None
