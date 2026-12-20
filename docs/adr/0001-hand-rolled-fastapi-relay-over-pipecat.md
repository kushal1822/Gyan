---
status: accepted
date: 2026-12-18
---

# 0001. Hand-rolled FastAPI actor relay over Pipecat

Gyan runs a single-consumer `SessionRuntime` actor inside FastAPI (`api/app/runtime/actor.py`) over a pure-Python interview core (`api/app/interview/live.py`) instead of adopting Pipecat with `pipecat-gnani`.

Three verified constraints ruled out Pipecat for this host and API:
1. **Dependency pin conflict:** `pipecat-gnani==0.6.1` pins `websockets<16,>=12`, conflicting with our backend's `websockets>=17.4` (`api/pyproject.toml`).
2. **Missing raw Gnani controls:** The community plugin does not document or expose Prisma v3.0 `commit`, `x-min-silence-ms`, `x-vad-threshold`, or `x-idle-timeout-sec` upgrade headers, nor did it surface the undocumented Timbre v3.0 two-`complete` quirk discovered in our 18 Dec spike.
3. **Host envelope and transport mismatch:** Render Free provides `0.1 vCPU / 512 MB`, ruling out local ONNX Silero VAD or Smart-Turn models. Pipecat's own transport docs also advise against using its WebSocket transport for browser-to-server voice and note that its JavaScript WebSocket client does not reconnect.

## Considered Options

- **Pipecat + `pipecat.flows` + `pipecat-gnani`:** Built-in interruption and flow primitives, but blocked by the `websockets` conflict, missing raw Gnani headers, 0.1 vCPU footprint, and non-reconnecting WS client.
- **LiveKit Agents + `livekit-plugins-gnani`:** Strong WebRTC transport and exposes raw Gnani headers, but adds a second deployment surface and operational target outside free HTTP-only hosting.
- **LangGraph for live turn orchestration:** Adds a second checkpoint store beside Postgres for a bounded, linear interview loop.

## Consequences

- We own audio pacing (`GnaniPacer`: 18/20 socket budget, 1.1 s request spacing), generation-fenced audio flushes, and epoch-fenced DB writes.
- Concurrency races between STT, TTS, LLM streams, client messages, timers, and DB writes are eliminated by serialising every mutation through one `asyncio.Queue` consumer per session (`SessionRuntime`), covered by deterministic contract tests (`api/tests/runtime/`).
- Keeping `api/app/interview/live.py` and `api/app/assessment/` free of transport imports allows swapping in a Pipecat or LiveKit transport adapter later without rewriting interview logic.
