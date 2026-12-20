"""Per-IP sliding-window rate limiting and safe client-IP extraction (stress-test M10)."""

from __future__ import annotations

import ipaddress
import os
import time
from collections import deque
from collections.abc import Callable
from typing import Literal

from starlette.requests import HTTPConnection

RateLimitBucket = Literal[
    "session_create",
    "session_create_global",
    "sample_create",
    "sample_create_global",
    "session_end",
    "report_retry",
]

DEFAULT_SESSION_PER_HOUR = 5
DEFAULT_SESSION_GLOBAL_PER_HOUR = 30
DEFAULT_SAMPLE_PER_HOUR = 10
DEFAULT_SAMPLE_GLOBAL_PER_HOUR = 20
DEFAULT_END_PER_HOUR = 20
DEFAULT_RETRY_PER_HOUR = 20
DEFAULT_WINDOW_S = 3600.0
_MAX_TRACKED_KEYS = 10_000


def _read_positive_int(env_name: str, default: int) -> int:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    try:
        parsed = int(raw)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def _read_positive_float(env_name: str, default: float) -> float:
    raw = os.environ.get(env_name, "").strip()
    if not raw:
        return default
    try:
        parsed = float(raw)
    except ValueError:
        return default
    return parsed if parsed > 0 else default


def _rate_key(raw_ip: str, ipv6_prefix: int) -> str:
    try:
        addr = ipaddress.ip_address(raw_ip)
    except ValueError:
        return raw_ip
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        # One subscriber usually holds a whole /64, so per-address limits are trivially bypassed.
        return str(ipaddress.IPv6Network((addr, ipv6_prefix), strict=False))
    return str(addr)


def extract_client_ip(request: HTTPConnection, *, ipv6_prefix: int = 64) -> str:
    """Return the caller's rate-limit key: CF-Connecting-IP when present, else client.host,
    with IPv6 callers grouped by `ipv6_prefix` (/64 by default).

    Never reads X-Forwarded-For, because Cloudflare appends to XFF and leaves
    the leftmost caller-supplied entry spoofable on Render Free (M10).
    """
    cf_ip = request.headers.get("CF-Connecting-IP")
    if cf_ip is not None:
        cleaned = cf_ip.strip()
        if cleaned:
            return _rate_key(cleaned, ipv6_prefix)
    if request.client is not None and request.client.host:
        return _rate_key(request.client.host, ipv6_prefix)
    return "unknown"


class IpRateLimiter:
    """Secondary per-IP rate guard; Neon's durable daily quota ledger is the primary guard."""

    def __init__(
        self,
        *,
        session_per_hour: int = DEFAULT_SESSION_PER_HOUR,
        session_global_per_hour: int = DEFAULT_SESSION_GLOBAL_PER_HOUR,
        sample_per_hour: int = DEFAULT_SAMPLE_PER_HOUR,
        sample_global_per_hour: int = DEFAULT_SAMPLE_GLOBAL_PER_HOUR,
        end_per_hour: int = DEFAULT_END_PER_HOUR,
        retry_per_hour: int = DEFAULT_RETRY_PER_HOUR,
        window_s: float = DEFAULT_WINDOW_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._limits: dict[RateLimitBucket, int] = {
            "session_create": session_per_hour,
            "session_create_global": session_global_per_hour,
            "sample_create": sample_per_hour,
            "sample_create_global": sample_global_per_hour,
            "session_end": end_per_hour,
            "report_retry": retry_per_hour,
        }
        self._window_s = window_s
        self._clock = clock
        self._buckets: dict[tuple[RateLimitBucket, str], deque[float]] = {}

    @classmethod
    def from_env(cls, *, clock: Callable[[], float] = time.monotonic) -> IpRateLimiter:
        return cls(
            session_per_hour=_read_positive_int(
                "RATE_LIMIT_SESSION_PER_HOUR", DEFAULT_SESSION_PER_HOUR
            ),
            session_global_per_hour=_read_positive_int(
                "RATE_LIMIT_SESSION_GLOBAL_PER_HOUR", DEFAULT_SESSION_GLOBAL_PER_HOUR
            ),
            sample_per_hour=_read_positive_int(
                "RATE_LIMIT_SAMPLE_PER_HOUR", DEFAULT_SAMPLE_PER_HOUR
            ),
            sample_global_per_hour=_read_positive_int(
                "RATE_LIMIT_SAMPLE_GLOBAL_PER_HOUR", DEFAULT_SAMPLE_GLOBAL_PER_HOUR
            ),
            end_per_hour=_read_positive_int("RATE_LIMIT_END_PER_HOUR", DEFAULT_END_PER_HOUR),
            retry_per_hour=_read_positive_int("RATE_LIMIT_RETRY_PER_HOUR", DEFAULT_RETRY_PER_HOUR),
            window_s=_read_positive_float("RATE_LIMIT_WINDOW_S", DEFAULT_WINDOW_S),
            clock=clock,
        )

    def _prune_stale_keys(self, cutoff: float) -> None:
        expired_keys: list[tuple[RateLimitBucket, str]] = []
        for key, timestamps in self._buckets.items():
            while timestamps and timestamps[0] <= cutoff:
                timestamps.popleft()
            if not timestamps:
                expired_keys.append(key)
        for key in expired_keys:
            del self._buckets[key]

    def allow(self, bucket: RateLimitBucket, ip: str, *, limit: int | None = None) -> bool:
        """Record a hit and return True if within the sliding window cap, else False."""
        now = self._clock()
        cutoff = now - self._window_s
        resolved_limit = self._limits[bucket] if limit is None else limit

        if len(self._buckets) > _MAX_TRACKED_KEYS:
            self._prune_stale_keys(cutoff)

        key = (bucket, ip)
        timestamps = self._buckets.get(key)
        if timestamps is None:
            timestamps = deque()
            self._buckets[key] = timestamps

        while timestamps and timestamps[0] <= cutoff:
            timestamps.popleft()

        if len(timestamps) >= resolved_limit:
            return False

        timestamps.append(now)
        return True

    def refund(self, bucket: RateLimitBucket, ip: str) -> None:
        """Give back the latest hit, for a request turned away for reasons not its own."""
        timestamps = self._buckets.get((bucket, ip))
        if timestamps:
            timestamps.pop()
