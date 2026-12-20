---
status: accepted
date: 2026-12-18
---

# 0003. One WebSocket instead of WebRTC for the browser voice leg

Gyan connects the candidate's browser to the FastAPI relay over a single binary+JSON WebSocket (`wss://<api>/ws/interview/{session_id}`, with per-message deflate disabled on both hops), rather than WebRTC.

Browser clients cannot connect directly to Gnani STT because `x-api-key-id` and session parameters travel as custom WebSocket upgrade headers and the API key must remain server-side; Gnani's own docs prescribe a thin server relay. Deploying that relay on Render Free (HTTP/HTTPS ingress only, no UDP, no TURN) and Next.js on Vercel Hobby (300 s function WS cap) makes a direct browser↔FastAPI WebSocket the simplest topology that fits free hosting without a second infrastructure vendor.

## Considered Options

- **WebRTC via LiveKit Cloud (`livekit-plugins-gnani`) or Daily:** Eliminates TCP head-of-line blocking on lossy networks and hooks playback directly into the browser's WebRTC acoustic echo canceller, at the cost of a third deployment target, extra credentials, and free-tier cold-start/quota coupling.
- **Self-hosted `SmallWebRTCTransport`:** Requires UDP ports and a production TURN server, which free HTTP-only PaaS hosts do not provide.

## Consequences

- **Accepted trade-off:** Audio over TCP suffers head-of-line blocking on lossy mobile links, and Web Audio playback over a WebSocket is not guaranteed to receive hardware echo cancellation across all laptop drivers.
- **Implemented mitigations:** Exact 1,024-byte (32 ms) 16 kHz PCM16 uplink frames with a bounded silence-shedding queue (never bursting speech into Gnani VAD); 24 kHz PCM16 downlink tagged with `[gen:u32][seq:u32]` into an adaptive AudioWorklet ring buffer; `echoCancellation: "all"` when advertised by `getCapabilities()`, else `true`; and a preflight echo self-test that selects `headset` vs `speakers` mode (speakers mode sends zero-filled uplink frames during AI playback, runs a 3 s token-overlap echo guard, and surfaces Space / Interrupt).
- **Documented upgrade trigger:** If phone-hotspot testing shows more than one audible stall per minute or p95 latency above 2.5 s attributable to the browser↔relay leg, replace only the browser transport adapter with LiveKit Cloud (`ap-south`); the pure-Python conductor, Postgres journal, and Gnani semantics stay unchanged.
