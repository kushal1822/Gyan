"""Live voice smoke harness for G0 (/ws/dev/duplex) and G1 (/ws/interview/{session_id}).

Run from api/:
  uv run --no-sync python scripts/voice_smoke.py g0
  uv run --no-sync python scripts/voice_smoke.py g1

Starts an ephemeral local FastAPI server (unless --url is passed) and shuts it down cleanly.
Never prints API keys, owner keys, or database URLs.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import secrets
import struct
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import uvicorn
import websockets
from fastapi import FastAPI

from app.config import get_settings
from app.core.protocol import (
    DOWNLINK_HEADER_BYTES,
    DOWNLINK_SAMPLE_RATE,
    NOTICE_VERSION,
    UPLINK_FRAME_BYTES,
    UPLINK_FRAME_SECONDS,
)
from app.core.types import Cursor, SessionSnapshot
from app.routes.ws import router as ws_router
from app.runtime.memory import InMemoryReportJobs, create_dev_services

API_DIR = Path(__file__).resolve().parents[1]
LONG_ANSWER_PCM = API_DIR / "scripts" / "spike" / "audio" / "long_answer.pcm"


def _ms(t0: float) -> float:
    return round((time.perf_counter() - t0) * 1000.0, 1)


def build_dev_app() -> FastAPI:
    """Tiny dev ASGI app mounting only app.routes.ws.router (does not depend on DB)."""
    settings = get_settings()
    app = FastAPI(title="Gyan Voice Smoke Dev App")
    app.state.settings = settings
    app.include_router(ws_router)
    return app


def build_g1_memory_app() -> tuple[FastAPI, str, str]:
    """Build a dev app backed by app.runtime.memory + bundled sample plan for G1 fallback."""
    from app.interview.sample import load_sample

    settings = get_settings()
    _, _, plan = load_sample()
    services = create_dev_services(max_live_sessions=settings.max_live_sessions)
    session_id = "00000000-0000-4000-8000-000000000001"
    owner_key = secrets.token_urlsafe(16)
    snapshot = SessionSnapshot(
        id=session_id,
        status="consented",
        epoch=0,
        plan=plan,
        cursor=Cursor(),
        turns=[],
        prefs={"duration_min": 5},
        echo_mode="headset",
        limit_s=300,
    )
    services.journal.seed(snapshot, owner_key=owner_key, recording_consent=True)

    app = FastAPI(title="Gyan Voice Smoke G1 Memory App")
    app.state.settings = settings
    app.state.journal = services.journal
    app.state.ledger = services.ledger
    app.state.admission = services.admission
    app.state.report_jobs = services.report_jobs
    app.include_router(ws_router)
    return app, session_id, owner_key


class _EmbeddedUvicorn:
    """Runs uvicorn in-process on a background task and stops it cleanly on exit."""

    def __init__(self, app: FastAPI, host: str = "127.0.0.1", port: int = 8000) -> None:
        self._config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="warning",
            ws_per_message_deflate=False,
        )
        self._server = uvicorn.Server(self._config)
        self._task: asyncio.Task[None] | None = None

    async def __aenter__(self) -> _EmbeddedUvicorn:
        self._task = asyncio.create_task(self._server.serve())
        for _ in range(100):
            if self._server.started:
                return self
            if self._task.done():
                exc = self._task.exception()
                raise RuntimeError(f"Embedded uvicorn exited early: {exc}")
            await asyncio.sleep(0.05)
        raise TimeoutError("Embedded uvicorn failed to start within 5 s")

    async def __aexit__(self, *args: Any) -> None:
        self._server.should_exit = True
        if self._task is not None:
            try:
                await asyncio.wait_for(self._task, timeout=5.0)
            except TimeoutError:
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)


async def run_g0(ws_base_url: str, pcm_path: Path) -> int:
    """G0: stream long_answer.pcm through /ws/dev/duplex at real-time cadence + say -> TTS."""
    if not pcm_path.exists():
        print(f"ERROR: PCM fixture missing at {pcm_path}", file=sys.stderr)
        return 1

    pcm = pcm_path.read_bytes()
    silence_tail = b"\x00" * (UPLINK_FRAME_BYTES * 30)  # ~960 ms silence tail
    audio = pcm + silence_tail
    url = f"{ws_base_url.rstrip('/')}/ws/dev/duplex"

    t_connect0 = time.perf_counter()
    captions: list[dict[str, Any]] = []
    speech_starts: list[float] = []
    tts_chunks: list[tuple[int, int, int]] = []
    say_done: dict[str, Any] | None = None
    say_done_event = asyncio.Event()
    t_say0: float | None = None
    tts_first_frame_ms: float | None = None

    async with websockets.connect(url, compression=None, max_size=None) as ws:
        connect_ms = _ms(t_connect0)
        t_stream0 = time.perf_counter()

        async def reader() -> None:
            nonlocal say_done, tts_first_frame_ms
            async for raw in ws:
                if isinstance(raw, bytes):
                    if len(raw) >= DOWNLINK_HEADER_BYTES:
                        gen, seq = struct.unpack("<II", raw[:DOWNLINK_HEADER_BYTES])
                        if t_say0 is not None and tts_first_frame_ms is None:
                            tts_first_frame_ms = _ms(t_say0)
                        tts_chunks.append((gen, seq, len(raw) - DOWNLINK_HEADER_BYTES))
                    continue
                msg = json.loads(raw)
                kind = msg.get("t")
                if kind == "speech_start":
                    speech_starts.append(_ms(t_stream0))
                elif kind == "caption":
                    captions.append({"at_ms": _ms(t_stream0), **msg})
                elif kind == "say_done":
                    say_done = msg
                    say_done_event.set()
                elif kind == "notice":
                    print(f"[G0 notice] {msg.get('code')}: {msg.get('message')}")

        rtask = asyncio.create_task(reader())
        try:
            # 1) Stream long_answer.pcm at real-time 32 ms cadence.
            frame_idx = 0
            for offset in range(0, len(audio), UPLINK_FRAME_BYTES):
                target = t_stream0 + frame_idx * UPLINK_FRAME_SECONDS
                wait_s = target - time.perf_counter()
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
                frame = audio[offset : offset + UPLINK_FRAME_BYTES].ljust(
                    UPLINK_FRAME_BYTES, b"\x00"
                )
                await ws.send(frame)
                frame_idx += 1

            t_commit0 = time.perf_counter()
            await ws.send(json.dumps({"t": "commit"}))
            # Wait briefly for any final segment after commit.
            await asyncio.sleep(2.2)
            stream_elapsed_ms = _ms(t_stream0)
            post_commit_ms = _ms(t_commit0)

            # 2) say -> TTS round trip.
            say_text = "Hi, I'm Gyan. Walk me through how you cut Kafka lag at Finlytics."
            t_say0 = time.perf_counter()
            await ws.send(json.dumps({"t": "say", "text": say_text}))
            await asyncio.wait_for(say_done_event.wait(), timeout=15.0)
            say_rtt_ms = _ms(t_say0)
        finally:
            rtask.cancel()
            await asyncio.gather(rtask, return_exceptions=True)

    pcm_bytes_total = sum(size for _, _, size in tts_chunks)
    pcm_audio_ms = round(pcm_bytes_total / 2 / DOWNLINK_SAMPLE_RATE * 1000.0, 1)
    combined_caption = " ".join(c.get("text", "") for c in captions).strip()

    print("=== G0 /ws/dev/duplex smoke results ===")
    print(f"connect_ms:         {connect_ms}")
    print(f"uplink_frames:      {frame_idx} ({round(frame_idx * 32 / 1000, 2)} s audio+tail)")
    print(f"speech_start_ms:    {speech_starts}")
    print(
        f"stt_segments:       {len(captions)} "
        f"(stream_total={stream_elapsed_ms} ms, post_commit={post_commit_ms} ms)"
    )
    for idx, cap in enumerate(captions, 1):
        print(
            f"  seg {idx}: at={cap['at_ms']} ms gnani_latency={cap.get('latency_ms')} ms "
            f"text={cap.get('text')!r}"
        )
    print(f"tts_first_frame_ms: {tts_first_frame_ms}")
    print(f"tts_round_trip_ms:  {say_rtt_ms}")
    print(
        f"tts_chunks:         {len(tts_chunks)} "
        f"({pcm_bytes_total} bytes, {pcm_audio_ms} ms @ 24kHz)"
    )
    if say_done is not None:
        print(f"tts_server_report:  {say_done}")

    ok = bool(combined_caption) and len(tts_chunks) > 0 and pcm_bytes_total > 0
    print(f"G0_PASS:            {ok}")
    return 0 if ok else 2


async def run_g1(
    ws_base_url: str,
    *,
    session_id: str,
    owner_key: str,
    pcm_path: Path,
    origin: str,
    backend_label: str,
) -> int:
    """G1: one full live turn (speech in -> STT -> LLM -> TTS audio out) over /ws/interview/{id}."""
    if not pcm_path.exists():
        print(f"ERROR: PCM fixture missing at {pcm_path}", file=sys.stderr)
        return 1

    pcm = pcm_path.read_bytes()
    silence_tail = b"\x00" * (UPLINK_FRAME_BYTES * 8)  # ~256 ms tail before Done/commit
    audio = pcm + silence_tail
    url = f"{ws_base_url.rstrip('/')}/ws/interview/{session_id}"

    audio_by_gen: dict[int, int] = {}
    first_audio_at_by_gen: dict[int, float] = {}
    captions: list[dict[str, Any]] = []
    turn_metrics: list[dict[str, Any]] = []
    notices: list[dict[str, Any]] = []
    ready_msg: dict[str, Any] | None = None
    ended_msg: dict[str, Any] | None = None
    state_history: list[str] = []

    audio_cond = asyncio.Condition()
    listening_event = asyncio.Event()
    ended_event = asyncio.Event()
    t_connect0 = time.perf_counter()

    async def wait_next_gen(after_gen: int, timeout: float = 25.0) -> int:
        async with asyncio.timeout(timeout):
            async with audio_cond:
                while True:
                    newer = [g for g in audio_by_gen if g > after_gen]
                    if newer:
                        return min(newer)
                    await audio_cond.wait()

    async with websockets.connect(
        url,
        additional_headers={"Origin": origin},
        compression=None,
        max_size=None,
    ) as ws:
        connect_ms = _ms(t_connect0)
        await ws.send(
            json.dumps(
                {
                    "t": "auth",
                    "owner_key": owner_key,
                    "mode": "start",
                    "echo_mode": "headset",
                }
            )
        )

        async def reader() -> None:
            nonlocal ready_msg, ended_msg
            async for raw in ws:
                if isinstance(raw, bytes):
                    if len(raw) >= DOWNLINK_HEADER_BYTES:
                        gen, _seq = struct.unpack("<II", raw[:DOWNLINK_HEADER_BYTES])
                        nbytes = len(raw) - DOWNLINK_HEADER_BYTES
                        audio_by_gen[gen] = audio_by_gen.get(gen, 0) + nbytes
                        if gen not in first_audio_at_by_gen:
                            first_audio_at_by_gen[gen] = time.perf_counter()
                        async with audio_cond:
                            audio_cond.notify_all()
                    continue
                msg = json.loads(raw)
                kind = msg.get("t")
                if kind == "ready":
                    ready_msg = msg
                elif kind == "state":
                    st = str(msg.get("state") or "")
                    state_history.append(st)
                    if st == "listening":
                        listening_event.set()
                elif kind == "caption":
                    captions.append(msg)
                elif kind == "turn_metrics":
                    turn_metrics.append(msg)
                elif kind == "notice":
                    notices.append(msg)
                elif kind == "ended":
                    ended_msg = msg
                    ended_event.set()

        rtask = asyncio.create_task(reader())
        try:
            # 1) Unified greeting + Topic 1 opening question (gen 1)
            g1 = await wait_next_gen(0, timeout=20.0)
            await asyncio.sleep(1.5)
            g1_ms = int(audio_by_gen.get(g1, 0) / 2 / DOWNLINK_SAMPLE_RATE * 1000)
            print(f"[G1] greeting+opening gen={g1} ({g1_ms} ms audio)", flush=True)
            await ws.send(
                json.dumps({"t": "playback", "gen": g1, "event": "started", "played_ms": 0})
            )
            await ws.send(
                json.dumps({"t": "playback", "gen": g1, "event": "done", "played_ms": g1_ms})
            )

            await asyncio.wait_for(listening_event.wait(), timeout=10.0)

            # 2) Stream candidate speech (long_answer.pcm) at real-time 32 ms cadence + Done/Space!
            print(f"[G1] streaming {pcm_path.name}...", flush=True)
            t_stream0 = time.perf_counter()
            await ws.send(json.dumps({"t": "vad", "speaking": True, "at_ms": 0}))
            for frame_idx, offset in enumerate(range(0, len(audio), UPLINK_FRAME_BYTES)):
                target = t_stream0 + frame_idx * UPLINK_FRAME_SECONDS
                wait_s = target - time.perf_counter()
                if wait_s > 0:
                    await asyncio.sleep(wait_s)
                frame = audio[offset : offset + UPLINK_FRAME_BYTES].ljust(
                    UPLINK_FRAME_BYTES, b"\x00"
                )
                await ws.send(frame)

            t_done0 = time.perf_counter()
            await ws.send(json.dumps({"t": "vad", "speaking": False, "at_ms": _ms(t_stream0)}))
            await ws.send(json.dumps({"t": "done_speaking"}))

            # 3) Wait for live LLM -> TTS reply audio!
            g2 = await wait_next_gen(g1, timeout=25.0)
            done_to_first_audio_ms = round((first_audio_at_by_gen[g2] - t_done0) * 1000.0, 1)
            await asyncio.sleep(1.2)
            g2_ms = int(audio_by_gen.get(g2, 0) / 2 / DOWNLINK_SAMPLE_RATE * 1000)
            print(
                f"[G1] reply    gen={g2} ({g2_ms} ms audio, "
                f"done_to_first_audio={done_to_first_audio_ms} ms)",
                flush=True,
            )
            await ws.send(
                json.dumps({"t": "playback", "gen": g2, "event": "started", "played_ms": 0})
            )
            await ws.send(
                json.dumps({"t": "playback", "gen": g2, "event": "done", "played_ms": g2_ms})
            )

            # 4) End session gracefully (closing audio -> ended)
            await ws.send(json.dumps({"t": "end"}))
            g3 = await wait_next_gen(g2, timeout=15.0)
            await asyncio.sleep(1.0)
            g3_ms = int(audio_by_gen.get(g3, 0) / 2 / DOWNLINK_SAMPLE_RATE * 1000)
            print(f"[G1] closing  gen={g3} ({g3_ms} ms audio)", flush=True)
            await ws.send(
                json.dumps({"t": "playback", "gen": g3, "event": "done", "played_ms": g3_ms})
            )
            await asyncio.wait_for(ended_event.wait(), timeout=15.0)
        finally:
            rtask.cancel()
            await asyncio.gather(rtask, return_exceptions=True)

    final_cand = [c["text"] for c in captions if c.get("role") == "candidate" and c.get("final")]
    final_int = [c["text"] for c in captions if c.get("role") == "interviewer" and c.get("final")]
    audio_ms_by_gen = {
        g: round(b / 2 / DOWNLINK_SAMPLE_RATE * 1000, 1) for g, b in sorted(audio_by_gen.items())
    }

    print(f"=== G1 /ws/interview smoke results ({backend_label}) ===")
    print(f"connect_ms:             {connect_ms}")
    print(f"ready:                  {ready_msg}")
    print(f"states_seen:            {state_history}")
    print(f"audio_ms_by_gen:        {audio_ms_by_gen}")
    print(f"done_to_first_audio_ms: {done_to_first_audio_ms}")
    print(f"candidate_turn_final:   {final_cand}")
    print(f"interviewer_finals:     {final_int}")
    print(f"turn_metrics:           {turn_metrics}")
    print(f"notices:                {notices}")
    print(f"ended:                  {ended_msg}")

    ok = (
        ready_msg is not None
        and len(audio_by_gen) >= 3
        and audio_by_gen.get(g2, 0) > 0
        and bool(final_cand)
        and bool(turn_metrics)
        and ended_msg is not None
    )
    print(f"G1_PASS:                {ok}")
    return 0 if ok else 2


async def _bootstrap_g1_via_rest(http_base: str) -> tuple[str, str] | None:
    """Try creating + consenting a sample session via real persistence REST routes."""
    owner_key = secrets.token_urlsafe(16)
    headers = {"X-Owner-Key": owner_key}
    async with httpx.AsyncClient(base_url=http_base, timeout=4.0) as client:
        ready = await client.get("/readyz")
        if ready.status_code != 200:
            return None
        created = await client.post("/api/sessions/sample", headers=headers)
        if created.status_code != 201:
            return None
        session_id = str(created.json()["id"])
        consented = await client.post(
            f"/api/sessions/{session_id}/consent",
            headers=headers,
            json={"notice_version": NOTICE_VERSION, "echo_mode": "headset"},
        )
        if consented.status_code != 204:
            return None
        return session_id, owner_key


async def _main_async(args: argparse.Namespace) -> int:
    settings = get_settings()
    origin = settings.allowed_origins[0] if settings.allowed_origins else "http://localhost:3000"

    if args.mode == "g0":
        if args.url:
            return await run_g0(args.url, Path(args.pcm))
        app = build_dev_app()
        async with _EmbeddedUvicorn(app, host=args.host, port=args.port):
            return await run_g0(f"ws://{args.host}:{args.port}", Path(args.pcm))

    if args.url:
        http_base = args.url.replace("ws://", "http://").replace("wss://", "https://")
        boot = await _bootstrap_g1_via_rest(http_base)
        if boot is None:
            print("ERROR: Could not create sample session via REST on --url", file=sys.stderr)
            return 1
        sid, key = boot
        return await run_g1(
            args.url,
            session_id=sid,
            owner_key=key,
            pcm_path=Path(args.pcm),
            origin=origin,
            backend_label="external REST+WS",
        )

    if not args.memory:
        try:
            from app.main import create_app

            real_app = create_app(
                report_jobs=InMemoryReportJobs(),  # skip offline 120B assessor during voice smoke
                enable_purge_loop=False,
                preimport=False,
            )
            async with _EmbeddedUvicorn(real_app, host=args.host, port=args.port):
                http_base = f"http://{args.host}:{args.port}"
                boot = await _bootstrap_g1_via_rest(http_base)
                if boot is not None:
                    sid, key = boot
                    return await run_g1(
                        f"ws://{args.host}:{args.port}",
                        session_id=sid,
                        owner_key=key,
                        pcm_path=Path(args.pcm),
                        origin=origin,
                        backend_label="app.main + Postgres + real providers",
                    )
        except Exception as exc:  # noqa: BLE001
            print(
                f"[G1] Real Postgres app unavailable ({type(exc).__name__}); using memory fallback."
            )

    mem_app, sid, key = build_g1_memory_app()
    async with _EmbeddedUvicorn(mem_app, host=args.host, port=args.port):
        return await run_g1(
            f"ws://{args.host}:{args.port}",
            session_id=sid,
            owner_key=key,
            pcm_path=Path(args.pcm),
            origin=origin,
            backend_label="app.runtime.memory + sample plan + real providers",
        )


def main() -> None:
    parser = argparse.ArgumentParser(description="Gyan live voice smoke harness")
    parser.add_argument("mode", nargs="?", default="g0", choices=["g0", "g1"])
    parser.add_argument("--url", default="", help="Optional ws://host:port of an existing server")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--pcm", default=str(LONG_ANSWER_PCM))
    parser.add_argument("--memory", action="store_true", help="Force in-memory fakes for G1")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(_main_async(args)))


if __name__ == "__main__":
    main()
