---
status: accepted
date: 2026-12-18
---

# 0002. LLM routing: sequential live failover without hedging, separate offline chains

Gyan splits LLM traffic into three env-configurable OpenAI-compatible chains (`api/app/config.py`) backed by a persistent daily quota ledger in Neon Postgres (`daily_usage`, IST day):

- **Live interviewer (`LLM_LIVE_ORDER`):** `groq-qwen` (`qwen/qwen3.8-27b`, reasoning `none`) → `evon` (`evon-v3.5`, reasoning `none`) → `groq-gpt-oss-20b` (reasoning `low`). Failover is strictly **sequential, at most once per turn, and only before the first yielded token** (`LLM_FIRST_TOKEN_DEADLINE_MS=1500`). HTTP clients run with `max_retries=0` so `LiveLlmRouter` (`api/app/providers/llm_router.py`) owns failover decisions.
- **Offline planner (`LLM_PLANNER_ORDER`):** `groq-gpt-oss-20b` → `groq-gpt-oss-120b` via Pydantic AI strict JSON schema.
- **Offline assessor (`LLM_OFFLINE_ORDER`):** `groq-gpt-oss-120b` → `groq-gpt-oss-20b` via Pydantic AI with `output_validator` + `ModelRetry` and a 5,800-token request budget to stay inside Groq's 8,000 TPM cap.

The 18 Dec spike drove two explicit changes from the initial plan:
1. **Qwen before Evon live:** `qwen/qwen3.8-27b` measured p50 315 ms / p90 435 ms to first speakable clause (TTFT p50 284 ms, 29/30 ok) versus Evon's p50 447 ms / p90 691 ms (TTFT p50 388 ms, 10/10 ok). Evon's free tier also permits only 1 concurrent request and 100K tokens/day, so putting Qwen first keeps Evon visibly active in the failover chain without contending on its single slot (`Semaphore(1)` + `EVON_COOLDOWN_MS=1500` after a cancelled stream).
2. **20B-first for planning:** During 18 Dec testing, `openai/gpt-oss-120b` rejected the strict `PlanDraft` schema (`json_validate_failed`), whereas `openai/gpt-oss-20b` passed consistently. `gpt-oss-120b` remains primary for post-interview assessment, where its deeper reasoning helps evidence extraction.

## Considered Options

- **Delayed hedging (fire provider #2 after 500–600 ms):** Rejected because free-tier quotas (Groq 100 RPD/model, Evon 100K TPD and 1 in-flight slot) are the binding resource. Speculatively calling a second provider doubles request burn and locks Evon's single slot into cooldown when cancelled.
- **Failover after `400 content_filter` or `503 guardrail_unavailable`:** Rejected. `content_filter` plays a fixed safe redirect and drops the blocked turn from LLM history; `503 guardrail_unavailable` retries once on the same provider and never forwards unscreened text to an unfiltered model.
- **Live tool calls (`next_topic`) or structured JSON live turns:** Rejected because tool round trips add ~0.9–1.1 s per transition and Groq structured outputs do not stream. Live turns stream plain text with a stripped leading control tag (`[PROBE:x]`, `[NEXT]`, `[WRAP]`).

## Consequences

- No two providers are ever spliced mid-utterance.
- If all live providers are exhausted or miss the first-token deadline, the conductor speaks the topic's pre-planned fallback question and logs `degraded_llm`; if offline assessment hits quota, the report stays `pending` with a Retry button.
- Dev/eval traffic respects `demo_reserve_*` thresholds so test runs cannot drain grader capacity.
