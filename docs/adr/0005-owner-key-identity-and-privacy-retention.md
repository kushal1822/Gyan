---
status: accepted
date: 2026-12-18
---

# 0005. No-login owner-key identity, split consent, and 30-day text-only retention

Gyan avoids user accounts while keeping every session private to the browser that created it. On first visit, the browser generates a random 128-bit base64url key in `localStorage["gyan.ownerKey"]` (`web/src/lib/owner.ts`) and sends it via the `X-Owner-Key` header on REST calls and inside the first JSON `auth` frame on the WebSocket (`api/app/routes/ws.py`) — never in a URL or query string. The server stores only `sha256(owner_key)` in `sessions.owner_key_hash`, checks it on every read and write, and attaches `Cache-Control: no-store` to every owner-scoped response.

Privacy and retention are enforced by four concrete rules:
1. **Split consent:** An unticked data-processing checkbox gates résumé/JD submission before any model sees document text, explicitly naming Gnani and Groq (without claiming upstream zero-retention). A separate AI-interviewer disclosure and recording consent screen gates microphone capture and WebSocket attachment.
2. **No raw audio stored:** PCM frames stream through RAM only; neither the API host nor Neon persists audio recordings or uploaded PDF/DOCX binaries. Direct contact details (emails, phone numbers, profile URLs) are regex-redacted before planning (`api/app/interview/documents.py`), and transcripts/keys are never logged.
3. **30-day TTL with real purge:** Every session carries `expires_at = created_at + 30 days` (indexed). Expired rows are excluded on every read (`not_expired_clause`) and physically deleted hourly under `pg_try_advisory_lock` (`api/app/services/purge.py`).
4. **One-click deletion:** `DELETE /api/sessions/{id}` and `DELETE /api/history` cascade-delete sessions, turns, turn segments, reports, and events immediately (noting Neon's point-in-time restore window in user copy).

## Considered Options

- **Accounts / OAuth:** Unnecessary friction for a practice tool; increases PII stored.
- **Cross-site `HttpOnly` cookie via Vercel rewrite proxy:** Vercel and Render sit on different origins (breaking direct third-party cookies), and proxy timeout behaviour during Render Free's ~60 s cold wake was unverified.
- **Private restore URL (`/h/<key>`):** Rejected because placing a bearer key in a URL risks leakage via browser history, screenshots, and logs.

## Consequences

- Clearing browser storage or switching devices starts a fresh history with no cross-device recovery in v1.
- Storing the bearer key in `localStorage` raises the importance of XSS hygiene: Gyan loads no third-party scripts and renders all model output as plain text (never `dangerouslySetInnerHTML` for untrusted content).
- Dropping separate HMAC WS tickets in favour of first-frame `owner_key` auth + Postgres epoch CAS simplified the handshake while keeping credentials out of URLs and server logs.
