"use client";

import * as React from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { createSampleSession, ApiError, type SessionDuration } from "@/lib/api";
import { WarmupPill } from "@/components/warmup-pill";
import { ThemeToggle } from "@/components/theme-toggle";
import { ArrowRight, Check, Menu, X } from "lucide-react";

type DemoAnswerMode = "vague" | "concrete";

interface DemoTurn {
  candidateText: string;
  highlightSpan: string | null;
  interviewerResponse: string;
  decisionLabel: string;
  checks: { name: string; met: boolean }[];
  statusLabel: string;
  statusTone: "partial" | "demonstrated";
}

const HERO_DEMO_TURNS: Record<DemoAnswerMode, DemoTurn> = {
  vague: {
    candidateText:
      "We improved checkout API latency across the team by optimising database queries last quarter.",
    highlightSpan: null,
    interviewerResponse:
      "Which exact bottleneck did you isolate yourself, and how did you verify the drop under load?",
    decisionLabel: "Probing deeper · Own actions & mechanism",
    checks: [
      { name: "Own actions", met: false },
      { name: "Mechanism", met: false },
      { name: "Result", met: false },
      { name: "Judgement", met: false },
    ],
    statusLabel: "Follow-up needed",
    statusTone: "partial",
  },
  concrete: {
    candidateText:
      "I traced lock waits in pg_stat_activity, moved webhook calls onto an outbox worker, and cut p95 latency from 840 ms to 190 ms.",
    highlightSpan: "cut p95 latency from 840 ms to 190 ms",
    interviewerResponse:
      "Clear outbox trade-off and numbers. Next, let’s test how you kept webhook retries idempotent.",
    decisionLabel: "Requirement evidenced · Moving to next topic",
    checks: [
      { name: "Own actions", met: true },
      { name: "Mechanism", met: true },
      { name: "Result", met: true },
      { name: "Judgement", met: true },
    ],
    statusLabel: "Demonstrated",
    statusTone: "demonstrated",
  },
};

interface StageSpec {
  id: string;
  shortName: string;
  clause: string;
  detail: string;
}

const THREE_STAGES: StageSpec[] = [
  {
    id: "setup",
    shortName: "Share your role",
    clause: "Bring your résumé and job description",
    detail:
      "Upload a PDF or DOCX (up to 3 MB) or paste text, pick a 3 to 10 minute session, and review the plain data notice before anything reaches a model.",
  },
  {
    id: "speak",
    shortName: "Talk it through",
    clause: "Speak aloud and interrupt naturally",
    detail:
      "Gyan names your real projects, follows up when an answer stays vague, and keeps live captions on screen. Press Space to finish a turn or interrupt mid-sentence.",
  },
  {
    id: "verify",
    shortName: "Verify your fit",
    clause: "Read quote-backed evidence, not a score",
    detail:
      "Every requirement is checked against four concrete criteria with exact spans labelled “as transcribed”. Unasked requirements stay honestly marked Not assessed.",
  },
];

interface BoardRequirement {
  id: string;
  name: string;
  priority: "Must" | "Nice";
  checksText: string;
  levelText: string;
  status: "Demonstrated" | "Partial" | "Not demonstrated" | "Not assessed";
  quote: string | null;
  turnSeq: number | null;
  summary: string;
  outline: string | null;
  drill: string | null;
}

const BOARD_ROWS: BoardRequirement[] = [
  {
    id: "rate-limit",
    name: "Distributed rate limiting",
    priority: "Must",
    checksText: "4 / 4",
    levelText: "Level 3",
    status: "Demonstrated",
    quote:
      "I replaced it with a sliding-window counter in Redis using a single Lua script so check-and-increment stayed atomic",
    turnSeq: 2,
    summary:
      "Explained atomic Redis Lua execution, fail-open circuit breaker at 20 ms p99, and measured 429 reduction.",
    outline: null,
    drill: null,
  },
  {
    id: "pg-tuning",
    name: "PostgreSQL lock & query tuning",
    priority: "Must",
    checksText: "4 / 4",
    levelText: "Level 3",
    status: "Demonstrated",
    quote:
      "Checkout p95 latency fell from 840 milliseconds to 190 milliseconds and deadlocks went to zero",
    turnSeq: 4,
    summary:
      "Traced blocking PIDs via pg_stat_activity and decoupled outbound webhook calls with an outbox table.",
    outline: null,
    drill: null,
  },
  {
    id: "incidents",
    name: "Incident response & postmortems",
    priority: "Must",
    checksText: "2 / 4",
    levelText: "Level 2",
    status: "Partial",
    quote: "The team agreed to be more careful with deploys.",
    turnSeq: 6,
    summary:
      "Mitigated fast (12-minute rollback), but lacked an automated engineering guardrail to stop repeat bad configs.",
    outline:
      "Name the automated check shipped after the outage, such as config schema validation or canary error-rate auto-rollback, and how many deploys ran clean after.",
    drill:
      "2-minute drill: retell the Sev-1 outage spending 30s on mitigation and 90s on the code-level guardrail that eliminated the failure class.",
  },
  {
    id: "webhooks",
    name: "Idempotent webhook processing",
    priority: "Must",
    checksText: "3 / 4",
    levelText: "Level 3",
    status: "Demonstrated",
    quote:
      "guarded transitions with a WHERE status_rank < excluded_rank clause so late older events become no-ops",
    turnSeq: 8,
    summary:
      "Enforced unique provider event IDs plus monotonic SQL state ranks to neutralize out-of-order partner retries.",
    outline: null,
    drill: null,
  },
  {
    id: "failover",
    name: "Multi-region active-active failover",
    priority: "Nice",
    checksText: "—",
    levelText: "—",
    status: "Not assessed",
    quote: null,
    turnSeq: null,
    summary:
      "Session ended before this topic was asked. The coverage guard forces Not assessed rather than lowering your judgement.",
    outline: null,
    drill: null,
  },
  {
    id: "deprecations",
    name: "Partner API deprecation rollout",
    priority: "Nice",
    checksText: "0 / 4",
    levelText: "Level 1",
    status: "Not demonstrated",
    quote:
      "We mostly just emailed partners when fields changed and kept the old endpoint around until traffic dropped.",
    turnSeq: 10,
    summary:
      "Missing version headers, per-partner call telemetry, and a bounded sunset timeline.",
    outline:
      "Walk through expand-and-contract fields, Sunset HTTP headers, per-merchant traffic tracking, and a cutover fallback.",
    drill:
      "2-minute drill: pitch a 60-day deprecation schedule for a breaking payout field used by 40 live merchants.",
  },
];

