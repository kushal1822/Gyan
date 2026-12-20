from __future__ import annotations

import asyncio
import json
from typing import Any

from app.services.body_limit import BodySizeLimitMiddleware

LIMIT = 1_000
OTHER_LIMIT = 100
CHUNK = 256


def _scope(path: str = "/api/sessions", headers: list[tuple[bytes, bytes]] | None = None) -> Any:
    return {"type": "http", "method": "POST", "path": path, "headers": headers or []}


async def _reading_app(scope: Any, receive: Any, send: Any) -> None:
    """Reads the whole body like a form parser, then answers 200 (or 400 on disconnect)."""
    while True:
        message = await receive()
        if message["type"] == "http.disconnect":
            status = 400
            break
        if not message.get("more_body"):
            status = 200
            break
    await send({"type": "http.response.start", "status": status, "headers": []})
    await send({"type": "http.response.body", "body": b""})


async def _call(scope: Any, receive: Any) -> list[Any]:
    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    middleware = BodySizeLimitMiddleware(
        _reading_app,
        max_bytes=LIMIT,
        paths=frozenset({"/api/sessions"}),
        default_max_bytes=OTHER_LIMIT,
    )
    await middleware(scope, receive, send)
    return sent


def _statuses(sent: list[Any]) -> list[int]:
    return [m["status"] for m in sent if m["type"] == "http.response.start"]


async def test_declared_oversize_body_is_rejected_without_reading_it() -> None:
    async def receive() -> Any:
        raise AssertionError("body must not be read")

    sent = await _call(_scope(headers=[(b"content-length", str(LIMIT + 1).encode())]), receive)
    assert _statuses(sent) == [413]
    body = json.loads(
        b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    )
    assert body["error"]["code"] == "too_large"


async def test_undeclared_stream_is_cut_off_at_the_cap() -> None:
    reads = 0

    async def endless_receive() -> Any:
        nonlocal reads
        reads += 1
        if reads > 100:
            raise AssertionError("kept reading far past the cap")
        return {"type": "http.request", "body": b"x" * CHUNK, "more_body": True}

    sent = await _call(_scope(), endless_receive)
    assert _statuses(sent) == [413]
    assert reads <= LIMIT // CHUNK + 1


def _receiver(parts: list[bytes]) -> Any:
    queue = list(parts)

    async def receive() -> Any:
        body = queue.pop(0)
        return {"type": "http.request", "body": body, "more_body": bool(queue)}

    return receive


async def test_uploads_within_the_cap_pass_through() -> None:
    assert _statuses(await _call(_scope(), _receiver([b"x" * 400, b"x" * 400]))) == [200]


async def test_every_other_route_gets_the_small_default_cap() -> None:
    consent = "/api/sessions/0a1b2c3d-0000-4000-8000-00000000abcd/consent"
    small = [b"x" * OTHER_LIMIT]
    assert _statuses(await _call(_scope(path=consent), _receiver(small))) == [200]

    sent = await _call(_scope(path=consent), _receiver([b"x" * (OTHER_LIMIT + 1)]))
    assert _statuses(sent) == [413]
    body = json.loads(
        b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    )
    assert body["error"]["code"] == "too_large"
    assert "Resume" not in body["error"]["message"]

    declared = [(b"content-length", str(OTHER_LIMIT + 1).encode())]
    delete_scope = {**_scope(path="/api/history", headers=declared), "method": "DELETE"}
    assert _statuses(await _call(delete_scope, _receiver([b""]))) == [413]


async def test_only_a_few_uploads_may_be_in_flight_at_once() -> None:
    release = asyncio.Event()

    async def held_app(scope: Any, receive: Any, send: Any) -> None:
        await release.wait()
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b""})

    middleware = BodySizeLimitMiddleware(
        held_app,
        max_bytes=LIMIT,
        paths=frozenset({"/api/sessions"}),
        default_max_bytes=OTHER_LIMIT,
        max_concurrent_uploads=3,
        max_concurrent_uploads_per_ip=2,
    )

    async def upload(ip: str) -> list[int]:
        sent: list[Any] = []

        async def send(message: Any) -> None:
            sent.append(message)

        scope = _scope(headers=[(b"cf-connecting-ip", ip.encode())])
        await middleware(scope, _receiver([b"x"]), send)
        return _statuses(sent)

    held = [asyncio.create_task(upload("198.51.100.1")) for _ in range(2)]
    await asyncio.sleep(0)
    # Each held upload keeps its body in this process's memory until it is parsed.
    assert await upload("198.51.100.1") == [429]
    held.append(asyncio.create_task(upload("198.51.100.2")))
    await asyncio.sleep(0)
    assert await upload("198.51.100.3") == [429]
    release.set()
    assert await asyncio.gather(*held) == [[200], [200], [200]]
    assert await upload("198.51.100.1") == [200]


async def test_an_upload_body_that_trickles_in_is_cut_off(monkeypatch: Any) -> None:
    from app.services import body_limit

    monkeypatch.setattr(body_limit, "UPLOAD_BODY_DEADLINE_S", 0.2)
    first = True

    async def trickle() -> Any:
        nonlocal first
        if first:
            first = False
            return {"type": "http.request", "body": b"x", "more_body": True}
        await asyncio.sleep(10)
        return {"type": "http.request", "body": b"x", "more_body": False}

    sent = await asyncio.wait_for(_call(_scope(), trickle), timeout=2.0)
    assert _statuses(sent) == [408]
