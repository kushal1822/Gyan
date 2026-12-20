# Gyan — AI voice mock interviewer

*by gnani.ai*

Real-time AI voice mock interviewer grounded in a candidate's résumé and target job description, delivering quote-verified JD-fit feedback instead of a 0–100 vanity score.

- **Live demo:** *(added after deploy)*
- **Demo video:** *(added after deploy)*
- **Interactive architecture page (`/architecture`):** *(added after deploy)* · local static diagrams under [`docs/img/`](docs/img/)

> **Why Pydantic AI offline, conductor live.** Gyan uses Pydantic AI strictly for offline jobs — pre-call interview planning and post-call JD-fit assessment — where strict JSON schemas, `output_validator`, and `ModelRetry` enforce verbatim quote verification without making a speaker wait on audio. During the live interview, a deterministic Python conductor (`api/app/interview/live.py`) owns every clock, follow-up budget, and topic transition while streaming one plain-text LLM call per turn with an advisory leading control tag (`[PROBE:x]`, `[NEXT]`, `[WRAP]`). Separating offline verification from live control avoids ~0.9–1.1 s tool-call round trips on every spoken reply while keeping evidence checks mechanical where they matter.

---

## What it does

**Candidate journey:** Setup (upload PDF/DOCX ≤3 MB / ≤10 pages, paste text, or 1-click sample persona) → Data consent → Plan preview (topics + evidence-based "why", never exact questions) → Preflight (mic picker, live meter, measured echo self-test) + AI disclosure & recording consent → Live voice interview (captions, Done/Space commit, barge-in, typed fallback, reload resume) → Quote-verified JD-fit report → Owner-scoped history with one-click delete.

### Requirement areas mapped to features

- **1. Personalised pre-interview planning (`implemented`)**
  - Server-side PDF/DOCX text extraction with scanned-PDF detection, zip-bomb cap (20 MB uncompressed), and contact PII redaction before any LLM call (`api/app/interview/documents.py`). Files are read in a separate process that is killed if it runs past 10 seconds and, on Linux, memory-capped, so a crafted file cannot take down live interviews (`api/app/interview/isolated_parse.py`).
  - Pydantic AI planner (`api/app/interview/planner.py`) extracts 4–8 verbatim JD requirements, maps each against résumé claims (`strong_claim`, `weak_claim`, `not_in_resume`), builds ordered topics with opening questions and 3 probe angles, and derives ≤40 ASCII `keyterms` + `topic` for speech recognition.
  - Bundled sample persona (`POST /api/sessions/sample`) loads a pre-built plan with zero planner LLM spend so reviewers can test immediately even while a cold host wakes.
- **2. Real-time spoken interview (`implemented, pending hosted end-to-end verification`)**
  - Browser single-`AudioContext` worklets (`web/public/worklets/`, `web/src/lib/audio/engine.ts`) capture exact 1,024-byte 16 kHz PCM16 frames every 32 ms and play `[gen:u32][seq:u32]`-tagged 24 kHz PCM16 audio while measuring ear-to-ear latency on one clock.
  - FastAPI single-consumer `SessionRuntime` actor (`api/app/runtime/actor.py`) merges final Gnani segments into one open candidate turn, runs progress-aware end-of-turn gates (700 ms short / 900–1,600 ms open / 1,400 ms dangling / immediate on Done or Space `commit`), enforces persist-before-speak, and handles generation-fenced barge-in (`flush{gen}` + `spoken_text` truncation from `played_ms`).
  - Reloads, drops, restarts, and second tabs all share one Postgres `connection_epoch` compare-and-set resume path (superseding stale tabs with close code `4001`).
- **3. Quote-verified feedback, history & transparency (`implemented`)**
  - Pydantic AI assessor (`api/app/assessment/assessor.py`) evaluates four binary checks per requirement (`own_actions`, `mechanism`, `result`, `judgement`) under a 60 s Postgres job lease (`api/app/services/report_jobs.py`).
  - Deterministic whole-turn verifier (`api/app/assessment/verifier.py`) checks verbatim normalized token runs (≥5 tokens or whole unit) with a 3-token negation guard; the UI renders exact stored transcript spans labelled *"as transcribed"* with jump-to-transcript links.
  - Code computes 1–4 practice levels and forces `not_assessed` whenever a requirement was unasked or had `<15` candidate words (`api/app/assessment/levels.py`). Headline reads `"Demonstrated X of Y requirements · Z not assessed"`.
  - Deterministic delivery metrics (WPM, talk ratio, response delay, interruptions; `api/app/assessment/metrics.py`), owner-scoped History (`/history`), and a dedicated `/architecture` page with interactive diagrams and live `GET /api/stats/latency`.