function statusStyles(status: BoardRequirement["status"]): React.CSSProperties {
  if (status === "Demonstrated") {
    return {
      backgroundColor: "var(--status-demo-bg)",
      color: "var(--status-demo-fg)",
    };
  }
  if (status === "Partial") {
    return {
      backgroundColor: "var(--status-partial-bg)",
      color: "var(--status-partial-fg)",
    };
  }
  if (status === "Not demonstrated") {
    return {
      backgroundColor: "var(--status-miss-bg)",
      color: "var(--status-miss-fg)",
    };
  }
  return {
    backgroundColor: "var(--status-na-bg)",
    color: "var(--status-na-fg)",
  };
}

export function LandingPage() {
  const router = useRouter();
  const [answerMode, setAnswerMode] = React.useState<DemoAnswerMode>("vague");
  const [stageIndex, setStageIndex] = React.useState<number>(1);
  const [openRowId, setOpenRowId] = React.useState<string>("incidents");
  const [ctaDuration, setCtaDuration] = React.useState<SessionDuration>(8);
  const [sampleLoading, setSampleLoading] = React.useState(false);
  const [sampleError, setSampleError] = React.useState<string | null>(null);
  const [mobileMenuOpen, setMobileMenuOpen] = React.useState(false);

  const activeTurn = HERO_DEMO_TURNS[answerMode];
  const activeStage = THREE_STAGES[stageIndex];

  async function handleStartSample() {
    if (sampleLoading) return;
    setSampleLoading(true);
    setSampleError(null);
    try {
      const created = await createSampleSession();
      router.push(`/s/${encodeURIComponent(created.id)}`);
    } catch (err) {
      if (err instanceof ApiError) {
        setSampleError(err.message);
      } else {
        setSampleError(
          "Could not start the sample interview. The voice server may still be waking up."
        );
      }
      setSampleLoading(false);
    }
  }

  function renderCandidateText(turn: DemoTurn) {
    if (!turn.highlightSpan) return turn.candidateText;
    const idx = turn.candidateText.indexOf(turn.highlightSpan);
    if (idx < 0) return turn.candidateText;
    const before = turn.candidateText.slice(0, idx);
    const match = turn.candidateText.slice(idx, idx + turn.highlightSpan.length);
    const after = turn.candidateText.slice(idx + turn.highlightSpan.length);
    return (
      <>
        {before}
        <mark
          className="rounded-[2px] px-1 py-0.5 font-medium"
          style={{
            backgroundColor: "var(--brand-accent)",
            color: "var(--brand-accent-ink)",
          }}
        >
          {match}
        </mark>
        {after}
      </>
    );
  }

  return (
    <div className="min-h-dvh flex flex-col bg-[var(--bg)] text-[var(--ink)]">
      {/* Palette signature: thick solid safety-orange top bar (6px) */}
      <div
        aria-hidden="true"
        className="h-[6px] w-full bg-[var(--brand-accent)] shrink-0"
      />

      {/* Plain navigation bar on shared outer margins — no glass, no hairlines */}
      <header className="w-full px-[var(--page-margin)] pt-5 pb-4">
        <div className="mx-auto max-w-[1680px] flex items-center justify-between gap-4">
          <div className="flex items-center gap-8">
            <Link
              href="/"
              className="text-[20px] font-semibold tracking-[-0.03em] text-[var(--ink)] hover:opacity-80 transition-opacity"
            >
              Gyan
            </Link>
            <nav
              aria-label="Primary"
              className="hidden md:flex items-center gap-7 text-[15px] text-[var(--muted-ink)]"
            >
              <a
                href="#how-it-works"
                className="hover:text-[var(--ink)] transition-colors duration-[180ms]"
              >
                Process
              </a>
              <a
                href="#evidence-board"
                className="hover:text-[var(--ink)] transition-colors duration-[180ms]"
              >
                Feedback
              </a>
              <Link
                href="/history"
                className="hover:text-[var(--ink)] transition-colors duration-[180ms]"
              >
                History
              </Link>
              <Link
                href="/architecture"
                className="hover:text-[var(--ink)] transition-colors duration-[180ms]"
              >
                Architecture
              </Link>
            </nav>
          </div>

          <div className="flex items-center gap-2.5">
            <WarmupPill />
            <ThemeToggle />
            <button
              type="button"
              onClick={() => setMobileMenuOpen((v) => !v)}
              aria-expanded={mobileMenuOpen}
              aria-label={mobileMenuOpen ? "Close menu" : "Open menu"}
              className="md:hidden inline-flex h-10 w-10 items-center justify-center rounded-[4px] bg-[var(--surface)] text-[var(--ink)] cursor-pointer"
            >
              {mobileMenuOpen ? (
                <X className="size-4" aria-hidden="true" />
              ) : (
                <Menu className="size-4" aria-hidden="true" />
              )}
            </button>
          </div>
        </div>

        {mobileMenuOpen && (
          <nav
            aria-label="Mobile navigation"
            className="md:hidden mt-4 rounded-[4px] bg-[var(--surface)] p-4 flex flex-col gap-3 text-[16px]"
          >
            <a
              href="#how-it-works"
              onClick={() => setMobileMenuOpen(false)}
              className="py-1.5 text-[var(--ink)] font-medium"
            >
              Process
            </a>
            <a
              href="#evidence-board"
              onClick={() => setMobileMenuOpen(false)}
              className="py-1.5 text-[var(--ink)] font-medium"
            >
              Feedback
            </a>
            <Link
              href="/setup"
              onClick={() => setMobileMenuOpen(false)}
              className="py-1.5 text-[var(--ink)] font-medium"
            >
              Use my résumé
            </Link>
            <Link
              href="/history"
              onClick={() => setMobileMenuOpen(false)}
              className="py-1.5 text-[var(--ink)] font-medium"
            >
              History
            </Link>
            <Link
              href="/architecture"
              onClick={() => setMobileMenuOpen(false)}
              className="py-1.5 text-[var(--ink)] font-medium"
            >
              Architecture
            </Link>
          </nav>
        )}
      </header>

      <main className="flex-1">
        {/* HERO — "The product performs": crisp two-line display h1 left + real working voice-turn fragment right */}
        <section className="w-full px-[var(--page-margin)] pt-8 pb-20 md:pt-14 md:pb-28">
          <div className="mx-auto max-w-[1680px] grid grid-cols-1 lg:grid-cols-12 gap-10 lg:gap-[var(--page-gutter)] items-start">
            <div className="lg:col-span-6 flex flex-col items-start">
              <h1
                className="font-semibold text-[var(--ink)] tracking-[-0.04em] leading-[0.95] max-w-[14ch] -ml-[0.03em]"
                style={{ fontSize: "var(--step-display)" }}
              >
                AI voice mock
                <br />
                interviews
              </h1>

              <p
                className="mt-7 text-[var(--ink)] max-w-[38ch] leading-[1.38]"
                style={{ fontSize: "var(--step-lead)" }}
              >
                Talk through your real résumé and job description aloud, then
                read quote-verified JD-fit feedback.
              </p>

              <p className="mt-4 text-[var(--muted-ink)] max-w-[46ch] text-[16px] leading-[1.5]">
                You’ll talk to an AI. No human listens, no raw audio is stored,
                and you never get an invented 0–100 score.
              </p>

              <div className="mt-8 flex flex-col sm:flex-row sm:flex-wrap items-stretch sm:items-center gap-3 w-full sm:w-auto">
                <button
                  type="button"
                  onClick={handleStartSample}
                  disabled={sampleLoading}
                  className="inline-flex h-12 items-center justify-center gap-2.5 rounded-[4px] bg-[var(--brand-accent)] px-6 text-[16px] font-semibold text-[var(--brand-accent-ink)] whitespace-nowrap transition-transform duration-[140ms] hover:bg-[var(--brand-accent-hover)] active:translate-y-px disabled:opacity-60 cursor-pointer"
                >
                  <span>
                    {sampleLoading
                      ? "Opening sample…"
                      : "Try the sample interview"}
                  </span>
                  <ArrowRight className="size-4 shrink-0" aria-hidden="true" />
                </button>

                <Link
                  href="/setup"
                  className="inline-flex h-12 items-center justify-center rounded-[4px] bg-[var(--surface)] px-6 text-[16px] font-medium text-[var(--ink)] whitespace-nowrap transition-colors duration-[180ms] hover:bg-[var(--surface-raised)] active:translate-y-px"
                >
                  Use my résumé
                </Link>
              </div>

              {sampleError && (
                <div
                  role="alert"
                  className="mt-4 rounded-[4px] px-4 py-3 text-[14px] max-w-[48ch]"
                  style={{
                    backgroundColor: "var(--status-miss-bg)",
                    color: "var(--status-miss-fg)",
                  }}
                >
                  <p>{sampleError}</p>
                </div>
              )}
            </div>

            {/* Working interactive live-turn fragment (data-ui) */}
            <div className="lg:col-span-6 w-full">
              <div
                data-ui=""
                className="rounded-[6px] bg-[var(--surface)] p-5 sm:p-6 text-[var(--ink)]"
              >
                <div className="flex flex-wrap items-center justify-between gap-3 pb-3">
                  <div className="flex items-center gap-2.5">
                    <span
                      aria-hidden="true"
                      className="inline-block size-2.5 rounded-full bg-[var(--brand-accent)]"
                    />
                    <span className="text-[14px] font-semibold">
                      AI interviewer
                    </span>
                    <span className="text-[13px] text-[var(--muted-ink)]">
                      Topic 2 / 4 · Postgres lock tuning
                    </span>
                  </div>
                  <span className="text-[13px] font-medium text-[var(--muted-ink)] tabular-nums">
                    03:42 / 08:00
                  </span>
                </div>

                {/* Live toggle: visitor tests how Gyan reacts to vague vs concrete answers */}
                <div className="mt-4 flex flex-wrap items-center justify-between gap-3">
                  <span className="text-[13px] text-[var(--muted-ink)]">
                    Test a candidate answer:
                  </span>
                  <div
                    role="group"
                    aria-label="Choose sample candidate answer"
                    className="inline-flex rounded-[4px] bg-[var(--bg)] p-1 gap-1"
                  >
                    <button
                      type="button"
                      onClick={() => setAnswerMode("vague")}
                      aria-pressed={answerMode === "vague"}
                      className={`rounded-[3px] px-3 py-1.5 text-[13px] font-medium transition-colors cursor-pointer ${
                        answerMode === "vague"
                          ? "bg-[var(--brand-accent)] text-[var(--brand-accent-ink)]"
                          : "text-[var(--muted-ink)] hover:text-[var(--ink)]"
                      }`}
                    >
                      Vague answer
                    </button>
                    <button
                      type="button"
                      onClick={() => setAnswerMode("concrete")}
                      aria-pressed={answerMode === "concrete"}
                      className={`rounded-[3px] px-3 py-1.5 text-[13px] font-medium transition-colors cursor-pointer ${
                        answerMode === "concrete"
                          ? "bg-[var(--brand-accent)] text-[var(--brand-accent-ink)]"
                          : "text-[var(--muted-ink)] hover:text-[var(--ink)]"
                      }`}
                    >
                      Concrete answer
                    </button>
                  </div>
                </div>

                {/* Captions pane */}
                <div
                  aria-live="polite"
                  className="mt-4 space-y-3 transition-opacity duration-[200ms]"
                >
                  <div className="rounded-[4px] bg-[var(--bg)] p-4">
                    <div className="flex items-center justify-between gap-2 text-[13px] text-[var(--muted-ink)]">
                      <span className="font-medium text-[var(--ink)]">
                        Candidate
                      </span>
                      <span>as transcribed</span>
                    </div>
                    <p className="mt-1.5 text-[15px] leading-[1.5] text-[var(--ink)]">
                      “{renderCandidateText(activeTurn)}”
                    </p>
                  </div>

                  <div className="rounded-[4px] bg-[var(--surface-raised)] p-4">
                    <div className="flex flex-wrap items-center justify-between gap-2 text-[13px]">
                      <span className="font-medium text-[var(--ink)]">
                        Gyan · AI interviewer
                      </span>
                      <span className="text-[var(--muted-ink)]">
                        {activeTurn.decisionLabel}
                      </span>
                    </div>
                    <p className="mt-1.5 text-[15px] leading-[1.5] text-[var(--ink)]">
                      “{activeTurn.interviewerResponse}”
                    </p>
                  </div>
                </div>

                {/* Live 4-check verifier readout */}
                <div className="mt-4 pt-3 flex flex-wrap items-center justify-between gap-3">
                  <div className="flex flex-wrap items-center gap-2">
                    {activeTurn.checks.map((chk) => (
                      <span
                        key={chk.name}
                        className="inline-flex items-center gap-1.5 rounded-[4px] px-2.5 py-1 text-[13px] font-medium"
                        style={
                          chk.met
                            ? {
                                backgroundColor: "var(--status-demo-bg)",
                                color: "var(--status-demo-fg)",
                              }
                            : {
                                backgroundColor: "var(--bg)",
                                color: "var(--muted-ink)",
                              }
                        }
                      >
                        {chk.met ? (
                          <Check className="size-3.5" aria-hidden="true" />
                        ) : (
                          <span aria-hidden="true">·</span>
                        )}
                        <span>{chk.name}</span>
                      </span>
                    ))}
                  </div>
                  <span
                    className="rounded-[4px] px-2.5 py-1 text-[13px] font-semibold"
                    style={
                      activeTurn.statusTone === "demonstrated"
                        ? {
                            backgroundColor: "var(--status-demo-bg)",
                            color: "var(--status-demo-fg)",
                          }
                        : {
                            backgroundColor: "var(--status-partial-bg)",
                            color: "var(--status-partial-fg)",
                          }
                    }
                  >
                    {activeTurn.statusLabel}
                  </span>
                </div>
              </div>
            </div>
          </div>
        </section>

        {/* SECTION 1 — HOW IT WORKS: "Drag through the stages" (50/50 split on alternating fields + range slider) */}
        <section
          id="how-it-works"
          aria-labelledby="how-it-works-heading"
          className="w-full"
        >
          <div className="grid grid-cols-1 lg:grid-cols-2 min-h-[560px]">
            {/* Left field: alternating cool light-grey (or dark graphite in light mode) */}
            <div className="order-2 lg:order-1 bg-[var(--field-1)] text-[var(--field-1-ink)] px-[var(--page-margin)] py-12 lg:py-16 flex flex-col justify-between gap-10">
              <div className="max-w-[560px]">
                <h2
                  id="how-it-works-heading"
                  className="font-semibold tracking-[-0.035em] leading-[1.0]"
                  style={{ fontSize: "var(--step-head)" }}
                >
                  How it works
                </h2>

                <p
                  className="mt-8 font-semibold tracking-[-0.03em] leading-[1.08]"
                  style={{ fontSize: "clamp(1.65rem, 2.6vw, 2.45rem)" }}
                >
                  {activeStage.clause}
                </p>

                <p className="mt-4 text-[17px] leading-[1.55] text-[var(--field-1-muted)] max-w-[46ch]">
                  {activeStage.detail}
                </p>
              </div>

              <div className="flex flex-wrap gap-3">
                {THREE_STAGES.map((stage, idx) => {
                  const selected = idx === stageIndex;
                  return (
                    <button
                      key={stage.id}
                      type="button"
                      onClick={() => setStageIndex(idx)}
                      aria-pressed={selected}
                      className="rounded-[4px] px-4 py-2.5 text-[15px] font-medium transition-colors duration-[180ms] cursor-pointer"
                      style={
                        selected
                          ? {
                              backgroundColor: "var(--brand-accent)",
                              color: "var(--brand-accent-ink)",
                            }
                          : {
                              backgroundColor: "var(--field-1-surface)",
                              color: "var(--field-1-ink)",
                            }
                      }
                    >
                      {stage.shortName}
                    </button>
                  );
                })}
              </div>
            </div>

            {/* Right field: true-size cropped data-ui fragment matching active stage */}
            <div className="order-1 lg:order-2 bg-[var(--surface)] text-[var(--ink)] px-[var(--page-margin)] py-12 lg:py-16 flex items-center justify-center">
              <div
                data-ui=""
                className="w-full max-w-[480px] rounded-[6px] bg-[var(--bg)] p-6 transition-opacity duration-[200ms]"
              >
                {stageIndex === 0 && (
                  <div className="space-y-4">
                    <div className="flex items-center justify-between">
                      <span className="text-[15px] font-semibold text-[var(--ink)]">
                        Session setup
                      </span>
                      <span className="text-[13px] text-[var(--muted-ink)]">
                        8 min · 3 focus areas
                      </span>
                    </div>
                    <div className="rounded-[4px] bg-[var(--surface)] p-3.5 text-[14px]">
                      <div className="font-medium text-[var(--ink)]">
                        arjun-mehta-backend.pdf
                      </div>
                      <div className="text-[13px] text-[var(--muted-ink)] mt-0.5">
                        420 KB · 2 pages · PII redacted before planning
                      </div>
                    </div>
                    <div className="rounded-[4px] bg-[var(--surface)] p-3.5 text-[14px]">
                      <div className="font-medium text-[var(--ink)]">
                        Senior Backend Engineer, Payments
                      </div>
                      <div className="text-[13px] text-[var(--muted-ink)] mt-0.5">
                        6 requirements extracted · 4 interview topics planned
                      </div>
                    </div>
                    <div className="rounded-[4px] bg-[var(--surface-raised)] p-3.5 text-[13px] text-[var(--muted-ink)] flex items-start gap-2.5">
                      <span
                        aria-hidden="true"
                        className="mt-0.5 inline-flex size-4 shrink-0 items-center justify-center rounded-[2px] bg-[var(--brand-accent)] text-[var(--brand-accent-ink)]"
                      >
                        <Check className="size-3" strokeWidth={3} />
                      </span>
                      <span>
                        Data consent confirmed: Gnani handles voice; Groq plans
                        and reviews text. No raw audio stored.
                      </span>
                    </div>
                  </div>
                )}

                {stageIndex === 1 && (
                  <div className="space-y-4">
                    <div className="flex items-center justify-between">
                      <span className="inline-flex items-center gap-2 text-[14px] font-semibold text-[var(--ink)]">
                        <span
                          aria-hidden="true"
                          className="size-2.5 rounded-full bg-[var(--brand-accent)]"
                        />
                        AI interviewer · Listening
                      </span>
                      <span className="text-[13px] text-[var(--muted-ink)] tabular-nums">
                        Last turn 1.18 s
                      </span>
                    </div>

                    <div className="rounded-[4px] bg-[var(--surface)] p-4">
                      <div className="text-[13px] text-[var(--muted-ink)]">
                        Topic 2 / 4 · PostgreSQL lock tuning
                      </div>
                      <p className="mt-2 text-[15px] leading-[1.5] text-[var(--ink)]">
                        “Walk me through how you isolated the lock contention on
                        your merchant ledger table.”
                      </p>
                    </div>

                    <div className="grid grid-cols-3 gap-2 text-[13px] font-medium">
                      <div className="rounded-[4px] bg-[var(--brand-accent)] text-[var(--brand-accent-ink)] px-3 py-2 text-center font-semibold">
                        Done (Space)
                      </div>
                      <div className="rounded-[4px] bg-[var(--surface)] text-[var(--ink)] px-3 py-2 text-center">
                        Interrupt
                      </div>
                      <div className="rounded-[4px] bg-[var(--surface)] text-[var(--muted-ink)] px-3 py-2 text-center">
                        Type instead
                      </div>
                    </div>
                  </div>
                )}

                {stageIndex === 2 && (
                  <div className="space-y-4">
                    <div className="text-[15px] font-semibold text-[var(--ink)] leading-[1.35]">
                      Demonstrated 3 of 6 requirements · 1 not assessed
                    </div>
                    <div className="rounded-[4px] bg-[var(--surface)] p-3.5 space-y-2">
                      <div className="flex items-center justify-between gap-2 text-[13px]">
                        <span className="font-medium text-[var(--ink)]">
                          Incident response and postmortems
                        </span>
                        <span
                          className="rounded-[3px] px-2 py-0.5 font-semibold"
                          style={{
                            backgroundColor: "var(--status-partial-bg)",
                            color: "var(--status-partial-fg)",
                          }}
                        >
                          Partial · Level 2
                        </span>
                      </div>
                      <p className="text-[13px] text-[var(--muted-ink)] leading-[1.45]">
                        “The team agreed to be more careful with deploys.”{" "}
                        <span className="underline">as transcribed · Turn 6</span>
                      </p>
                      <p className="text-[13px] text-[var(--ink)] leading-[1.45]">
                        2-minute drill: retell the outage focusing on the
                        automated CI check or canary gate shipped afterwards.
                      </p>
                    </div>
                  </div>
                )}
              </div>
            </div>
          </div>

          {/* Crossing range slider seam — exact blueprint control */}
          <div className="w-full bg-[var(--bg)] px-[var(--page-margin)] py-6">
            <div className="mx-auto max-w-[1680px]">
              <div className="relative flex items-center">
                <div
                  aria-hidden="true"
                  className="pointer-events-none absolute inset-x-0 h-[8px] rounded-[2px] bg-[var(--surface)] overflow-hidden"
                >
                  <div
                    className="h-full bg-[var(--ink)] transition-[width] duration-[200ms]"
                    style={{ width: `${(stageIndex / 2) * 100}%` }}
                  />
                </div>
                <input
                  type="range"
                  min={0}
                  max={2}
                  step={1}
                  value={stageIndex}
                  onChange={(e) => setStageIndex(Number(e.target.value))}
                  aria-label="Interview stage"
                  aria-valuetext={activeStage.shortName}
                  className="gyan-stage-range relative z-10"
                />
              </div>
              <div className="mt-2 grid grid-cols-3 gap-2 text-[14px] sm:text-[15px]">
                {THREE_STAGES.map((stage, idx) => (
                  <button
                    key={stage.id}
                    type="button"
                    onClick={() => setStageIndex(idx)}
                    className={`cursor-pointer py-1 transition-colors ${
                      idx === 0
                        ? "text-left"
                        : idx === 1
                          ? "text-center"
                          : "text-right"
                    } ${
                      idx === stageIndex
                        ? "font-semibold text-[var(--ink)]"
                        : "text-[var(--muted-ink)] hover:text-[var(--ink)]"
                    }`}
                  >
                    {stage.shortName}
                  </button>
                ))}
              </div>
            </div>
          </div>
        </section>

        {/* SECTION 2 — SHOWCASE: "Rows as a board" (station departure board of real JD requirements) */}
        <section
          id="evidence-board"
          aria-labelledby="evidence-board-heading"
          className="w-full px-[var(--page-margin)] py-24 md:py-32 bg-[var(--bg)]"
        >
          <div className="mx-auto max-w-[1680px]">
            <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-end mb-10">
              <div className="lg:col-span-6">
                <h2
                  id="evidence-board-heading"
                  className="font-semibold text-[var(--ink)] tracking-[-0.035em] leading-[1.0]"
                  style={{ fontSize: "var(--step-head)" }}
                >
                  Verified fit, never a score
                </h2>
              </div>
              <div className="lg:col-span-6 lg:text-right">
                <p
                  className="font-medium text-[var(--ink)] tabular-nums"
                  style={{ fontSize: "var(--step-lead)" }}
                >
                  Demonstrated 3 of 6 requirements · 1 not assessed
                </p>
                <p className="mt-1.5 text-[15px] text-[var(--muted-ink)]">
                  Click any requirement row to inspect its verified transcript
                  quote and practice drill.
                </p>
              </div>
            </div>

            <div data-ui="" className="flex flex-col gap-[6px]">
              {BOARD_ROWS.map((row) => {
                const isOpen = openRowId === row.id;
                return (
                  <div
                    key={row.id}
                    className={`rounded-[4px] transition-colors duration-[180ms] ${
                      isOpen
                        ? "bg-[var(--brand-accent)] text-[var(--brand-accent-ink)]"
                        : "bg-[var(--surface)] text-[var(--ink)] hover:bg-[var(--surface-raised)]"
                    }`}
                  >
                    <button
                      type="button"
                      onClick={() => setOpenRowId(row.id)}
                      aria-expanded={isOpen}
                      className="w-full px-4 sm:px-6 py-5 flex md:grid md:grid-cols-12 gap-3 items-center justify-between text-left cursor-pointer"
                    >
                      <span className="min-w-0 flex-1 md:col-span-5 text-[17px] sm:text-[22px] font-semibold tracking-[-0.02em] leading-[1.25]">
                        {row.name}
                      </span>
                      <span
                        className={`hidden md:block md:col-span-1 text-[15px] font-medium ${
                          isOpen
                            ? "text-[var(--brand-accent-ink)]/80"
                            : "text-[var(--muted-ink)]"
                        }`}
                      >
                        {row.priority}
                      </span>
                      <span className="hidden md:block md:col-span-2 text-[15px] font-medium tabular-nums">
                        {row.checksText === "—"
                          ? "Not asked"
                          : `${row.checksText} checks`}
                      </span>
                      <span className="hidden md:block md:col-span-2 text-[15px] font-medium tabular-nums">
                        {row.levelText}
                      </span>
                      <span className="shrink-0 md:col-span-2 flex justify-end">
                        <span
                          className="inline-flex items-center rounded-[3px] px-2.5 sm:px-3 py-1 text-[13px] font-semibold whitespace-nowrap"
                          style={
                            isOpen
                              ? {
                                  backgroundColor: "var(--brand-accent-ink)",
                                  color: "#eff0f1",
                                }
                              : statusStyles(row.status)
                          }
                        >
                          {row.status}
                        </span>
                      </span>
                    </button>

                    {isOpen && (
                      <div className="px-5 sm:px-6 pb-6 pt-1 grid grid-cols-1 lg:grid-cols-12 gap-6">
                        <div className="lg:col-span-7 space-y-3">
                          <div className="flex flex-wrap gap-4 md:hidden text-[14px] font-medium opacity-85 tabular-nums">
                            <span>Priority: {row.priority}</span>
                            <span>Checks: {row.checksText}</span>
                            <span>Practice: {row.levelText}</span>
                          </div>
                          {row.quote ? (
                            <blockquote className="rounded-[4px] bg-[#18191b]/10 p-4 text-[16px] leading-[1.5]">
                              “{row.quote}”
                              <span className="block mt-1.5 text-[13px] font-medium opacity-80">
                                as transcribed · Candidate turn {row.turnSeq} ·
                                verified verbatim in code
                              </span>
                            </blockquote>
                          ) : (
                            <p className="rounded-[4px] bg-[#18191b]/10 p-4 text-[15px] leading-[1.5]">
                              No candidate transcript span. This requirement was
                              not reached before the clock ended.
                            </p>
                          )}
                          <p className="text-[16px] leading-[1.5]">
                            {row.summary}
                          </p>
                        </div>

                        <div className="lg:col-span-5 flex flex-col justify-between gap-4">
                          {row.outline && (
                            <div>
                              <div className="text-[13px] font-semibold opacity-80">
                                Stronger-answer outline
                              </div>
                              <p className="mt-1 text-[15px] leading-[1.5]">
                                {row.outline}
                              </p>
                            </div>
                          )}
                          {row.drill && (
                            <div>
                              <div className="text-[13px] font-semibold opacity-80">
                                Practice drill
                              </div>
                              <p className="mt-1 text-[15px] leading-[1.5]">
                                {row.drill}
                              </p>
                            </div>
                          )}
                          {!row.outline && !row.drill && (
                            <p className="text-[15px] leading-[1.5] opacity-90">
                              Practice levels (1–4) are practice judgements
                              derived from four binary evidence checks, never a
                              hiring score.
                            </p>
                          )}
                        </div>
                      </div>
                    )}
                  </div>
                );
              })}
            </div>
          </div>
        </section>

        {/* SECTION 3 — PROOF / HONESTY: "Plain names in columns" on alternating cool light-grey field */}
        <section
          aria-labelledby="what-goes-where-heading"
          className="w-full bg-[var(--field-1)] text-[var(--field-1-ink)] px-[var(--page-margin)] py-24 md:py-32"
        >
          <div className="mx-auto max-w-[1680px] grid grid-cols-1 lg:grid-cols-12 gap-10 lg:gap-[var(--page-gutter)] items-start">
            <div className="lg:col-span-4">
              <h2
                id="what-goes-where-heading"
                className="font-semibold tracking-[-0.035em] leading-[1.0]"
                style={{ fontSize: "var(--step-head)" }}
              >
                What goes where
              </h2>
              <p className="mt-4 text-[16px] leading-[1.5] text-[var(--field-1-muted)] max-w-[34ch]">
                Plain data boundaries before you upload a résumé or open your
                microphone.
              </p>
            </div>

            <div className="lg:col-span-8 grid grid-cols-1 sm:grid-cols-3 gap-10 sm:gap-8 text-[19px] leading-[1.6]">
              <div>
                <p className="text-[var(--field-1-muted)] font-medium">
                  Gnani voice
                </p>
                <p className="mt-2">Speech recognition</p>
                <p>Voice synthesis</p>
                <p>Live interviewer model</p>
                <p>Real-time stream only</p>
                <p>No raw audio stored</p>
              </div>

              <div>
                <p className="text-[var(--field-1-muted)] font-medium">
                  Groq analysis
                </p>
                <p className="mt-2">Interview plan builder</p>
                <p>Quote-backed feedback</p>
                <p>Live model failover</p>
                <p>Trimmed résumé & JD text</p>
              </div>

              <div>
                <p className="text-[var(--field-1-muted)] font-medium">
                  Your control
                </p>
                <p className="mt-2">You’ll talk to an AI</p>
                <p>Split upload & mic consent</p>
                <p>Text kept for 30 days</p>
                <p>Delete one or all anytime</p>
                <p>No login required</p>
              </div>
            </div>
          </div>
        </section>

        {/* SECTION 4 — CTA: "First step, already open" (full-bleed safety-orange field + working quick-start panel) */}
        <section
          aria-labelledby="start-talking-heading"
          className="w-full bg-[var(--brand-accent)] text-[var(--brand-accent-ink)] px-[var(--page-margin)] py-20 md:py-28"
        >
          <div className="mx-auto max-w-[1680px] grid grid-cols-1 lg:grid-cols-12 gap-12 items-center">
            <div className="lg:col-span-6 flex flex-col justify-end">
              <h2
                id="start-talking-heading"
                className="font-semibold tracking-[-0.04em] leading-[0.94] max-w-[12ch]"
                style={{ fontSize: "clamp(2.5rem, 5.5vw, 5rem)" }}
              >
                Start talking
                <br />
                in seconds
              </h2>
              <p className="mt-6 text-[18px] leading-[1.45] max-w-[40ch] text-[#18191b]">
                Launch the bundled Senior Backend Engineer sample immediately,
                or upload your own résumé and job description.
              </p>
            </div>

            <div className="lg:col-span-6 flex lg:justify-end">
              <div
                data-ui=""
                className="w-full max-w-[460px] rounded-[8px] bg-[#18191b] text-[#eff0f1] p-6 sm:p-7"
              >
                <div className="text-[19px] font-semibold tracking-[-0.02em]">
                  Pick a session length
                </div>
                <p className="mt-1.5 text-[14px] text-[#9c9ea3]">
                  Applies to your custom résumé setup. The sample interview runs
                  with a pre-built plan right away.
                </p>

                <div
                  role="group"
                  aria-label="Preferred interview duration"
                  className="mt-5 grid grid-cols-4 gap-2"
                >
                  {([3, 5, 8, 10] as const).map((mins) => {
                    const active = ctaDuration === mins;
                    return (
                      <button
                        key={mins}
                        type="button"
                        onClick={() => setCtaDuration(mins)}
                        aria-pressed={active}
                        className={`h-11 rounded-[4px] text-[15px] font-medium tabular-nums transition-colors cursor-pointer ${
                          active
                            ? "bg-[#eff0f1] text-[#18191b] font-semibold"
                            : "bg-[#222427] text-[#eff0f1] hover:bg-[#2a2d31]"
                        }`}
                      >
                        {mins} min
                      </button>
                    );
                  })}
                </div>

                <div className="mt-6 flex flex-col gap-3">
                  <button
                    type="button"
                    onClick={handleStartSample}
                    disabled={sampleLoading}
                    className="h-12 w-full inline-flex items-center justify-center gap-2 rounded-[4px] bg-[var(--brand-accent)] px-5 text-[16px] font-semibold text-[#18191b] hover:bg-[var(--brand-accent-hover)] transition-colors disabled:opacity-60 cursor-pointer"
                  >
                    <span>
                      {sampleLoading
                        ? "Opening sample…"
                        : "Try the sample interview"}
                    </span>
                    <ArrowRight className="size-4" aria-hidden="true" />
                  </button>

                  <Link
                    href={`/setup?duration=${ctaDuration}`}
                    className="h-12 w-full inline-flex items-center justify-center rounded-[4px] bg-[#222427] px-5 text-[16px] font-medium text-[#eff0f1] hover:bg-[#2a2d31] transition-colors"
                  >
                    Use my résumé ({ctaDuration} min)
                  </Link>
                </div>
              </div>
            </div>
          </div>
        </section>
      </main>

      {/* SECTION 5 — FOOTER: "A footer of tiles" (12-column board, 8px gaps, monumental Gyan wordmark + subtle by gnani.ai) */}
      <footer className="w-full bg-[var(--bg)] p-[8px] sm:p-[12px]">
        <div className="mx-auto max-w-[1680px] grid grid-cols-1 md:grid-cols-12 gap-[8px]">
          {/* Upper row */}
          <div className="md:col-span-4 rounded-[4px] bg-[var(--surface)] p-6 min-h-[190px] flex flex-col justify-between">
            <p className="text-[20px] font-medium leading-[1.3] text-[var(--ink)] max-w-[26ch]">
              Spoken mock interviews grounded in what you actually said.
            </p>
            <p className="text-[13px] text-[var(--muted-ink)]">
              Gyan · by gnani.ai
            </p>
          </div>

          <div className="md:col-span-3 rounded-[4px] bg-[var(--surface)] p-6 min-h-[190px] flex flex-col justify-between">
            <nav
              aria-label="Footer navigation"
              className="flex flex-col gap-2.5 text-[16px] font-medium text-[var(--ink)]"
            >
              <Link href="/setup" className="hover:underline">
                Use my résumé
              </Link>
              <Link href="/history" className="hover:underline">
                Session history
              </Link>
              <Link href="/architecture" className="hover:underline">
                System architecture
              </Link>
            </nav>
            <p className="text-[13px] text-[var(--muted-ink)]">
              Browser-local owner key · no login
            </p>
          </div>

          <div className="md:col-span-2 rounded-[4px] bg-[var(--surface)] p-6 min-h-[190px] flex flex-col justify-between">
            <p className="text-[15px] leading-[1.45] text-[var(--ink)]">
              No raw audio stored. Transcripts expire after 30 days.
            </p>
            <p className="text-[13px] text-[var(--muted-ink)]">
              Delete anytime
            </p>
          </div>

          <div className="md:col-span-3 rounded-[4px] bg-[var(--surface)] p-6 min-h-[190px] flex flex-col justify-between">
            <p className="text-[15px] leading-[1.45] text-[var(--ink)]">
              Sample role: Senior Backend Engineer. Pre-built plan, zero upload.
            </p>
            <Link
              href="/setup"
              className="text-[15px] font-semibold text-[var(--ink)] underline underline-offset-4"
            >
              Upload your own résumé
            </Link>
          </div>

          {/* Lower row: Monumental wordmark tile + Accent action tile */}
          <div className="md:col-span-8 rounded-[4px] bg-[var(--ink)] text-[var(--bg)] p-6 sm:p-10 min-h-[200px] sm:min-h-[260px] flex flex-col justify-between">
            <div className="flex items-baseline justify-between gap-4">
              <span
                className="font-semibold tracking-[-0.045em] leading-[0.88]"
                style={{ fontSize: "clamp(3.75rem, 8.5vw, 7.5rem)" }}
              >
                Gyan
              </span>
              <span className="text-[14px] font-medium opacity-75">
                by gnani.ai
              </span>
            </div>
            <p className="text-[14px] opacity-70 mt-4">
              Honest AI voice interview practice.
            </p>
          </div>

          <button
            type="button"
            onClick={handleStartSample}
            disabled={sampleLoading}
            className="md:col-span-4 rounded-[4px] bg-[var(--brand-accent)] text-[#18191b] p-6 sm:p-8 min-h-[200px] sm:min-h-[260px] flex flex-col justify-between text-left transition-colors hover:bg-[var(--brand-accent-hover)] cursor-pointer disabled:opacity-60"
          >
            <span className="text-[24px] sm:text-[28px] font-semibold tracking-[-0.03em] leading-[1.1] max-w-[14ch]">
              {sampleLoading ? "Opening sample…" : "Try the sample interview"}
            </span>
            <span className="self-end" aria-hidden="true">
              <svg
                width="48"
                height="48"
                viewBox="0 0 48 48"
                fill="none"
                xmlns="http://www.w3.org/2000/svg"
              >
                <path
                  d="M10 24H36M26 14L36 24L26 34"
                  stroke="currentColor"
                  strokeWidth="4"
                  strokeLinecap="square"
                />
              </svg>
            </span>
          </button>
        </div>
      </footer>
    </div>
  );
}
