"""Structured HTTP API errors matching docs/protocol.md."""

from __future__ import annotations

from typing import Literal

ErrorCode = Literal[
    "not_found",
    "forbidden",
    "invalid_file",
    "scanned_pdf",
    "too_large",
    "consent_required",
    "capacity",
    "daily_budget",
    "rate_limited",
    "planning_failed",
    "not_ended",
]


class ApiError(Exception):
    """Domain HTTP error rendered as {"error": {"code", "message"}}."""

    def __init__(self, status_code: int, code: ErrorCode, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message

    def to_payload(self) -> dict[str, dict[str, str]]:
        return {"error": {"code": self.code, "message": self.message}}
