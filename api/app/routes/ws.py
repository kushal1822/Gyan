"""WebSocket routes for live voice interviews (/ws/interview/{id}) and dev duplex testing."""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import inspect
import json
import logging
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Any, Literal, cast

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.config import Settings, get_settings
from app.core.ports import StaleEpochError
from app.core.protocol import (
    AUTH_TIMEOUT_S,
    CLOSE_AUTH,
    CLOSE_CAPACITY,
    CLOSE_NOT_FOUND,
    CLOSE_NOT_LIVE,
    CLOSE_SUPERSEDED,
    DOWNLINK_SAMPLE_RATE,
    UPLINK_FRAME_BYTES,
    downlink_header,
)
from app.core.types import EchoMode, SessionSnapshot
from app.providers.gnani_stt import (
    GnaniSttLink,
    SttClosed,
    SttError,
    SttEvent,
    SttSpeechStart,
    SttTranscript,
)
from app.providers.gnani_tts import GnaniTtsLink, TtsError
from app.providers.llm_router import LiveLlmRouter
from app.providers.pacing import GnaniPacer, get_gnani_pacer
from app.runtime.actor import SessionRuntime
from app.runtime.memory import DevRuntimeServices, create_dev_services
from app.services.quota import reserve_excluded
from app.services.ratelimit import extract_client_ip

logger = logging.getLogger(__name__)

router = APIRouter()


@dataclass
class _ActiveSocketEntry:
    session_id: str
    epoch: int
    websocket: WebSocket
    loop: asyncio.AbstractEventLoop
    runtime: SessionRuntime | None = None
    send_lock: asyncio.Lock | None = None
    superseded: bool = False
    # LLM calls and active seconds this connection inherited from the one it replaced, so a
    # takeover before its runtime exists still passes them on.
    spent_floor: tuple[int, float] = (0, 0.0)


_ACTIVE_CONNECTIONS: dict[str, _ActiveSocketEntry] = {}
_ACTIVE_LOCK = threading.Lock()

MAX_PREAUTH_SOCKETS = 20
MAX_PREAUTH_SOCKETS_PER_IP = 4
# Client JSON messages are tiny; anything bigger is dropped before it is parsed.
MAX_TEXT_FRAME_CHARS = 16_384
_PREAUTH_GATE_LOCK = threading.Lock()


class _PreAuthGate:
    """Counts sockets that are connected but have not sent their auth frame yet."""

    def __init__(self, *, total: int, per_ip: int) -> None:
        self._total = total
        self._per_ip = per_ip
        self._count = 0
        self._by_ip: dict[str, int] = {}
        self._lock = threading.Lock()

    def try_enter(self, ip: str) -> bool:
        with self._lock:
            if self._count >= self._total or self._by_ip.get(ip, 0) >= self._per_ip:
                return False
            self._count += 1
            self._by_ip[ip] = self._by_ip.get(ip, 0) + 1
            return True

    def leave(self, ip: str) -> None:
        with self._lock:
            self._count -= 1
            remaining = self._by_ip.get(ip, 0) - 1
            if remaining > 0:
                self._by_ip[ip] = remaining
            else:
                self._by_ip.pop(ip, None)


def _get_preauth_gate(websocket: WebSocket) -> _PreAuthGate:
    state = websocket.app.state
    with _PREAUTH_GATE_LOCK:
        gate = getattr(state, "ws_preauth_gate", None)
        if not isinstance(gate, _PreAuthGate):
            gate = _PreAuthGate(total=MAX_PREAUTH_SOCKETS, per_ip=MAX_PREAUTH_SOCKETS_PER_IP)
            state.ws_preauth_gate = gate
        return gate


def _runtime_spent(entry: _ActiveSocketEntry) -> tuple[int, float]:
    return entry.runtime.spent if entry.runtime is not None else (0, 0.0)


def _max_spent(*spent: tuple[int, float]) -> tuple[int, float]:
    return max(calls for calls, _ in spent), max(elapsed for _, elapsed in spent)


async def _abort_entry(entry: _ActiveSocketEntry) -> None:
    if entry.runtime is not None:
        with contextlib.suppress(Exception):
            await asyncio.wait_for(entry.runtime.force_abort(), timeout=0.5)


def _get_settings_from_ws(websocket: WebSocket) -> Settings:
    settings = getattr(websocket.app.state, "settings", None)
    if isinstance(settings, Settings):
        return settings
    return get_settings()