---

## Architecture

Full wire contract: [`docs/protocol.md`](docs/protocol.md) · Domain vocabulary: [`docs/GLOSSARY.md`](docs/GLOSSARY.md) · Interactive HTML viewers (pan, zoom, Semantic Passport source paths): `web/public/architecture/*.html` (embedded on `/architecture`).

### System context & trust boundaries

![Gyan system context and trust boundaries](docs/img/system-context.svg)

*Browser clients never receive provider API keys. Next.js on Vercel Hobby serves the UI; REST and the single live voice WebSocket terminate at the FastAPI relay on Render Free Singapore, which enforces `Origin` checks, SHA-256 owner keys, `CF-Connecting-IP` rate limits, Gnani pacing (18/20 sockets, 1.1 s interval), and Neon-backed daily quotas.*

### Live turn sequence (18 Dec measured spike timings)

![Gyan live voice turn sequence](docs/img/live-turn.svg)

### Latency budget per hop (measured 18 Dec vs estimated)

![Latency budget per hop waterfall chart](docs/img/latency-waterfall.svg)

*Solid bars are measured p50 component timings from the 18 Dec 2026 spike (dev laptop in India → Gnani/Groq); the dashed bar is an estimated 100–150 ms relay + playout budget. Pressing Done / Space sends Gnani `commit` (429 ms p50), saving 570 ms versus the 400 ms silence gate.*

### Session lifecycle, barge-in & epoch-fenced resume

![Gyan interview session lifecycle](docs/img/session-lifecycle.svg)

---

## Tech stack

- **Frontend (`web/`):** Next.js 16 (App Router, Turbopack), React 19, TypeScript 5, Tailwind CSS 4, shadcn / Radix UI, Motion, `thinking-orbs`, Web Audio API (`AudioWorklet`), Zod.
- **Backend (`api/`):** Python 3.13 (`uv`), FastAPI, Uvicorn (`--ws-per-message-deflate false`), `websockets>=17.4`, `httpx`, Pydantic AI (`pydantic-ai-slim[openai]`), SQLAlchemy 2 (async) + `asyncpg`, Alembic, `pypdf`, `python-docx`.
- **Persistence & hosting:** Neon PostgreSQL (AWS Singapore; pooled URL at runtime with `statement_cache_size=0`, direct unpooled URL for Alembic), Render Free (Singapore, 0.1 vCPU / 512 MB), Vercel Hobby.

---

## Gnani integration & quirks handled

Gyan uses Gnani across all three real-time voice/LLM surfaces:

- **Gnani STT (`prisma-v3.0`, realtime WS `wss://api.vachana.ai/stt/v3/stream`):** 16 kHz PCM16 LE mono (`1,024` bytes / 32 ms), `en-IN`, `format=transcribe`, résumé-derived `keyterms` (≤40 ASCII), `topic`, `previous_text` on reconnect, `x-idle-timeout-sec: 900`, `x-max-speech-s: 30`, and explicit `{"type":"commit"}` on Done / Space (`api/app/providers/gnani_stt.py`).
- **Gnani TTS (`timbre-v3.0`, realtime WS `wss://api.vachana.ai/api/v1/tts`):** voice `Shivani`, raw 24 kHz `linear_pcm` (`container: "raw"`), single warm socket per session, at most 2 clause requests per reply paced through `GnaniPacer` (`1,100` ms spacing, 18/20 socket budget; `api/app/providers/gnani_tts.py`, `api/app/providers/pacing.py`).
- **Gnani Evon v3.5 (`https://api.vachana.ai/v1/chat/completions`, `reasoning_effort: "none"`):** second provider in the live sequential failover chain (`groq-qwen` → `evon` → `groq-gpt-oss-20b`), guarded by `Semaphore(1)` and a 1,500 ms post-cancel cooldown (`api/app/providers/llm_router.py`).

**Provider note:** No Gnani blocker forced a fallback speech provider — Gnani powers 100% of speech recognition and speech synthesis. Groq is an LLM provider used for the primary live slot (`qwen/qwen3.8-27b`, faster at p50/p90 in our spike) and for offline Pydantic AI planning (`openai/gpt-oss-20b`) and assessment (`openai/gpt-oss-120b`) so offline structured jobs do not contend with Evon's 1-request-in-flight / 100K-token daily tier.

