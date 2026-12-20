"""Request body caps, applied before any parser (multipart or JSON) reads the body."""

from __future__ import annotations

import asyncio
import time

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.services.errors import ApiError
from app.services.ratelimit import extract_client_ip

MAX_OTHER_BODY_BYTES = 64 * 1024
# Each upload in flight holds its body in this process until it is parsed, so only a few
# may be in flight, and a body has to arrive in good time.
MAX_CONCURRENT_UPLOADS = 6
MAX_CONCURRENT_UPLOADS_PER_IP = 2
UPLOAD_BODY_DEADLINE_S = 20.0
_UPLOAD_IPV6_PREFIX = 48

_UPLOAD_TOO_LARGE = ApiError(413, "too_large", "Resume file must be 3 MB or smaller.")
_BODY_TOO_LARGE = ApiError(413, "too_large", "Request body is too large.")
_TOO_MANY_UPLOADS = ApiError(
    429, "rate_limited", "Too many uploads in progress. Please try again in a moment."
)
_UPLOAD_TOO_SLOW = ApiError(
    408, "invalid_file", "The upload took too long. Try again, or paste your résumé text instead."
)


def _declared_length(scope: Scope) -> int | None:
    for name, value in scope.get("headers", []):
        if name.lower() == b"content-length":
            try:
                return int(value)
            except ValueError:
                return None
    return None


class BodySizeLimitMiddleware:
    """Answers 413 when a request declares or streams more than its cap.

    A POST to one of `paths` (the upload) gets `max_bytes`, a limit on how many may be in
    flight and a deadline for its body; every other request gets `default_max_bytes`,
    since FastAPI reads a JSON body before it checks the owner key.
    """

    def __init__(
        self,
        app: ASGIApp,
        *,
        max_bytes: int,
        paths: frozenset[str],
        default_max_bytes: int,
        max_concurrent_uploads: int = MAX_CONCURRENT_UPLOADS,
        max_concurrent_uploads_per_ip: int = MAX_CONCURRENT_UPLOADS_PER_IP,
    ) -> None:
        self.app = app
        self._max_bytes = max_bytes
        self._paths = paths
        self._default_max_bytes = default_max_bytes
        self._max_uploads = max_concurrent_uploads
        self._max_uploads_per_ip = max_concurrent_uploads_per_ip
        self._uploads = 0
        self._uploads_by_ip: dict[str, int] = {}

    async def _reject(self, scope: Scope, receive: Receive, send: Send, error: ApiError) -> None:
        response = JSONResponse(
            status_code=error.status_code,
            content=error.to_payload(),
            headers={"Cache-Control": "no-store", "Connection": "close"},
        )
        await response(scope, receive, send)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        upload = scope.get("method") == "POST" and scope.get("path") in self._paths
        if upload:
            limit, error = self._max_bytes, _UPLOAD_TOO_LARGE
        else:
            limit, error = self._default_max_bytes, _BODY_TOO_LARGE

        declared = _declared_length(scope)
        if declared is not None and declared > limit:
            await self._reject(scope, receive, send, error)
            return

        if not upload:
            await self._call_capped(scope, receive, send, limit, error, deadline=None)
            return

        ip = extract_client_ip(HTTPConnection(scope), ipv6_prefix=_UPLOAD_IPV6_PREFIX)
        if (
            self._uploads >= self._max_uploads
            or self._uploads_by_ip.get(ip, 0) >= self._max_uploads_per_ip
        ):
            await self._reject(scope, receive, send, _TOO_MANY_UPLOADS)
            return
        self._uploads += 1
        self._uploads_by_ip[ip] = self._uploads_by_ip.get(ip, 0) + 1
        try:
            deadline = time.monotonic() + UPLOAD_BODY_DEADLINE_S
            await self._call_capped(scope, receive, send, limit, error, deadline=deadline)
        finally:
            self._uploads -= 1
            remaining = self._uploads_by_ip.get(ip, 1) - 1
            if remaining > 0:
                self._uploads_by_ip[ip] = remaining
            else:
                self._uploads_by_ip.pop(ip, None)

    async def _call_capped(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
        limit: int,
        error: ApiError,
        *,
        deadline: float | None,
    ) -> None:
        received = 0
        rejected = False
        body_done = False

        async def capped_receive() -> Message:
            nonlocal received, rejected, body_done
            if rejected:
                return {"type": "http.disconnect"}
            if deadline is None or body_done:
                message = await receive()
            else:
                try:
                    message = await asyncio.wait_for(
                        receive(), timeout=max(0.0, deadline - time.monotonic())
                    )
                except TimeoutError:
                    rejected = True
                    await self._reject(scope, receive, send, _UPLOAD_TOO_SLOW)
                    return {"type": "http.disconnect"}
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                body_done = not message.get("more_body", False)
                if received > limit:
                    rejected = True
                    await self._reject(scope, receive, send, error)
                    # The app sees a client disconnect and stops parsing; its reply is dropped.
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message: Message) -> None:
            if not rejected:
                await send(message)

        await self.app(scope, capped_receive, guarded_send)