def _get_pacer(websocket: WebSocket, settings: Settings) -> GnaniPacer:
    pacer = getattr(websocket.app.state, "gnani_pacer", None)
    if isinstance(pacer, GnaniPacer):
        return pacer
    return get_gnani_pacer(settings)


def _origin_allowed(websocket: WebSocket, settings: Settings) -> bool:
    allowed = settings.allowed_origins
    if "*" in allowed:
        return True
    raw = (websocket.headers.get("origin") or "").strip().rstrip("/")
    if not raw:
        return False
    return raw in allowed


def _resolve_services(websocket: WebSocket, settings: Settings) -> tuple[Any, Any, Any, Any] | None:
    state = websocket.app.state
    journal = getattr(state, "journal", None)
    ledger = getattr(state, "ledger", None)
    admission = getattr(state, "admission", None)
    report_jobs = getattr(state, "report_jobs", None)

    if all(x is not None for x in (journal, ledger, admission, report_jobs)):
        return journal, ledger, admission, report_jobs

    if settings.env != "development":
        return None

    dev: DevRuntimeServices | None = getattr(state, "_dev_runtime_services", None)
    if dev is None:
        dev = create_dev_services(max_live_sessions=settings.max_live_sessions)
        state._dev_runtime_services = dev

    return (
        journal if journal is not None else dev.journal,
        ledger if ledger is not None else dev.ledger,
        admission if admission is not None else dev.admission,
        report_jobs if report_jobs is not None else dev.report_jobs,
    )


def _map_attach_error_code(exc: Exception) -> int:
    if isinstance(exc, StaleEpochError):
        return CLOSE_NOT_LIVE
    status_code = getattr(exc, "status_code", None)
    if status_code == 404:
        return CLOSE_NOT_FOUND
    if status_code in (401, 403):
        return CLOSE_AUTH
    if status_code == 409:
        return CLOSE_NOT_LIVE
    if status_code == 429:
        return CLOSE_CAPACITY

    code = str(getattr(exc, "code", "") or "").lower()
    if code == "not_found":
        return CLOSE_NOT_FOUND
    if code in ("forbidden", "unauthorized", "consent_required", "auth_failed"):
        return CLOSE_AUTH
    if code in ("not_live", "conflict", "invalid_status"):
        return CLOSE_NOT_LIVE
    if code in ("capacity", "daily_budget", "rate_limited"):
        return CLOSE_CAPACITY

    if isinstance(exc, (LookupError, KeyError)):
        return CLOSE_NOT_FOUND
    if isinstance(exc, PermissionError):
        return CLOSE_AUTH

    cls_name = type(exc).__name__.lower()
    if "notfound" in cls_name:
        return CLOSE_NOT_FOUND
    if "auth" in cls_name or "forbidden" in cls_name or "consent" in cls_name:
        return CLOSE_AUTH
    if "notlive" in cls_name or "conflict" in cls_name or "status" in cls_name:
        return CLOSE_NOT_LIVE
    return 1011


async def _call_maybe_async(fn: Any, *args: Any) -> Any:
    result = fn(*args)
    if inspect.isawaitable(result):
        return await result
    return result


def _build_stt_link(
    websocket: WebSocket,
    *,
    settings: Settings,
    pacer: GnaniPacer,
    on_event: Any,
    keyterms: list[str] | None = None,
    topic: str | None = None,
    previous_text: str | None = None,
    ledger: Any = None,
) -> Any:
    factory = getattr(websocket.app.state, "stt_factory", None)
    if factory is not None:
        return factory(
            settings=settings,
            pacer=pacer,
            on_event=on_event,
            keyterms=keyterms,
            topic=topic,
            previous_text=previous_text,
            ledger=ledger,
        )
    return GnaniSttLink(
        settings=settings,
        pacer=pacer,
        on_event=on_event,
        keyterms=keyterms,
        topic=topic,
        previous_text=previous_text,
        ledger=ledger,
    )


def _build_tts_link(
    websocket: WebSocket,
    *,
    settings: Settings,
    pacer: GnaniPacer,
    ledger: Any = None,
) -> Any:
    factory = getattr(websocket.app.state, "tts_factory", None)
    if factory is not None:
        return factory(settings=settings, pacer=pacer, ledger=ledger)
    return GnaniTtsLink(settings=settings, pacer=pacer, ledger=ledger)