**Two undocumented Gnani behaviours observed in the 18 Dec spike and handled in code:**
1. **Two `complete` frames per TTS request:** Every Timbre v3.0 request ends with `{type: "complete", data: {is_final: true, audio: ""}}` followed by `{type: "complete", message: "Streaming completed", request_id}`. Stopping on the first desyncs the next request on the socket. `GnaniTtsLink` ends a request strictly on the second `complete`.
2. **No `processing` event on Prisma v3.0:** Zero `processing` frames arrived across 14 spike sessions. `GnaniSttLink` and `SessionRuntime` never wait on `processing`.

---

## Run locally

### Prerequisites

- Python `3.13` + `uv`
- Node.js `20+` + `npm`
- A PostgreSQL / Neon database URL, `GNANI_API_KEY`, and `GROQ_API_KEY`

### 1. Backend (`api/`)

Copy `api/.env.example` to `api/.env` and fill in your local keys (**never commit `api/.env`**).

Key environment variables (see [`api/.env.example`](api/.env.example) for the complete annotated list):
- `GNANI_API_KEY` — Gnani STT, TTS, and Evon v3.5 key
- `GROQ_API_KEY` — Groq key for live Qwen/20B and offline planner/assessor
- `DATABASE_URL` — Neon pooled connection string (`sslmode=require&channel_binding=require`)
- `DATABASE_URL_UNPOOLED` — optional direct Neon string for Alembic (derived by dropping `-pooler` if unset)
- `ALLOWED_ORIGINS` — comma-separated browser origins (default `http://localhost:3000`)
- `LLM_LIVE_ORDER` (`groq-qwen,evon,groq-gpt-oss-20b`), `LLM_PLANNER_ORDER` (`groq-gpt-oss-20b,groq-gpt-oss-120b`), `LLM_OFFLINE_ORDER` (`groq-gpt-oss-120b,groq-gpt-oss-20b`)
- `MAX_LIVE_SESSIONS=1`, `GNANI_SOCKET_BUDGET=18`, `GNANI_MIN_REQUEST_INTERVAL_MS=1100`, `STT_MIN_SILENCE_MS=600`

```bash
cd api
uv sync
uv run alembic upgrade head
uv run uvicorn app.main:app --reload --host 0.0.0.0 --port 8000 --ws-per-message-deflate false
```

### 2. Frontend (`web/`)

```bash
cd web
npm ci
# Set NEXT_PUBLIC_API_URL=http://localhost:8000 in web/.env.local (or environment)
npm run dev
```

Open `http://localhost:3000` (and `http://localhost:3000/architecture` for the architecture page; append `?mock=1` to preview mock latency stats without a running API).

---

## Tests

### Backend (`api/`)

```bash
cd api
uv run pytest
uv run ruff check .
uv run mypy app
```

### Frontend (`web/`)

```bash
cd web
npm run test:unit
npx --no-install tsc --noEmit
npm run lint
npx --no-install next build
npx playwright test   # uses installed Edge (channel: "msedge")
```

---

## Measured results (18 Dec 2026 spike)

*Conditions: directional measurements taken on 18 Dec 2026 (~19:10 IST) from a dev laptop in India on a corporate network directly against Gnani and Groq (`api/scripts/spike/probe.py`). Hosted Singapore end-to-end timings will be published live on `/architecture` (`GET /api/stats/latency`) after deployment.*

- **Gnani TTS (`timbre-v3.0`, Shivani, raw 24 kHz PCM, warm socket, `n=8`):** first audio chunk **115 ms p50** / 132 ms p90 / 139 ms max; synthesis complete 338 ms p50 (~9× faster than real time); cold TLS+WS connect 284–668 ms (`measured`).
- **Gnani STT (`prisma-v3.0`, `en-IN`, 16 kHz, keyterms + topic, 14 sessions, 0 errors):**
  - `x-min-silence-ms: 400` → **999 ms p50** / 1,084 ms p90; `500` → 1,045 ms p50; `600` (default) → 1,124 ms p50; decode latency 580–940 ms (`measured`).
  - Explicit `commit` → transcript: **429 ms p50** (`n=2`; decode 302–478 ms) (`measured`).
  - `speech_start` arrives ~300 ms after voice onset; all résumé keyterms (Finlytics, Kafka, Kubernetes, Helm, Redis, Postgres, pgBouncer) transcribed accurately (`measured`).
