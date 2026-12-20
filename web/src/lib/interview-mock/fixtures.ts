import type {
  HistoryItem,
  LatencyStats,
  SessionDetail,
  TurnView,
} from "@/lib/api";
import type { Report } from "@/lib/protocol";

export const SAMPLE_SESSION_DETAIL: SessionDetail = {
  id: "sample-backend-01",
  status: "planned",
  role_title: "Senior Backend Engineer — Payments Infrastructure",
  prefs: {
    duration_min: 8,
    focus: ["Distributed systems", "Database performance", "Incident response"],
  },
  plan_preview: {
    topics: [
      {
        name: "Distributed rate limiting",
        why: "Your résumé mentions migrating API throttling from per-node memory to Redis; the JD lists multi-region traffic protection as a must-have.",
      },
      {
        name: "PostgreSQL lock & query tuning",
        why: "The role owns high-write ledger tables, and your ledger settlement project is the closest proof of hands-on Postgres debugging.",
      },
      {
        name: "Incident response & postmortems",
        why: "The JD asks for on-call ownership of Sev-1 outages with measurable prevention follow-through.",
      },
      {
        name: "Idempotent webhook processing",
        why: "Payment webhooks retry out of order; we’ll test how you guarantee at-most-once state transitions.",
      },
    ],
    requirements: [
      {
        text: "Design and operate distributed rate limiting under burst traffic",
        priority: "must",
      },
      {
        text: "Diagnose and resolve PostgreSQL lock contention and slow queries",
        priority: "must",
      },
      {
        text: "Lead incident response and turn postmortems into durable fixes",
        priority: "must",
      },
      {
        text: "Build idempotent event and webhook consumers for payment flows",
        priority: "must",
      },
      {
        text: "Architect active-active multi-region failover",
        priority: "nice",
      },
      {
        text: "Drive backward-compatible API deprecations across partner teams",
        priority: "nice",
      },
    ],
  },
  recording_consent: false,
  error: null,
  limits: {
    duration_min: 8,
  },
};

export const FIXTURE_TRANSCRIPT: TurnView[] = [
  {
    seq: 1,
    role: "interviewer",
    text: "Hello, I’m Gyan, an AI interviewer. Today we’ll spend about eight minutes on the Senior Backend Engineer role. Starting with your Redis rate limiter migration — what broke under burst traffic before you moved off per-node memory?",
    spoken_text:
      "Hello, I’m Gyan, an AI interviewer. Today we’ll spend about eight minutes on the Senior Backend Engineer role. Starting with your Redis rate limiter migration — what broke under burst traffic before you moved off per-node memory?",
    interrupted: false,
  },
  {
    seq: 2,
    role: "candidate",
    text: "Before the migration, each API pod kept its own token bucket in memory, so when we scaled from four to twelve pods during festival sales, abusive clients got three times the limit. I replaced it with a sliding-window counter in Redis using a single Lua script so check-and-increment stayed atomic, and I added a local fail-open circuit breaker if Redis p99 crossed twenty milliseconds. That dropped 429 false positives to under zero point one percent while blocking ninety-eight percent of scrape spikes.",
  },
  {
    seq: 3,
    role: "interviewer",
    text: "Helpful detail on the fail-open trade-off. Moving to your Postgres settlement ledger — walk me through the hardest lock contention issue you diagnosed yourself.",
    spoken_text:
      "Helpful detail on the fail-open trade-off. Moving to your Postgres settlement ledger — walk me through the hardest lock contention issue you diagnosed yourself.",
    interrupted: false,
  },
  {
    seq: 4,
    role: "candidate",
    text: "Our payout worker held an open transaction on merchant_balances while waiting on an outbound webhook HTTP call. I queried pg_stat_activity and pg_locks to trace the blocking PIDs, split the flow into a short ledger reservation followed by an outbox worker row, and added a composite partial index on pending payouts. Checkout p95 latency fell from 840 milliseconds to 190 milliseconds and deadlocks went to zero.",
  },
  {
    seq: 5,
    role: "interviewer",
    text: "Clear mechanism and numbers. Next, tell me about a Sev-1 outage you led and what changed afterwards so it could not repeat.",
    spoken_text:
      "Clear mechanism and numbers. Next, tell me about a Sev-1 outage you led and what changed afterwards so it could not repeat.",
    interrupted: false,
  },
  {
    seq: 6,
    role: "candidate",
    text: "Last quarter a bad config push caused payment retries to pile up during peak traffic. I jumped on the bridge, rolled back the flag within twelve minutes, and wrote the postmortem doc afterwards. The team agreed to be more careful with deploys.",
  },
  {
    seq: 7,
    role: "interviewer",
    text: "You rolled back quickly, though I didn’t catch a concrete engineering safeguard that prevents the same bad config from shipping again. Before we wrap, how did you make your payment webhook consumer idempotent when partners retry out of order?",
    spoken_text:
      "You rolled back quickly, though I didn’t catch a concrete engineering safeguard that prevents the same bad config from shipping again. Before we wrap, how did you make your payment webhook consumer idempotent when partners retry out of order?",
    interrupted: true,
  },
  {
    seq: 8,
    role: "candidate",
    text: "Every incoming webhook carries a provider event ID and a monotonic state rank. I enforced a unique constraint on provider_event_id in Postgres and guarded transitions with a WHERE status_rank < excluded_rank clause so late older events become no-ops instead of reverting settled payouts.",
  },
  {
    seq: 9,
    role: "interviewer",
    text: "Last quick one — have you had to deprecate a partner-facing API version without breaking live merchants?",
    spoken_text:
      "Last quick one — have you had to deprecate a partner-facing API version without breaking live merchants?",
    interrupted: false,
  },
  {
    seq: 10,
    role: "candidate",
    text: "We mostly just emailed partners when fields changed and kept the old endpoint around until traffic dropped.",
  },
];

