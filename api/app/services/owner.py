"""Owner-key hashing and FastAPI dependency for no-login session isolation."""

from __future__ import annotations

import hashlib

from fastapi import Header

from app.services.errors import ApiError


def hash_owner_key(raw_key: str) -> str:
    """Return the lowercase SHA-256 hex digest of an owner key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def require_owner_key(
    x_owner_key: str | None = Header(default=None, alias="X-Owner-Key"),
) -> str:
    """Validate X-Owner-Key header and return its SHA-256 hash; 401 when missing."""
    if x_owner_key is None or not x_owner_key.strip():
        raise ApiError(401, "forbidden", "Missing X-Owner-Key header.")
    return hash_owner_key(x_owner_key.strip())