- **Streamed LLMs (~1.1K-token interviewer prompt with control tag):**
  - Groq `qwen/qwen3.8-27b` (`reasoning_effort: none`, 29/30 ok, 1× 429 at 7K TPM): TTFT **284 ms p50** / 398 ms p90; first speakable clause **315 ms p50** / 435 ms p90 (`measured`).
  - Gnani `evon-v3.5` (`reasoning_effort: none`, 10/10 ok, clean abort-then-request): TTFT **388 ms p50** / 592 ms p90; first clause **447 ms p50** / 691 ms p90 (`measured`).
  - Groq `openai/gpt-oss-20b` (`reasoning_effort: low`, 10/10): TTFT **532 ms p50** / 652 ms p90 (`measured`).
  - Groq `openai/gpt-oss-120b` (5/5): TTFT **595 ms p50** / 686 ms p90 (`measured`).
  - Control-tag compliance: **54/54** replies started with a valid leading tag (`measured`).
- **Combined warm ear-to-ear estimate:** ~**1.3–1.4 s** p50 with commit (~300 ms quiet + 429 ms commit + 315 ms Qwen + 115 ms TTS + 100–150 ms relay/playout); ~**1.55–1.65 s** silence-gated (`designed / estimated`; end-to-end hosted voice pass `implemented, pending end-to-end verification`).

---

## Decisions (ADRs)

- [`docs/adr/0001-hand-rolled-fastapi-relay-over-pipecat.md`](docs/adr/0001-hand-rolled-fastapi-relay-over-pipecat.md) — Single-consumer FastAPI actor over Pipecat (`websockets<16` conflict, missing raw Gnani headers, 0.1 vCPU host)
- [`docs/adr/0002-llm-routing-and-no-hedging.md`](docs/adr/0002-llm-routing-and-no-hedging.md) — Live sequential failover (`Qwen → Evon → 20B`), 20B-first planner, 120B assessor, why no hedging
- [`docs/adr/0003-single-websocket-instead-of-webrtc.md`](docs/adr/0003-single-websocket-instead-of-webrtc.md) — Single binary+JSON WSS vs WebRTC trade-offs and LiveKit upgrade trigger
- [`docs/adr/0004-quote-verified-evidence-and-not-assessed.md`](docs/adr/0004-quote-verified-evidence-and-not-assessed.md) — Whole-turn negation-guarded quote verifier, code-computed 1–4 levels, and `not_assessed`
- [`docs/adr/0005-owner-key-identity-and-privacy-retention.md`](docs/adr/0005-owner-key-identity-and-privacy-retention.md) — No-login 128-bit owner key, split consent, and 30-day text-only retention
- [`docs/GLOSSARY.md`](docs/GLOSSARY.md) — Canonical domain terms
- [`docs/protocol.md`](docs/protocol.md) — Frozen REST & WebSocket wire contract

---

## Honest limits

- **Cold starts:** Render Free sleeps after 15 minutes of inactivity and takes up to ~60 s to wake (surfaced by the header warm-up pill).
- **Free-tier concurrency & daily caps:** Default `MAX_LIVE_SESSIONS=1` due to Evon's 1-slot / 100K-token daily tier, Groq's 100 RPD / 8K TPM per model, and Gnani's 1 req/s cap. Neon's `daily_usage` ledger enforces caps and demo reserves cleanly.
- **One live interview at a time:** with a single live slot, a second visitor waits until the current interview ends (at most 12 minutes, and at most 60 live model calls per interview, 40 for the sample, counted across reconnects). The sample interview is limited to 3 per hour per IP and 20 per hour overall; new interviews from your own résumé to 5 per hour per IP and 30 per hour overall (IPv6 counted per /48). These hourly limits live in memory, so they reset whenever the free server restarts or sleeps. Only one uploaded résumé file is read at a time. A determined script with a few IP addresses can still keep the live slot or file upload busy (pasting text still works), use up the hourly limits for everyone, or spend a day's demo quota; once that is spent, the daily request ledger stops further model calls.
- **Transport trade-off:** One WebSocket over TCP can experience head-of-line stalls on lossy mobile links (mitigated with bounded silence-shedding queues and 60 ms adaptive playout buffering; WebRTC via LiveKit Cloud is the documented upgrade path).
- **Speakers vs headset:** Hands-free barge-in requires a headset; laptop speakers gate uplink audio during AI speech and use Space / Interrupt to avoid acoustic echo loops.
- **Scope of quote verification:** Code proves cited words exist verbatim in the stored ASR transcript without dropping a nearby negation — not that ASR was error-free or that a practice level equals a hiring decision.
- **Not built in v1:** Video/presence scoring, audio recording/replay, accounts/sync across devices, multi-language support (`en-IN` only), percentile benchmarks.