def _build_llm_router(
    websocket: WebSocket,
    *,
    settings: Settings,
    ledger: Any = None,
) -> tuple[Any, bool]:
    factory = getattr(websocket.app.state, "llm_factory", None)
    if factory is not None:
        return factory(settings=settings, ledger=ledger), False
    shared = getattr(websocket.app.state, "llm_router", None)
    if shared is not None:
        return shared, False
    return LiveLlmRouter(settings=settings, ledger=ledger), True


def _previous_text_for_resume(snapshot: SessionSnapshot) -> str | None:
    if not snapshot.turns:
        return None
    recent = [
        t.text.strip() for t in snapshot.turns[-4:] if t.role == "candidate" and t.text.strip()
    ]
    if not recent:
        return None
    joined = " ".join(recent)
    return joined[-300:]


async def _receive_auth_frame(
    websocket: WebSocket, timeout_s: float
) -> tuple[str, Literal["start", "resume"], EchoMode] | None:
    try:
        async with asyncio.timeout(timeout_s):
            msg = await websocket.receive()
    except (TimeoutError, WebSocketDisconnect):
        return None
    except Exception:  # noqa: BLE001
        return None

    if msg.get("type") == "websocket.disconnect":
        return None
    raw_text = msg.get("text")
    if not raw_text or len(raw_text) > MAX_TEXT_FRAME_CHARS:
        return None
    try:
        data = json.loads(raw_text)
    except (ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or data.get("t") != "auth":
        return None

    owner_key = data.get("owner_key")
    mode = data.get("mode")
    echo_mode = data.get("echo_mode")
    if not isinstance(owner_key, str) or not owner_key.strip():
        return None
    if mode not in ("start", "resume"):
        return None
    if echo_mode not in ("headset", "speakers"):
        return None
    return owner_key.strip(), cast(Literal["start", "resume"], mode), cast(EchoMode, echo_mode)


@router.websocket("/ws/interview/{session_id}")
async def ws_interview(websocket: WebSocket, session_id: str) -> None:
    """Live voice interview WebSocket endpoint per docs/protocol.md."""
    settings = _get_settings_from_ws(websocket)
    if not _origin_allowed(websocket, settings):
        await websocket.close(code=CLOSE_AUTH, reason="origin not allowed")
        return

    try:
        session_id = str(uuid.UUID(session_id))
    except ValueError:
        await websocket.accept()
        await websocket.close(code=CLOSE_NOT_FOUND, reason="session not found")
        return

    gate = _get_preauth_gate(websocket)
    client_ip = extract_client_ip(websocket)
    if not gate.try_enter(client_ip):
        await websocket.accept()
        await websocket.close(code=CLOSE_CAPACITY, reason="too many pending connections")
        return
    try:
        await websocket.accept()
        auth_timeout_s = float(getattr(websocket.app.state, "ws_auth_timeout_s", AUTH_TIMEOUT_S))
        auth = await _receive_auth_frame(websocket, auth_timeout_s)
    finally:
        gate.leave(client_ip)
    if auth is None:
        await websocket.close(code=CLOSE_AUTH, reason="auth required")
        return
    owner_key, mode, echo_mode = auth

    resolved = _resolve_services(websocket, settings)
    if resolved is None:
        logger.error("Interview WS services not wired on app.state in production")
        await websocket.close(code=1011, reason="server not configured")
        return
    journal, ledger, admission, report_jobs = resolved

    owner_key_hash = hashlib.sha256(owner_key.encode("utf-8")).hexdigest()
    acquired = False
    try:
        acquired = bool(await _call_maybe_async(admission.acquire, session_id, owner_key_hash))
    except (LookupError, PermissionError) as exc:
        await websocket.close(code=_map_attach_error_code(exc), reason="attach rejected")
        return
    except Exception as exc:  # noqa: BLE001
        logger.warning("Admission acquire failed (%s)", type(exc).__name__)
        acquired = False

    if not acquired:
        await websocket.close(code=CLOSE_CAPACITY, reason="capacity reached")
        return

    try:
        snapshot: SessionSnapshot = await journal.attach(session_id, owner_key_hash)
    except Exception as exc:  # noqa: BLE001
        with _ACTIVE_LOCK:
            still_owned_elsewhere = session_id in _ACTIVE_CONNECTIONS
        if not still_owned_elsewhere:
            with contextlib.suppress(BaseException):
                await _call_maybe_async(admission.release, session_id)
        code = _map_attach_error_code(exc)
        logger.info(
            "WS attach rejected session=%s code=%d (%s)", session_id, code, type(exc).__name__
        )
        await websocket.close(code=code, reason="attach rejected")
        return

    # Scoped to this connection's task; every task the runtime spawns inherits it.
    reserve_excluded.set(snapshot.plan.source != "sample")

    send_lock = asyncio.Lock()
    current_loop = asyncio.get_running_loop()
    entry = _ActiveSocketEntry(
        session_id=session_id,
        epoch=snapshot.epoch,
        websocket=websocket,
        loop=current_loop,
        send_lock=send_lock,
    )

    # Supersede any older local socket for the same session.
    older: _ActiveSocketEntry | None = None
    already_superseded = False
    with _ACTIVE_LOCK:
        existing = _ACTIVE_CONNECTIONS.get(session_id)
        if existing is not None and existing.epoch < snapshot.epoch:
            older = existing
            older.superseded = True
            entry.spent_floor = _max_spent(older.spent_floor, _runtime_spent(older))
            _ACTIVE_CONNECTIONS[session_id] = entry
        elif existing is not None and existing.epoch >= snapshot.epoch:
            already_superseded = True
        else:
            _ACTIVE_CONNECTIONS[session_id] = entry

    if already_superseded:
        await websocket.close(code=CLOSE_SUPERSEDED, reason="superseded")
        return

    if older is not None:
        if older.loop is current_loop:
            await _abort_entry(older)
        elif not older.loop.is_closed():
            fut = asyncio.run_coroutine_threadsafe(_abort_entry(older), older.loop)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(asyncio.wrap_future(fut), timeout=1.0)
        # The aborted runtime can't save any more (its epoch is stale): carry over what it
        # spent, so reconnecting can't reset the LLM cap or the interview clock.
        calls, elapsed = _max_spent(
            entry.spent_floor,
            _runtime_spent(older),
            (snapshot.cursor.llm_calls, snapshot.cursor.active_elapsed_s),
        )
        snapshot.cursor.llm_calls = calls
        snapshot.cursor.active_elapsed_s = elapsed
        entry.spent_floor = (calls, elapsed)

    pacer = _get_pacer(websocket, settings)
    llm, owns_llm = _build_llm_router(websocket, settings=settings, ledger=ledger)
    tts = _build_tts_link(websocket, settings=settings, pacer=pacer, ledger=ledger)
    client_gone = False

    async def safe_send_json(payload: dict[str, Any]) -> None:
        if client_gone:
            return
        async with send_lock:
            if client_gone:
                return
            await websocket.send_json(payload)

    async def safe_send_bytes(data: bytes) -> None:
        if client_gone:
            return
        async with send_lock:
            if client_gone:
                return
            await websocket.send_bytes(data)

    async def safe_close(code: int, reason: str) -> None:
        async with send_lock:
            with contextlib.suppress(Exception):
                await websocket.close(code=code, reason=reason)

    runtime = SessionRuntime(
        snapshot=snapshot,
        settings=settings,
        mode=mode,
        echo_mode=echo_mode,
        client_send_json=safe_send_json,
        client_send_bytes=safe_send_bytes,
        client_close=safe_close,
        stt=None,
        tts=tts,
        llm=llm,
        journal=journal,
        report_jobs=report_jobs,
    )
    entry.runtime = runtime

    prev_text = _previous_text_for_resume(snapshot) if mode == "resume" else None
    stt = _build_stt_link(
        websocket,
        settings=settings,
        pacer=pacer,
        on_event=runtime.handle_stt_event,
        keyterms=snapshot.plan.keyterms,
        topic=snapshot.plan.role_title,
        previous_text=prev_text,
        ledger=ledger,
    )
    runtime.attach_stt(stt)

    warm_task: asyncio.Task[None] | None = None
    llm_prewarm_task: asyncio.Task[None] | None = None
    reader_task: asyncio.Task[None] | None = None
    done_task: asyncio.Task[None] | None = None
    try:
        try:
            if entry.superseded:
                return  # A newer socket took over while this one was still starting.
            try:
                await stt.start()
            except Exception as exc:  # noqa: BLE001
                logger.warning(
                    "STT startup failed (%s); falling back to typed mode", type(exc).__name__
                )
                await safe_send_json(
                    {
                        "t": "notice",
                        "code": "typed_mode",
                        "message": (
                            "Voice recognition is unavailable right now. You can type your answers."
                        ),
                    }
                )

            # Pre-open TTS warm socket via pacer & pre-warm LLM TLS during greeting.
            if hasattr(tts, "warm_connect"):
                warm_task = asyncio.create_task(tts.warm_connect(), name=f"tts-warm-{session_id}")
            if hasattr(llm, "prewarm"):
                llm_prewarm_task = asyncio.create_task(
                    llm.prewarm(), name=f"llm-prewarm-{session_id}"
                )

            runtime.start()

            async def _client_reader() -> None:
                nonlocal client_gone
                try:
                    while True:
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            return
                        raw_bytes = msg.get("bytes")
                        if raw_bytes is not None:
                            if len(raw_bytes) == UPLINK_FRAME_BYTES:
                                stt.push_audio(raw_bytes)
                            continue
                        raw_text = msg.get("text")
                        if not raw_text or len(raw_text) > MAX_TEXT_FRAME_CHARS:
                            continue
                        try:
                            data = json.loads(raw_text)
                        except (ValueError, RecursionError):
                            continue
                        if not isinstance(data, dict):
                            continue
                        if data.get("t") == "ping":
                            await safe_send_json(
                                {
                                    "t": "pong",
                                    "at_ms": data.get("at_ms"),
                                    "server_ms": int(time.time() * 1000),
                                }
                            )
                            continue
                        runtime.handle_client_message(data)
                finally:
                    client_gone = True

            reader_task = asyncio.create_task(_client_reader(), name=f"ws-reader-{session_id}")
            done_task = asyncio.create_task(runtime.wait_done(), name=f"ws-done-{session_id}")
            _, pending = await asyncio.wait(
                {reader_task, done_task},
                timeout=float(settings.ws_max_lifetime_s),
                return_when=asyncio.FIRST_COMPLETED,
            )
            client_gone = True
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except WebSocketDisconnect:
            client_gone = True
        finally:
            client_gone = True
            for pre_task in (warm_task, llm_prewarm_task):
                if pre_task is not None:
                    pre_task.cancel()
                    await asyncio.gather(pre_task, return_exceptions=True)
            try:
                await asyncio.wait_for(
                    runtime.stop(reason="superseded" if entry.superseded else "disconnected"),
                    timeout=9.0,
                )
            except BaseException:  # noqa: BLE001
                await runtime.force_abort()
            with contextlib.suppress(BaseException):
                await stt.close()
            with contextlib.suppress(BaseException):
                await tts.close()
            if owns_llm and hasattr(llm, "aclose"):
                with contextlib.suppress(BaseException):
                    await llm.aclose()
            if entry.superseded:
                await safe_close(CLOSE_SUPERSEDED, "superseded by newer connection")
    finally:
        # Outermost finally ensures registry cleanup & admission release on CancelledError.
        is_owner = False
        with _ACTIVE_LOCK:
            if _ACTIVE_CONNECTIONS.get(session_id) is entry:
                del _ACTIVE_CONNECTIONS[session_id]
                is_owner = True

        if is_owner:
            try:
                res = admission.release(session_id)
                if inspect.isawaitable(res):
                    await res
            except BaseException as exc:  # noqa: BLE001
                logger.warning("Admission release failed (%s)", type(exc).__name__)


@router.websocket("/ws/dev/duplex")
async def ws_dev_duplex(websocket: WebSocket) -> None:
    """Development-only raw duplex endpoint: binary PCM -> STT captions; {"t":"say"} -> TTS PCM."""
    settings = _get_settings_from_ws(websocket)
    if settings.env != "development":
        await websocket.close(code=CLOSE_NOT_FOUND, reason="disabled outside development")
        return

    await websocket.accept()
    pacer = _get_pacer(websocket, settings)
    send_lock = asyncio.Lock()
    stt_queue: asyncio.Queue[SttEvent] = asyncio.Queue()

    stt = _build_stt_link(
        websocket,
        settings=settings,
        pacer=pacer,
        on_event=stt_queue.put_nowait,
        keyterms=["Finlytics", "Kafka", "Kubernetes", "Helm", "Redis", "Postgres", "pgBouncer"],
        topic="backend engineering voice test",
    )
    tts = _build_tts_link(websocket, settings=settings, pacer=pacer)

    async def safe_send_json(payload: dict[str, Any]) -> None:
        async with send_lock:
            await websocket.send_json(payload)

    async def safe_send_bytes(data: bytes) -> None:
        async with send_lock:
            await websocket.send_bytes(data)

    caption_seq = 0
    gen = 0
    stop_event = asyncio.Event()

    async def stt_forwarder() -> None:
        nonlocal caption_seq
        try:
            while not stop_event.is_set():
                event = await stt_queue.get()
                if isinstance(event, SttTranscript):
                    if not event.text:
                        continue
                    caption_seq += 1
                    await safe_send_json(
                        {
                            "t": "caption",
                            "role": "candidate",
                            "seq": caption_seq,
                            "text": event.text,
                            "final": True,
                            "segment_id": event.segment_id,
                            "latency_ms": event.latency_ms,
                        }
                    )
                elif isinstance(event, SttSpeechStart):
                    await safe_send_json({"t": "speech_start", "utterance_id": event.utterance_id})
                elif isinstance(event, SttError):
                    await safe_send_json(
                        {"t": "notice", "code": "stt_reconnecting", "message": event.message}
                    )
                elif isinstance(event, SttClosed) and event.will_reconnect:
                    await safe_send_json(
                        {
                            "t": "notice",
                            "code": "stt_reconnecting",
                            "message": "Reconnecting STT...",
                        }
                    )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.debug("dev duplex stt_forwarder stopped (%s)", type(exc).__name__)

    async def handle_say(text: str, current_gen: int) -> None:
        t0 = time.perf_counter()
        first_audio_ms: float | None = None
        total_bytes = 0
        chunk_seq = 0
        try:
            async for pcm in tts.synthesize(current_gen, text):
                if first_audio_ms is None:
                    first_audio_ms = round((time.perf_counter() - t0) * 1000.0, 1)
                total_bytes += len(pcm)
                await safe_send_bytes(downlink_header(current_gen, chunk_seq) + pcm)
                chunk_seq += 1
            audio_ms = round(total_bytes / 2 / DOWNLINK_SAMPLE_RATE * 1000.0, 1)
            await safe_send_json(
                {
                    "t": "say_done",
                    "gen": current_gen,
                    "chunks": chunk_seq,
                    "audio_ms": audio_ms,
                    "first_audio_ms": first_audio_ms,
                    "total_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                }
            )
        except TtsError as exc:
            await safe_send_json({"t": "notice", "code": "typed_mode", "message": str(exc)})

    fwd_task: asyncio.Task[None] | None = None
    warm_task: asyncio.Task[None] | None = None
    tts_tasks: set[asyncio.Task[None]] = set()
    try:
        await stt.start()
        # Open TTS warm socket via pacer (~1.1 s after STT handshake, per M13).
        warm_task = asyncio.create_task(tts.warm_connect(), name="dev-duplex-tts-warm")
        fwd_task = asyncio.create_task(stt_forwarder(), name="dev-duplex-stt-fwd")

        while True:
            msg = await websocket.receive()
            msg_type = msg.get("type")
            if msg_type == "websocket.disconnect":
                break
            raw_bytes = msg.get("bytes")
            if raw_bytes is not None:
                stt.push_audio(raw_bytes)
                continue
            raw_text = msg.get("text")
            if not raw_text:
                continue
            try:
                data = json.loads(raw_text)
            except json.JSONDecodeError:
                continue
            kind = data.get("t")
            if kind == "say":
                text = str(data.get("text") or "").strip()
                if text:
                    gen += 1
                    task = asyncio.create_task(handle_say(text, gen))
                    tts_tasks.add(task)
                    task.add_done_callback(tts_tasks.discard)
            elif kind == "commit":
                await stt.commit()
            elif kind == "ping":
                await safe_send_json(
                    {
                        "t": "pong",
                        "at_ms": data.get("at_ms"),
                        "server_ms": int(time.time() * 1000),
                    }
                )
    except WebSocketDisconnect:
        pass
    finally:
        stop_event.set()
        pending_tasks = [t for t in (*tts_tasks, warm_task, fwd_task) if t is not None]
        for t in pending_tasks:
            t.cancel()
        try:
            if pending_tasks:
                await asyncio.gather(*pending_tasks, return_exceptions=True)
        finally:
            try:
                await stt.close()
            finally:
                await tts.close()