export const FIXTURE_REPORT: Report = {
  headline: {
    demonstrated: 3,
    partial: 1,
    not_demonstrated: 1,
    not_assessed: 1,
    total: 6,
  },
  requirements: [
    {
      req_id: "req-1",
      text: "Design and operate distributed rate limiting under burst traffic",
      priority: "must",
      status: "demonstrated",
      level: 3,
      checks: [
        {
          name: "own_actions",
          met: true,
          evidence: [
            {
              turn_seq: 2,
              text: "I replaced it with a sliding-window counter in Redis using a single Lua script",
              start: 168,
              end: 247,
            },
          ],
        },
        {
          name: "mechanism",
          met: true,
          evidence: [
            {
              turn_seq: 2,
              text: "using a single Lua script so check-and-increment stayed atomic",
              start: 222,
              end: 284,
            },
          ],
        },
        {
          name: "result",
          met: true,
          evidence: [
            {
              turn_seq: 2,
              text: "dropped 429 false positives to under zero point one percent while blocking ninety-eight percent of scrape spikes",
              start: 373,
              end: 485,
            },
          ],
        },
        {
          name: "judgement",
          met: true,
          evidence: [
            {
              turn_seq: 2,
              text: "added a local fail-open circuit breaker if Redis p99 crossed twenty milliseconds",
              start: 288,
              end: 368,
            },
          ],
        },
      ],
      strength_note:
        "Named the exact atomicity mechanism (Redis Lua sliding window), measured impact, and articulated the fail-open availability trade-off.",
      gap_note: null,
      stronger_answer_outline: null,
      drill: null,
    },
    {
      req_id: "req-2",
      text: "Diagnose and resolve PostgreSQL lock contention and slow queries",
      priority: "must",
      status: "demonstrated",
      level: 3,
      checks: [
        {
          name: "own_actions",
          met: true,
          evidence: [
            {
              turn_seq: 4,
              text: "I queried pg_stat_activity and pg_locks to trace the blocking PIDs",
              start: 112,
              end: 178,
            },
          ],
        },
        {
          name: "mechanism",
          met: true,
          evidence: [
            {
              turn_seq: 4,
              text: "split the flow into a short ledger reservation followed by an outbox worker row",
              start: 180,
              end: 259,
            },
          ],
        },
        {
          name: "result",
          met: true,
          evidence: [
            {
              turn_seq: 4,
              text: "Checkout p95 latency fell from 840 milliseconds to 190 milliseconds and deadlocks went to zero",
              start: 317,
              end: 411,
            },
          ],
        },
        {
          name: "judgement",
          met: true,
          evidence: [
            {
              turn_seq: 4,
              text: "held an open transaction on merchant_balances while waiting on an outbound webhook HTTP call",
              start: 18,
              end: 110,
            },
          ],
        },
      ],
      strength_note:
        "Walked cleanly from diagnostic views (pg_stat_activity, pg_locks) to an outbox architecture with before/after p95 numbers.",
      gap_note: null,
      stronger_answer_outline: null,
      drill: null,
    },
    {
      req_id: "req-3",
      text: "Lead incident response and turn postmortems into durable fixes",
      priority: "must",
      status: "partial",
      level: 2,
      checks: [
        {
          name: "own_actions",
          met: true,
          evidence: [
            {
              turn_seq: 6,
              text: "I jumped on the bridge, rolled back the flag within twelve minutes",
              start: 91,
              end: 157,
            },
          ],
        },
        {
          name: "mechanism",
          met: false,
          evidence: [],
        },
        {
          name: "result",
          met: true,
          evidence: [
            {
              turn_seq: 6,
              text: "rolled back the flag within twelve minutes",
              start: 115,
              end: 157,
            },
          ],
        },
        {
          name: "judgement",
          met: false,
          evidence: [],
        },
      ],
      strength_note: "Showed decisive mitigation speed during the outage.",
      gap_note:
        "Ended with a behavioural promise (“be more careful with deploys”) instead of a concrete systemic guardrail.",
      stronger_answer_outline:
        "State: (1) root cause of the bad config [schema/bounds issue], (2) automated prevention you shipped [CI schema check / canary auto-rollback on error-rate threshold], (3) verification metric [zero repeat config incidents over N deploys].",
      drill:
        "Take 2 minutes aloud: retell that outage in 4 sentences, spending half your time on the exact automated check or canary gate that now blocks bad configs before 100% traffic.",
    },
    {
      req_id: "req-4",
      text: "Build idempotent event and webhook consumers for payment flows",
      priority: "must",
      status: "demonstrated",
      level: 3,
      checks: [
        {
          name: "own_actions",
          met: true,
          evidence: [
            {
              turn_seq: 8,
              text: "I enforced a unique constraint on provider_event_id in Postgres",
              start: 77,
              end: 140,
            },
          ],
        },
        {
          name: "mechanism",
          met: true,
          evidence: [
            {
              turn_seq: 8,
              text: "guarded transitions with a WHERE status_rank < excluded_rank clause",
              start: 145,
              end: 212,
            },
          ],
        },
        {
          name: "result",
          met: true,
          evidence: [
            {
              turn_seq: 8,
              text: "late older events become no-ops instead of reverting settled payouts",
              start: 216,
              end: 284,
            },
          ],
        },
        {
          name: "judgement",
          met: false,
          evidence: [],
        },
      ],
      strength_note:
        "Combined unique event keys with monotonic state-rank guards to defeat out-of-order replays at the database layer.",
      gap_note: null,
      stronger_answer_outline: null,
      drill: null,
    },
    {
      req_id: "req-5",
      text: "Architect active-active multi-region failover",
      priority: "nice",
      status: "not_assessed",
      level: null,
      checks: [
        { name: "own_actions", met: false, evidence: [] },
        { name: "mechanism", met: false, evidence: [] },
        { name: "result", met: false, evidence: [] },
        { name: "judgement", met: false, evidence: [] },
      ],
      strength_note: null,
      gap_note:
        "Time ran out before multi-region failover was asked; forced to Not assessed by the coverage guard.",
      stronger_answer_outline: null,
      drill: null,
    },
    {
      req_id: "req-6",
      text: "Drive backward-compatible API deprecations across partner teams",
      priority: "nice",
      status: "not_demonstrated",
      level: 1,
      checks: [
        { name: "own_actions", met: false, evidence: [] },
        { name: "mechanism", met: false, evidence: [] },
        { name: "result", met: false, evidence: [] },
        { name: "judgement", met: false, evidence: [] },
      ],
      strength_note: null,
      gap_note:
        "Answer relied on ad-hoc emails without version headers, telemetry tracking per partner, or sunset milestones.",
      stronger_answer_outline:
        "Cover: (1) expand-and-contract schema migration [add new field, dual-write], (2) per-partner usage dashboard + Sunset/Deprecation HTTP headers, (3) concrete migration cutover date and fallback plan.",
      drill:
        "Take 2 minutes aloud: explain how you would retire a v1 webhook payload used by 40 live merchants without dropping a single payout event.",
    },
  ],
  strengths: [
    {
      req_id: "req-2",
      note: "Isolated Postgres lock contention using pg_stat_activity and pg_locks, then decoupled webhook HTTP calls via an outbox pattern.",
      quote: {
        turn_seq: 4,
        text: "Checkout p95 latency fell from 840 milliseconds to 190 milliseconds and deadlocks went to zero",
        start: 317,
        end: 411,
      },
    },
    {
      req_id: "req-1",
      note: "Explained both atomic Redis Lua execution and the fail-open circuit-breaker boundary under latency degradation.",
      quote: {
        turn_seq: 2,
        text: "added a local fail-open circuit breaker if Redis p99 crossed twenty milliseconds",
        start: 288,
        end: 368,
      },
    },
    {
      req_id: "req-4",
      note: "Handled out-of-order webhook retries in SQL with monotonic status ranks rather than fragile application locks.",
      quote: {
        turn_seq: 8,
        text: "guarded transitions with a WHERE status_rank < excluded_rank clause",
        start: 145,
        end: 212,
      },
    },
  ],
  gaps: [
    {
      req_id: "req-3",
      said: {
        turn_seq: 6,
        text: "The team agreed to be more careful with deploys.",
        start: 196,
        end: 244,
      },
      missing_check: "mechanism",
      outline:
        "Name the exact automated guardrail shipped after the postmortem: [config schema validator / canary error-rate auto-rollback], who owned it, and how you confirmed it blocks regressions.",
      drill:
        "Retell the Sev-1 outage in 2 minutes: 30s on mitigation, 90s on the exact code or CI guardrail that eliminated the failure class.",
    },
    {
      req_id: "req-6",
      said: {
        turn_seq: 10,
        text: "We mostly just emailed partners when fields changed and kept the old endpoint around until traffic dropped.",
        start: 0,
        end: 107,
      },
      missing_check: "own_actions",
      outline:
        "Walk through an expand-and-contract rollout: [versioned header or dual-write field], per-client call telemetry to track stragglers, deprecation headers, and staged cutover.",
      drill:
        "In 2 minutes aloud, pitch a 60-day deprecation plan for a breaking payout API field with clear telemetry gates.",
    },
  ],
  delivery: {
    words_per_minute: 142,
    talk_ratio: 0.64,
    avg_response_delay_s: 1.4,
    longest_answer_s: 48,
    answers: 5,
    interruptions: 1,
  },
  latency: {
    p50_ms: 1180,
    p90_ms: 1640,
    n: 5,
  },
  verified_ratio: 1.0,
  model: "openai/gpt-oss-120b",
  prompt_version: "assessor-v1",
  notes: [
    "Every quoted span above was verified in code against the exact stored candidate transcript with a negation guard. Code confirms the words were transcribed; it does not prove speech-recognition accuracy.",
    "Practice levels (1–4) are practice judgements computed from the four binary checks, not hiring scores or objective ratings.",
    "1 of 6 job requirements was not reached before the time limit and is reported as Not assessed rather than penalised.",
  ],
};

export const FIXTURE_HISTORY: HistoryItem[] = [
  {
    id: "mock-ready",
    role_title: "Senior Backend Engineer — Payments Infrastructure",
    created_at: "2026-12-18T14:20:00Z",
    duration_s: 462,
    status: "ready",
    headline: FIXTURE_REPORT.headline,
  },
  {
    id: "mock-paused",
    role_title: "Staff Platform Engineer — Real-Time Voice",
    created_at: "2026-12-18T11:05:00Z",
    duration_s: 215,
    status: "paused",
    headline: null,
  },
  {
    id: "mock-planned",
    role_title: "Backend Engineer — Checkout & Ledger",
    created_at: "2026-12-17T18:40:00Z",
    duration_s: null,
    status: "planned",
    headline: null,
  },
];

export const FIXTURE_LATENCY_STATS: LatencyStats = {
  env: "local",
  n: 24,
  p50_ms: 1210,
  p90_ms: 1780,
  max_ms: 2240,
  updated_at: "2026-12-18T15:30:00Z",
};