---

## Deploy runbook (phone / Codespace)

### Push path (single clean commit)

1. Package the repo as a clean zip — **exclude** `api/.venv/`, `web/node_modules/`, `web/.next/`, `api/.env`, `web/.env*`, and `api/scripts/spike/results/`.
2. Transfer the zip to phone → upload into a GitHub Codespace → make one commit with personal git identity → push to GitHub.

### Hosting order (Render Free Singapore + Vercel Hobby + Neon Singapore)

*Notes from `render.yaml`:* Render automatically uses `uv` when `uv.lock` is present in `rootDir: api`. Because `preDeployCommand` is paid-only on Render, `alembic upgrade head` runs inside `buildCommand` (`uv sync --frozen --no-dev && uv run --no-sync alembic upgrade head`), paired with `UV_NO_SYNC=1` and `PYTHON_VERSION=3.13.15`.

1. **Deploy API on Render (Blueprint from `render.yaml`):**
   - Connect the GitHub repo as a Blueprint.
   - Set env vars: `GNANI_API_KEY`, `GROQ_API_KEY`, `DATABASE_URL` (Neon pooled URL), optional `DATABASE_URL_UNPOOLED` (if blank, Alembic derives the direct host by dropping `-pooler`), and a placeholder `ALLOWED_ORIGINS` (e.g. `https://placeholder.vercel.app`).
   - `TICKET_SECRET` and `STATUS_TOKEN` auto-generate via `generateValue: true`.
2. **Verify API health:**
   - Check `GET https://<render-host>/healthz` → `200 {"status":"ok"}`.
   - Check `GET https://<render-host>/readyz` → `200 {"db":"ok","schema":"ok"}` (confirms Neon connectivity and Alembic head schema).
3. **Deploy Frontend on Vercel:**
   - Import the repo with **Root Directory** = `web`.
   - Set `NEXT_PUBLIC_API_URL=https://<render-host>` (no trailing slash) **before** the first build (`NEXT_PUBLIC_*` values are inlined at build time).
   - Deploy and copy the production domain (`https://<vercel-prod-domain>`).
4. **Lock CORS on Render:**
   - Update `ALLOWED_ORIGINS` on Render to `https://<vercel-prod-domain>` (exact origin, **no trailing slash**) and redeploy.
5. **Run the first hosted smoke pass:**
   - Test cold wake → sample or résumé setup → consent → live voice turn → Space/Interrupt → page reload & resume → report with verified quotes → History delete.
   - Verify `CF-Connecting-IP` arrives on Render ingress (over HTTPS and WSS) so per-IP rate limiting keys on real client IPs without trusting spoofable `X-Forwarded-For`.

---

## Privacy

- **Split consent:** Document-processing consent (unticked by default) gates upload before any model receives text; separate AI disclosure and recording consent gates microphone access and WebSocket attach.
- **No raw audio or files stored:** Audio streams through RAM only; PDF/DOCX binaries are discarded after extraction; contact details (email, phone, profile URLs) are redacted before planning; transcripts and keys are never logged.
- **Retention & deletion:** Text sessions, turns, and reports expire after 30 days (`sessions.expires_at`), disappear immediately from reads once expired, and are physically purged hourly under `pg_try_advisory_lock`. Candidates can delete a single session or all history in one click from `/history`.
- **Owner-scoped without login:** A 128-bit browser key in `localStorage["gyan.ownerKey"]` authenticates all reads/writes (only `sha256` stored server-side; `Cache-Control: no-store` on every owner-scoped response).

---

## Credits

Built as **Gyan** *(by gnani.ai)* using Gnani Realtime STT (Prisma v3.0), Gnani Realtime TTS (Timbre v3.0), and Gnani Evon v3.5, alongside Groq, Neon Postgres, Next.js, FastAPI, and Pydantic AI.

