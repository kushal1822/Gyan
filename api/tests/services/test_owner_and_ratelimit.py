from __future__ import annotations

import pytest
from starlette.requests import Request

from app.services.errors import ApiError
from app.services.owner import hash_owner_key, require_owner_key
from app.services.ratelimit import IpRateLimiter, extract_client_ip


def _make_request(
    *,
    headers: dict[str, str] | None = None,
    client_host: str = "198.51.100.10",
) -> Request:
    raw_headers = [
        (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()
    ]
    scope = {
        "type": "http",
        "method": "POST",
        "path": "/api/sessions",
        "headers": raw_headers,
        "client": (client_host, 54321),
    }
    return Request(scope)


def test_hash_owner_key_returns_known_sha256_hex() -> None:
    # Known SHA-256 of "abc" from NIST FIPS 180-4 test vector.
    assert (
        hash_owner_key("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )


def test_require_owner_key_rejects_missing_or_blank_with_401() -> None:
    for bad in (None, "", "   "):
        with pytest.raises(ApiError) as exc_info:
            require_owner_key(bad)
        assert exc_info.value.status_code == 401
        assert exc_info.value.code == "forbidden"


def test_require_owner_key_returns_sha256_of_trimmed_header() -> None:
    assert (
        require_owner_key("  abc  ")
        == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )


def test_extract_client_ip_prefers_cf_connecting_ip_and_ignores_spoofed_xff() -> None:
    req_cf = _make_request(
        headers={
            "CF-Connecting-IP": "203.0.113.7",
            "X-Forwarded-For": "1.2.3.4, 5.6.7.8",
        },
        client_host="10.0.0.1",
    )
    assert extract_client_ip(req_cf) == "203.0.113.7"

    req_spoofed_xff = _make_request(
        headers={"X-Forwarded-For": "1.2.3.4"},
        client_host="198.51.100.42",
    )
    assert extract_client_ip(req_spoofed_xff) == "198.51.100.42"


def test_ipv6_callers_in_one_64_share_a_rate_limit_key() -> None:
    def key(ip: str) -> str:
        return extract_client_ip(_make_request(headers={"CF-Connecting-IP": ip}))

    assert key("2001:db8:1:2::1") == key("2001:db8:1:2:ffff:ffff:ffff:fffe")
    assert key("2001:db8:1:2::1") != key("2001:db8:1:3::1")
    assert key("::ffff:203.0.113.7") == "203.0.113.7"
    assert extract_client_ip(_make_request(client_host="2001:db8:9:9::5")) == key("2001:db8:9:9::6")


def test_session_creation_can_group_ipv6_callers_by_48() -> None:
    def key(ip: str) -> str:
        return extract_client_ip(_make_request(headers={"CF-Connecting-IP": ip}), ipv6_prefix=48)

    assert key("2001:db8:1:2::1") == key("2001:db8:1:ff00::1")
    assert key("2001:db8:1:2::1") != key("2001:db8:2:2::1")
    assert key("203.0.113.7") == "203.0.113.7"


def test_ip_rate_limiter_caps_end_and_report_retry_per_ip(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    limiter = IpRateLimiter(end_per_hour=2, retry_per_hour=1)
    assert limiter.allow("session_end", "203.0.113.1") is True
    assert limiter.allow("session_end", "203.0.113.1") is True
    assert limiter.allow("session_end", "203.0.113.1") is False
    assert limiter.allow("report_retry", "203.0.113.1") is True
    assert limiter.allow("report_retry", "203.0.113.1") is False
    assert limiter.allow("report_retry", "203.0.113.2") is True

    monkeypatch.setenv("RATE_LIMIT_END_PER_HOUR", "1")
    monkeypatch.setenv("RATE_LIMIT_RETRY_PER_HOUR", "1")
    from_env = IpRateLimiter.from_env()
    assert from_env.allow("session_end", "203.0.113.3") is True
    assert from_env.allow("session_end", "203.0.113.3") is False
    assert from_env.allow("report_retry", "203.0.113.3") is True
    assert from_env.allow("report_retry", "203.0.113.3") is False


def test_ip_rate_limiter_enforces_hourly_buckets_and_window_expiry() -> None:
    now = 1000.0
    limiter = IpRateLimiter(
        session_per_hour=5,
        sample_per_hour=10,
        window_s=3600.0,
        clock=lambda: now,
    )

    for _ in range(5):
        assert limiter.allow("session_create", "203.0.113.1") is True
    assert limiter.allow("session_create", "203.0.113.1") is False

    # Independent IP and independent bucket remain allowed.
    assert limiter.allow("session_create", "203.0.113.2") is True
    for _ in range(10):
        assert limiter.allow("sample_create", "203.0.113.1") is True
    assert limiter.allow("sample_create", "203.0.113.1") is False

    # After the 1-hour window passes, the original IP can create again.
    now += 3601.0
    assert limiter.allow("session_create", "203.0.113.1") is True


def test_a_refund_gives_back_the_latest_hit() -> None:
    limiter = IpRateLimiter(session_per_hour=1)
    assert limiter.allow("session_create", "203.0.113.5") is True
    limiter.refund("session_create", "203.0.113.5")
    assert limiter.allow("session_create", "203.0.113.5") is True
    assert limiter.allow("session_create", "203.0.113.5") is False
    limiter.refund("session_create", "198.51.100.1")  # nothing recorded: no effect


def test_ip_rate_limiter_reads_limits_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RATE_LIMIT_SESSION_PER_HOUR", "2")
    monkeypatch.setenv("RATE_LIMIT_SAMPLE_PER_HOUR", "3")
    monkeypatch.setenv("RATE_LIMIT_SESSION_GLOBAL_PER_HOUR", "1")
    monkeypatch.setenv("RATE_LIMIT_WINDOW_S", "60")

    limiter = IpRateLimiter.from_env()
    assert limiter.allow("session_create", "203.0.113.9") is True
    assert limiter.allow("session_create", "203.0.113.9") is True
    assert limiter.allow("session_create", "203.0.113.9") is False
    assert limiter.allow("session_create_global", "*") is True
    assert limiter.allow("session_create_global", "*") is False
