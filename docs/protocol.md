# Gyan wire protocol (FROZEN — change only through the main session)

Mirrors: `api/app/core/protocol.py` (Python) and `web/src/lib/protocol.ts` (TypeScript). If this file and code disagree, this file wins.

## Identity (no login)
- The browser creates a random 128-bit owner key once (`crypto.getRandomValues`, base64url) and keeps it in `localStorage["gyan.ownerKey"]`.
- Every owner-scoped REST call sends `X-Owner-Key: <key>`. The server stores only `sha256(key)` hex in `sessions.owner_key_hash`; every read/write checks it. A session id alone opens nothing.
- All owner-scoped responses carry `Cache-Control: no-store`.

## REST (base `NEXT_PUBLIC_API_URL`, JSON unless noted)
- `GET /healthz` → `{"status":"ok"}` always 200 (liveness, used by the landing-page warm-up). `GET /readyz` → 200 `{"db":"ok","schema":"ok"}` or 503.
- `POST /api/sessions` (multipart): `resume_file` (PDF/DOCX ≤3 MB, ≤10 pages) **or** `resume_text`; `jd_text`; `prefs` (JSON: `{"duration_min":3|5|8|10,"focus":[str]}`); `data_consent` = `"v1"` (required; the upload-form checkbox). → 201 `{"id","status":"draft","trimmed":{"resume":bool,"jd":bool}}`. Planning runs in the background.
- `POST /api/sessions/sample` → 201 `{"id","status":"planned"}` (bundled sample persona + pre-built plan; no planner call).
- `GET /api/sessions/{id}` → `{"id","status","role_title","prefs","plan_preview":{"topics":[{"name","why"}],"requirements":[{"text","priority"}]},"recording_consent":bool,"error":str|null,"limits":{"duration_min"}}`.
- `POST /api/sessions/{id}/consent` `{"notice_version":"v1","echo_mode":"headset"|"speakers"}` → 204 (recording consent, after the AI disclosure).
- `POST /api/sessions/{id}/end` → 202. `GET /api/sessions/{id}/report` → `{"status":"pending"|"running"|"ready"|"failed","report":Report|null,"error":str|null}`; a GET on an expired lease restarts the job. `POST /api/sessions/{id}/report/retry` → 202 (re-runs only a `failed` or quota-parked report; 409 `not_ended` before the interview ends).
- `GET /api/sessions/{id}/transcript` → `{"turns":[TurnView]}`.
- `GET /api/history` → `{"sessions":[{"id","role_title","created_at","duration_s","status","headline"|null}]}`. `DELETE /api/sessions/{id}` → 204. `DELETE /api/history` → 204.
- `GET /api/stats/latency` → `{"env":"prod"|"local","n","p50_ms","p90_ms","max_ms","updated_at"}` (aggregates only).
- Errors: `{"error":{"code":"...","message":"user-facing text"}}`. Codes: `not_found`, `forbidden`, `invalid_file`, `scanned_pdf`, `too_large`, `consent_required`, `capacity`, `daily_budget`, `rate_limited`, `planning_failed`, `not_ended`.

## WebSocket `GET {wss base}/ws/interview/{session_id}`
- `wss` base = `NEXT_PUBLIC_API_URL` with http→ws. No credentials in the URL. Server checks `Origin` ∈ ALLOWED_ORIGINS. Per-message deflate is off on both hops.

### Client → server, JSON text frames (`t` = type)
- `{"t":"auth","owner_key":"...","mode":"start"|"resume","echo_mode":"headset"|"speakers"}`: must be the FIRST frame, within 3 s, else close 4401. The server checks owner, recording consent, status ∈ {consented, live, paused}, capacity, then bumps `connection_epoch` (any older socket for this session is closed with 4001).
- `{"t":"vad","speaking":true|false,"at_ms":n}`: local energy-VAD edges (client `performance.now()`).
- `{"t":"playback","gen":n,"event":"started"|"done","played_ms":n}`: first audible sample / buffer drained for generation `gen`.
- `{"t":"interrupt","gen":n,"played_ms":n}`: Interrupt button / Space while the AI speaks.
- `{"t":"done_speaking"}`: Done button / Space while listening; the server drains the uplink, sends Gnani `commit`, and closes the turn when the matching transcript arrives (timeout 2.5 s).
- `{"t":"text_answer","text":"..."}`: typed fallback answer (≤2,000 chars).
- `{"t":"end"}`: candidate ends the interview.
- `{"t":"client_metrics","seq":n,"ear_to_ear_ms":n|null,"stop_ms":n|null}`: single-clock measurements per interviewer turn.
- `{"t":"ping","at_ms":n}` → `{"t":"pong","at_ms":n,"server_ms":n}`.

### Client → server, binary frames
- Exactly **1,024 bytes**: 512 samples of PCM16 LE mono at **16,000 Hz** = 32 ms. Sent continuously from `start` to the end (silence included). In `speakers` mode, the client sends zero-filled frames while AI audio is playing (cadence kept; mic gated).

### Server → client, JSON text frames
- `{"t":"ready","session_id","epoch","resumed":bool}`.
- `{"t":"state","state":"greeting"|"listening"|"user_speaking"|"thinking"|"speaking"|"paused"|"ending","clock_s":n,"limit_s":n,"topic":{"index":n,"total":n,"name":str}|null}`.
- `{"t":"caption","role":"interviewer"|"candidate","seq":n,"text":str,"final":bool}`: interviewer captions carry the full turn text (`final:false` while streaming, `true` when committed with spoken text); candidate captions arrive per Gnani segment and are re-sent with the merged turn text.
- `{"t":"flush","gen":n}`: discard any queued audio of generation ≤ `gen`.
- `{"t":"turn_saved","seq":n}`.
- `{"t":"notice","code":str,"message":str}`. Codes: `not_saved_yet`, `degraded_llm`, `typed_mode`, `capacity`, `headphones_recommended`, `stt_reconnecting`, `time_warning`, `input_blocked`.
- `{"t":"turn_metrics","seq":n,"spans":{"eos_to_transcript_ms","llm_first_token_ms","llm_first_clause_ms","tts_first_audio_ms","server_total_ms","provider"}}`.
- `{"t":"ended","reason":"completed"|"candidate_ended"|"time_limit"|"error","report_path":"/s/{id}/report"}`.
- `{"t":"pong",...}`.

### Server → client, binary frames
- 8-byte header `[gen: uint32 LE][seq: uint32 LE]` followed by PCM16 LE mono at **24,000 Hz**. `gen` increases by one for every interviewer utterance; `seq` counts chunks within a generation from 0. The client drops any chunk whose `gen` was flushed.

### Close codes
- 4001 superseded by a newer connection · 4401 auth failed / no consent · 4404 session not found · 4409 session not live/resumable · 4429 capacity or daily budget · 1011 server error.

## Turn semantics (server-owned)
- A Gnani segment is not a turn. Segments append to the open candidate turn; the turn closes by the end-of-turn rule (question kind + progress gate, dangling-word hold, Done/Space).
- Interviewer turns store `text` (generated) and `spoken_text` (what was actually played, from `played_ms`); only `spoken_text` returns to LLM context.
- Every interviewer utterance has a new `gen`. Barge-in/interrupt → server sends `flush{gen}`, cancels LLM/TTS for that gen, marks the turn `interrupted`.
- Persist before speak: the accepted answer and the cursor are written (epoch-fenced) before the next question counts as delivered.
