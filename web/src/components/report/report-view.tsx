"use client";

import * as React from "react";
import Link from "next/link";
import { ThinkingOrb } from "thinking-orbs";
import {
  AlertCircle,
  ArrowUpRight,
  Check,
  Clock,
  Info,
  RefreshCw,
} from "lucide-react";
import {
  ApiError,
  getReport,
  getSession,
  getTranscript,
  retryReport,
  type ReportEnvelope,
  type TurnView,
} from "@/lib/api";
import type { Check as CheckKind, Quote, Report, RequirementStatus } from "@/lib/protocol";
import { isMockSessionId } from "@/lib/interview-mock";
import { formatHeadline } from "@/lib/session-status";
import {
  reportFailureMessage,
  reportPollState,
  requestReportRetry,
  startReportPoll,
  type ReportPollState,
} from "@/lib/report-poll";
import {
  FIXTURE_REPORT,
  FIXTURE_TRANSCRIPT,
  SAMPLE_SESSION_DETAIL,
} from "@/lib/interview-mock/fixtures";
import { useTheme } from "@/components/theme-provider";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";

const CHECK_LABELS: Record<CheckKind, string> = {
  own_actions: "Own actions",
  mechanism: "Mechanism",
  result: "Result",
  judgement: "Judgement",
};

function statusBadgeMeta(status: RequirementStatus): {
  label: string;
  style: React.CSSProperties;
} {
  switch (status) {
    case "demonstrated":
      return {
        label: "Demonstrated",
        style: {
          backgroundColor: "var(--status-demo-bg)",
          color: "var(--status-demo-fg)",
        },
      };
    case "partial":
      return {
        label: "Partial",
        style: {
          backgroundColor: "var(--status-partial-bg)",
          color: "var(--status-partial-fg)",
        },
      };
    case "not_demonstrated":
      return {
        label: "Not demonstrated",
        style: {
          backgroundColor: "var(--status-miss-bg)",
          color: "var(--status-miss-fg)",
        },
      };
    default:
      return {
        label: "Not assessed",
        style: {
          backgroundColor: "var(--status-na-bg)",
          color: "var(--status-na-fg)",
        },
      };
  }
}

function isQuotaError(message: string | null | undefined): boolean {
  if (!message) return false;
  const lower = message.toLowerCase();
  return (
    lower.includes("quota") ||
    lower.includes("429") ||
    lower.includes("rate") ||
    lower.includes("budget") ||
    lower.includes("limit")
  );
}

function formatMs(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  if (ms >= 1000) return `${(ms / 1000).toFixed(2)} s`;
  return `${Math.round(ms)} ms`;
}

function QuoteSpanLink({
  quote,
  onJump,
}: {
  quote: Quote;
  onJump: (turnSeq: number, quoteText: string) => void;
}) {
  return (
    <a
      href={`#turn-${quote.turn_seq}`}
      onClick={(e) => {
        e.preventDefault();
        onJump(quote.turn_seq, quote.text);
      }}
      className="group block rounded-[4px] bg-[var(--bg)] p-3 text-[14px] leading-[1.5] text-[var(--ink)] hover:bg-[var(--surface-raised)] transition-colors"
    >
      <span className="inline">
        “
        <mark
          className="rounded-[2px] px-1 py-0.5 font-medium"
          style={{
            backgroundColor:
              "color-mix(in srgb, var(--brand-accent) 22%, transparent)",
            color: "var(--ink)",
          }}
        >
          {quote.text}
        </mark>
        ”
      </span>
      <span className="mt-1.5 flex items-center justify-between gap-2 text-[12px] text-[var(--muted-ink)]">
        <span>as transcribed · Turn {quote.turn_seq}</span>
        <span className="inline-flex items-center gap-0.5 font-medium text-[var(--ink)] group-hover:underline">
          View in transcript
          <ArrowUpRight className="size-3.5" aria-hidden="true" />
        </span>
      </span>
    </a>
  );
}

export function ReportView({ sessionId }: { sessionId: string }) {
  const { theme } = useTheme();
  const mockMode = isMockSessionId(sessionId);

  const [roleTitle, setRoleTitle] = React.useState<string | null>(
    mockMode ? SAMPLE_SESSION_DETAIL.role_title : null
  );
  const [envelope, setEnvelope] = React.useState<ReportEnvelope | null>(() => {
    if (!mockMode) return null;
    if (sessionId === "mock-pending") {
      return { status: "running", report: null, error: null };
    }
    if (sessionId === "mock-quota") {
      return {
        status: "failed",
        report: null,
        error: "Daily Groq assessment quota reached (429).",
      };
    }
    if (sessionId === "mock-failed") {
      return {
        status: "failed",
        report: null,
        error: "The assessor timed out before completing quote verification.",
      };
    }
    return { status: "ready", report: FIXTURE_REPORT, error: null };
  });
  const [transcript, setTranscript] = React.useState<TurnView[]>(
    mockMode ? FIXTURE_TRANSCRIPT : []
  );
  const [pollState, setPollState] = React.useState<ReportPollState | null>(null);
  const [fetchError, setFetchError] = React.useState<string | null>(null);
  const [retryError, setRetryError] = React.useState<string | null>(null);
  const [retrying, setRetrying] = React.useState(false);
  const [highlightedTurn, setHighlightedTurn] = React.useState<{
    seq: number;
    text: string;
  } | null>(null);

  // One poll loop at a time: a Retry or a Strict Mode remount stops the previous loop first.
  const stopPollRef = React.useRef<(() => void) | null>(null);
  // A Retry that resolves after the page is left must not start a loop nothing will stop.
  const mountedRef = React.useRef(false);

  const pollReport = React.useCallback(() => {
    if (mockMode || !mountedRef.current) return;
    stopPollRef.current?.();
    stopPollRef.current = startReportPoll({
      fetchReport: (signal) => getReport(sessionId, signal),
      onResult: (res, state) => {
        setEnvelope(res);
        setPollState(state);
        setFetchError(null);
      },
      onError: (err) => {
        setFetchError(
          err instanceof ApiError
            ? err.message
            : "Could not load your report right now."
        );
      },
    });
  }, [mockMode, sessionId]);

  React.useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  React.useEffect(() => {
    if (mockMode) return;
    pollReport();

    const metaController = new AbortController();
    getSession(sessionId, metaController.signal)
      .then((s) => setRoleTitle(s.role_title))
      .catch(() => {});
    getTranscript(sessionId, metaController.signal)
      .then((t) => setTranscript(t.turns ?? []))
      .catch(() => {});

    return () => {
      stopPollRef.current?.();
      stopPollRef.current = null;
      metaController.abort();
    };
  }, [mockMode, pollReport, sessionId]);

  async function handleRetry() {
    if (retrying) return;
    setRetrying(true);
    setRetryError(null);
    try {
      if (mockMode) {
        setEnvelope({ status: "ready", report: FIXTURE_REPORT, error: null });
      } else {
        await requestReportRetry({
          retry: () => retryReport(sessionId),
          isMounted: () => mountedRef.current,
          onQueued: () => {
            setEnvelope({ status: "pending", report: null, error: null });
            setPollState("building");
            pollReport();
          },
          onError: (err) => {
            setRetryError(
              err instanceof ApiError
                ? err.message
                : "Could not queue a report retry right now."
            );
          },
        });
      }
    } finally {
      if (mountedRef.current) {
        setRetrying(false);
      }
    }
  }

  function jumpToTurn(turnSeq: number, quoteText: string) {
    setHighlightedTurn({ seq: turnSeq, text: quoteText });
    const el = document.getElementById(`turn-${turnSeq}`);
    if (el) {
      el.scrollIntoView({ behavior: "smooth", block: "center" });
      el.focus({ preventScroll: true });
    }
  }

  function renderTurnText(turn: TurnView) {
    if (!highlightedTurn || highlightedTurn.seq !== turn.seq) {
      return turn.text;
    }
    const idx = turn.text
      .toLowerCase()
      .indexOf(highlightedTurn.text.toLowerCase());
    if (idx < 0) return turn.text;
    const before = turn.text.slice(0, idx);
    const match = turn.text.slice(idx, idx + highlightedTurn.text.length);
    const after = turn.text.slice(idx + highlightedTurn.text.length);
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

  function renderTranscriptSection() {
    return (
      <section
        id="transcript-section"
        aria-labelledby="transcript-heading"
        className="space-y-4 scroll-mt-8"
      >
        <div className="flex items-baseline justify-between gap-2">
          <h2
            id="transcript-heading"
            className="text-[24px] font-semibold text-[var(--ink)]"
          >
            Full transcript
          </h2>
          <span className="text-[13px] text-[var(--muted-ink)] tabular-nums">
            {transcript.length} turns · as transcribed
          </span>
        </div>

        {transcript.length === 0 ? (
          <div className="rounded-[6px] bg-[var(--surface)] p-5 text-[14px] text-[var(--muted-ink)]">
            No transcript turns recorded for this session.
          </div>
        ) : (
          <ol className="space-y-2.5">
            {transcript.map((turn) => {
              const isHighlighted = highlightedTurn?.seq === turn.seq;
              const isInterviewer = turn.role === "interviewer";
              return (
                <li
                  key={turn.seq}
                  id={`turn-${turn.seq}`}
                  tabIndex={-1}
                  className={`rounded-[6px] p-4 sm:p-5 scroll-mt-10 transition-colors ${
                    isHighlighted
                      ? "bg-[var(--surface-raised)] ring-2 ring-[var(--brand-accent)]"
                      : isInterviewer
                        ? "bg-[var(--surface)]"
                        : "bg-[var(--surface-raised)]/70"
                  }`}
                >
                  <div className="flex flex-wrap items-center justify-between gap-2 text-[13px] text-[var(--muted-ink)]">
                    <span className="font-semibold text-[var(--ink)]">
                      {isInterviewer ? "Gyan · AI interviewer" : "Candidate"}
                    </span>
                    <span className="tabular-nums">
                      Turn {turn.seq}
                      {turn.interrupted ? " · interrupted" : ""}
                    </span>
                  </div>
                  <p className="mt-2 text-[15px] leading-[1.6] text-[var(--ink)] whitespace-pre-wrap break-words">
                    {renderTurnText(turn)}
                  </p>
                </li>
              );
            })}
          </ol>
        )}
      </section>
    );
  }

  if (fetchError) {
    return (
      <div className="max-w-[680px] mx-auto rounded-[8px] bg-[var(--surface)] p-6 sm:p-8 space-y-4">
        <div className="flex items-start gap-3">
          <AlertCircle
            className="size-5 mt-0.5 shrink-0 text-[var(--destructive)]"
            aria-hidden="true"
          />
          <div>
            <h1 className="text-[22px] font-semibold text-[var(--ink)]">
              Could not load report
            </h1>
            <p className="mt-1 text-[15px] text-[var(--muted-ink)]">
              {fetchError}
            </p>
          </div>
        </div>
        <div className="flex gap-3">
          <Button
            type="button"
            onClick={() => {
              setFetchError(null);
              setEnvelope(null);
              setPollState("building");
              pollReport();
            }}
            className="h-10 rounded-[4px] bg-[var(--brand-accent)] text-[var(--brand-accent-ink)] font-semibold cursor-pointer"
          >
            Try again
          </Button>
          <Link
            href="/history"
            className="inline-flex h-10 items-center justify-center rounded-[4px] bg-[var(--bg)] px-4 text-[14px] font-medium text-[var(--ink)]"
          >
            Session history
          </Link>
        </div>
      </div>
    );
  }

  const view: ReportPollState = envelope
    ? (pollState ?? reportPollState(envelope, 0))
    : "building";

  if (!envelope || view === "building") {
    return (
      <div className="max-w-[820px] mx-auto space-y-6">
        <div
          role="status"
          aria-live="polite"
          className="rounded-[8px] bg-[var(--surface)] p-6 flex items-center gap-4"
        >
          <ThinkingOrb
            state="solving"
            size={20}
            theme={theme}
            aria-hidden="true"
          />
          <div>
            <h1 className="text-[22px] font-semibold text-[var(--ink)]">
              Building your JD-fit report…
            </h1>
            <p className="mt-1 text-[14px] text-[var(--muted-ink)]">
              Evaluating each job requirement against your transcript and
              verifying every cited quote in code.
            </p>
          </div>
        </div>

        <div className="space-y-3" aria-hidden="true">
          <Skeleton className="h-28 w-full rounded-[6px] bg-[var(--surface)]" />
          <Skeleton className="h-40 w-full rounded-[6px] bg-[var(--surface)]" />
          <Skeleton className="h-40 w-full rounded-[6px] bg-[var(--surface)]" />
        </div>
      </div>
    );
  }

  if (view !== "ready" || !envelope.report) {
    const quota = isQuotaError(envelope.error);
    const pending = quota || view === "retryable";
    return (
      <div className="max-w-[820px] mx-auto space-y-8">
        <div className="rounded-[8px] bg-[var(--surface)] p-6 sm:p-8 space-y-5">
          <div className="flex items-start gap-3">
            <AlertCircle
              className="size-5 mt-0.5 shrink-0"
              style={{
                color: pending
                  ? "var(--status-partial-fg)"
                  : "var(--status-miss-fg)",
              }}
              aria-hidden="true"
            />
            <div className="space-y-1.5">
              <h1 className="text-[24px] font-semibold text-[var(--ink)]">
                {pending
                  ? "Analysis pending, retry later"
                  : "Report analysis failed"}
              </h1>
              {roleTitle && (
                <p className="text-[14px] font-medium text-[var(--muted-ink)]">
                  {roleTitle}
                </p>
              )}
              <p className="text-[15px] text-[var(--muted-ink)]">
                {quota
                  ? "Your full transcript is saved safely, but the free-tier analysis quota is temporarily exhausted. Retry in a few minutes."
                  : pending
                    ? "Your full transcript is saved safely, but the report is taking longer than usual. Retry in a minute or two."
                    : reportFailureMessage(envelope.error)}
              </p>
            </div>
          </div>

          {retryError && (
            <div
              role="alert"
              className="rounded-[4px] p-3.5 text-[14px]"
              style={{
                backgroundColor: "var(--status-miss-bg)",
                color: "var(--status-miss-fg)",
              }}
            >
              {retryError}
            </div>
          )}

          <div className="flex flex-wrap gap-3">
            <button
              type="button"
              onClick={handleRetry}
              disabled={retrying}
              className="inline-flex h-11 items-center justify-center gap-2 rounded-[4px] bg-[var(--brand-accent)] px-5 text-[15px] font-semibold text-[var(--brand-accent-ink)] hover:bg-[var(--brand-accent-hover)] disabled:opacity-60 cursor-pointer"
            >
              <RefreshCw className="size-4" aria-hidden="true" />
              <span>{retrying ? "Retrying…" : "Retry analysis"}</span>
            </button>
            <Link
              href="/history"
              className="inline-flex h-11 items-center justify-center rounded-[4px] bg-[var(--bg)] px-5 text-[15px] font-medium text-[var(--ink)] hover:bg-[var(--surface-raised)]"
            >
              Back to history
            </Link>
          </div>
        </div>

        {transcript.length > 0 && renderTranscriptSection()}
      </div>
    );
  }

  const report: Report = envelope.report;
  const { headline } = report;
  const reqById = new Map(report.requirements.map((r) => [r.req_id, r]));

  return (
    <div className="space-y-10">
      {/* Header & Honest Headline (ZERO 0-100 score!) */}
      <section className="rounded-[8px] bg-[var(--surface)] p-6 sm:p-8 space-y-5">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="space-y-2">
            <h1 className="text-[28px] sm:text-[38px] font-semibold tracking-[-0.035em] leading-[1.08] text-[var(--ink)] tabular-nums">
              {formatHeadline(headline)}
            </h1>
            {roleTitle && (
              <p className="text-[15px] font-medium text-[var(--muted-ink)]">
                {roleTitle}
              </p>
            )}
          </div>

          <div className="flex flex-wrap gap-2">
            <a
              href="#transcript-section"
              className="inline-flex h-10 items-center justify-center rounded-[4px] bg-[var(--bg)] px-4 text-[14px] font-medium text-[var(--ink)] hover:bg-[var(--surface-raised)]"
            >
              Jump to transcript
            </a>
            <Link
              href="/setup"
              className="inline-flex h-10 items-center justify-center rounded-[4px] bg-[var(--brand-accent)] px-4 text-[14px] font-semibold text-[var(--brand-accent-ink)] hover:bg-[var(--brand-accent-hover)]"
            >
              Practice again
            </Link>
          </div>
        </div>

        {/* Plain count strip — no percentage or 0-100 vanity score */}
        <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 pt-1">
          {[
            {
              label: "Demonstrated",
              value: headline.demonstrated,
              style: {
                backgroundColor: "var(--status-demo-bg)",
                color: "var(--status-demo-fg)",
              },
            },
            {
              label: "Partial",
              value: headline.partial,
              style: {
                backgroundColor: "var(--status-partial-bg)",
                color: "var(--status-partial-fg)",
              },
            },
            {
              label: "Not demonstrated",
              value: headline.not_demonstrated,
              style: {
                backgroundColor: "var(--status-miss-bg)",
                color: "var(--status-miss-fg)",
              },
            },
            {
              label: "Not assessed",
              value: headline.not_assessed,
              style: {
                backgroundColor: "var(--status-na-bg)",
                color: "var(--status-na-fg)",
              },
            },
          ].map((tile) => (
            <div
              key={tile.label}
              className="rounded-[6px] bg-[var(--bg)] p-4 flex items-baseline justify-between gap-2"
            >
              <span className="text-[13px] font-medium text-[var(--muted-ink)]">
                {tile.label}
              </span>
              <span
                className="rounded-[3px] px-2.5 py-0.5 text-[18px] font-semibold tabular-nums"
                style={tile.style}
              >
                {tile.value}
              </span>
            </div>
          ))}
        </div>
      </section>

      {/* Per-requirement JD-fit rows */}
      <section aria-labelledby="jd-fit-heading" className="space-y-4">
        <div className="flex flex-wrap items-baseline justify-between gap-2">
          <h2
            id="jd-fit-heading"
            className="text-[24px] font-semibold text-[var(--ink)]"
          >
            JD-fit breakdown
          </h2>
          <p className="text-[13px] text-[var(--muted-ink)]">
            Levels (1–4) are practice judgements computed from four binary
            checks, not hiring scores.
          </p>
        </div>

        <div className="space-y-3">
          {report.requirements.map((req) => {
            const badge = statusBadgeMeta(req.status);
            // Collect unique quotes across checks
            const quotes: Quote[] = [];
            const seen = new Set<string>();
            for (const chk of req.checks) {
              for (const q of chk.evidence) {
                const key = `${q.turn_seq}:${q.text}`;
                if (!seen.has(key)) {
                  seen.add(key);
                  quotes.push(q);
                }
              }
            }

            return (
              <article
                key={req.req_id}
                className="rounded-[8px] bg-[var(--surface)] p-5 sm:p-6 space-y-4"
              >
                <div className="flex flex-col sm:flex-row sm:items-start justify-between gap-3">
                  <div className="space-y-1">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="rounded-[3px] bg-[var(--bg)] px-2 py-0.5 text-[12px] font-medium text-[var(--muted-ink)]">
                        {req.priority === "must" ? "Must-have" : "Nice-to-have"}
                      </span>
                      <span className="text-[13px] text-[var(--muted-ink)] tabular-nums">
                        {req.level !== null
                          ? `Level ${req.level} · practice judgement`
                          : "Unassessed"}
                      </span>
                    </div>
                    <h3 className="text-[18px] font-semibold text-[var(--ink)] leading-[1.3]">
                      {req.text}
                    </h3>
                  </div>

                  <span
                    className="inline-flex shrink-0 self-start rounded-[3px] px-3 py-1 text-[13px] font-semibold"
                    style={badge.style}
                  >
                    {badge.label}
                  </span>
                </div>

                {/* 4 binary evidence checks */}
                <div className="flex flex-wrap gap-2">
                  {req.checks.map((chk) => (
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
                      <span>{CHECK_LABELS[chk.name]}</span>
                    </span>
                  ))}
                </div>

                {req.strength_note && (
                  <p className="text-[15px] leading-[1.55] text-[var(--ink)]">
                    {req.strength_note}
                  </p>
                )}

                {req.gap_note && (
                  <p className="text-[15px] leading-[1.55] text-[var(--muted-ink)]">
                    {req.gap_note}
                  </p>
                )}

                {quotes.length > 0 && (
                  <div className="grid grid-cols-1 md:grid-cols-2 gap-2.5">
                    {quotes.slice(0, 2).map((q) => (
                      <QuoteSpanLink
                        key={`${q.turn_seq}:${q.start}:${q.end}`}
                        quote={q}
                        onJump={jumpToTurn}
                      />
                    ))}
                  </div>
                )}
              </article>
            );
          })}
        </div>
      </section>

      {/* Top Strengths + Top Gaps */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
        {/* Top strengths */}
        <section
          aria-labelledby="strengths-heading"
          className="lg:col-span-5 space-y-4"
        >
          <h2
            id="strengths-heading"
            className="text-[22px] font-semibold text-[var(--ink)]"
          >
            Top strengths
          </h2>

          {report.strengths.length === 0 ? (
            <div className="rounded-[6px] bg-[var(--surface)] p-5 text-[14px] text-[var(--muted-ink)]">
              No verified strength quotes were recorded in this session.
            </div>
          ) : (
            <div className="space-y-3">
              {report.strengths.map((s, idx) => {
                const req = reqById.get(s.req_id);
                return (
                  <article
                    key={`${s.req_id}-${idx}`}
                    className="rounded-[8px] bg-[var(--surface)] p-5 space-y-3"
                  >
                    {req && (
                      <p className="text-[13px] font-medium text-[var(--muted-ink)]">
                        {req.text}
                      </p>
                    )}
                    <p className="text-[15px] leading-[1.55] text-[var(--ink)]">
                      {s.note}
                    </p>
                    <QuoteSpanLink quote={s.quote} onJump={jumpToTurn} />
                  </article>
                );
              })}
            </div>
          )}
        </section>

        {/* Top gaps: what you said -> what was missing -> stronger-answer outline -> 2-minute drill */}
        <section
          aria-labelledby="gaps-heading"
          className="lg:col-span-7 space-y-4"
        >
          <h2
            id="gaps-heading"
            className="text-[22px] font-semibold text-[var(--ink)]"
          >
            Top gaps & 2-minute drills
          </h2>

          {report.gaps.length === 0 ? (
            <div className="rounded-[6px] bg-[var(--surface)] p-5 text-[14px] text-[var(--muted-ink)]">
              No priority gaps flagged for the requirements covered in this
              session.
            </div>
          ) : (
            <div className="space-y-4">
              {report.gaps.map((g, idx) => {
                const req = reqById.get(g.req_id);
                return (
                  <article
                    key={`${g.req_id}-${idx}`}
                    className="rounded-[8px] bg-[var(--surface)] p-5 sm:p-6 space-y-4"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <h3 className="text-[17px] font-semibold text-[var(--ink)]">
                        {req?.text || g.req_id}
                      </h3>
                      <span
                        className="rounded-[3px] px-2.5 py-0.5 text-[12px] font-semibold"
                        style={{
                          backgroundColor: "var(--status-partial-bg)",
                          color: "var(--status-partial-fg)",
                        }}
                      >
                        Missing: {CHECK_LABELS[g.missing_check]}
                      </span>
                    </div>

                    <div className="space-y-3 text-[14px]">
                      <div>
                        <p className="text-[12px] font-semibold text-[var(--muted-ink)] mb-1.5">
                          What you said
                        </p>
                        {g.said ? (
                          <QuoteSpanLink quote={g.said} onJump={jumpToTurn} />
                        ) : (
                          <p className="rounded-[4px] bg-[var(--bg)] p-3 text-[var(--muted-ink)]">
                            No verified candidate quote addressed this check.
                          </p>
                        )}
                      </div>

                      <div>
                        <p className="text-[12px] font-semibold text-[var(--muted-ink)] mb-1">
                          Stronger-answer outline
                        </p>
                        <p className="text-[15px] leading-[1.55] text-[var(--ink)]">
                          {g.outline}
                        </p>
                      </div>

                      <div className="rounded-[6px] bg-[var(--bg)] p-4">
                        <p className="inline-flex items-center rounded-[3px] bg-[var(--brand-accent)] text-[var(--brand-accent-ink)] px-2 py-0.5 text-[12px] font-semibold mb-2">
                          2-minute drill
                        </p>
                        <p className="text-[14px] leading-[1.55] text-[var(--ink)]">
                          {g.drill}
                        </p>
                      </div>
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </section>
      </div>

      {/* Delivery metrics & Latency p50/p90 */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-6">
        <section
          aria-labelledby="delivery-heading"
          className="lg:col-span-8 rounded-[8px] bg-[var(--surface)] p-5 sm:p-6 space-y-4"
        >
          <h2
            id="delivery-heading"
            className="text-[18px] font-semibold text-[var(--ink)]"
          >
            Spoken delivery
          </h2>
          <div className="grid grid-cols-2 sm:grid-cols-3 gap-3 tabular-nums">
            <div className="rounded-[6px] bg-[var(--bg)] p-3.5">
              <p className="text-[12px] text-[var(--muted-ink)]">Speaking pace</p>
              <p className="mt-1 text-[20px] font-semibold text-[var(--ink)]">
                {report.delivery.words_per_minute !== null
                  ? `${Math.round(report.delivery.words_per_minute)} wpm`
                  : "—"}
              </p>
            </div>
            <div className="rounded-[6px] bg-[var(--bg)] p-3.5">
              <p className="text-[12px] text-[var(--muted-ink)]">Your talk share</p>
              <p className="mt-1 text-[20px] font-semibold text-[var(--ink)]">
                {report.delivery.talk_ratio !== null
                  ? `${Math.round(report.delivery.talk_ratio * 100)}%`
                  : "—"}
              </p>
            </div>
            <div className="rounded-[6px] bg-[var(--bg)] p-3.5">
              <p className="text-[12px] text-[var(--muted-ink)]">Avg reply delay</p>
              <p className="mt-1 text-[20px] font-semibold text-[var(--ink)]">
                {report.delivery.avg_response_delay_s !== null
                  ? `${report.delivery.avg_response_delay_s.toFixed(1)} s`
                  : "—"}
              </p>
            </div>
            <div className="rounded-[6px] bg-[var(--bg)] p-3.5">
              <p className="text-[12px] text-[var(--muted-ink)]">Longest answer</p>
              <p className="mt-1 text-[20px] font-semibold text-[var(--ink)]">
                {report.delivery.longest_answer_s !== null
                  ? `${Math.round(report.delivery.longest_answer_s)} s`
                  : "—"}
              </p>
            </div>
            <div className="rounded-[6px] bg-[var(--bg)] p-3.5">
              <p className="text-[12px] text-[var(--muted-ink)]">Answers</p>
              <p className="mt-1 text-[20px] font-semibold text-[var(--ink)]">
                {report.delivery.answers}
              </p>
            </div>
            <div className="rounded-[6px] bg-[var(--bg)] p-3.5">
              <p className="text-[12px] text-[var(--muted-ink)]">Interruptions</p>
              <p className="mt-1 text-[20px] font-semibold text-[var(--ink)]">
                {report.delivery.interruptions}
              </p>
            </div>
          </div>
        </section>

        <section
          aria-labelledby="latency-heading"
          className="lg:col-span-4 rounded-[8px] bg-[var(--surface)] p-5 sm:p-6 space-y-4"
        >
          <div className="flex items-center gap-2">
            <Clock
              className="size-4 text-[var(--brand-accent)]"
              aria-hidden="true"
            />
            <h2
              id="latency-heading"
              className="text-[18px] font-semibold text-[var(--ink)]"
            >
              Turn latency
            </h2>
          </div>
          <div className="grid grid-cols-2 gap-3 tabular-nums">
            <div className="rounded-[6px] bg-[var(--bg)] p-3.5">
              <p className="text-[12px] text-[var(--muted-ink)]">Median (p50)</p>
              <p className="mt-1 text-[20px] font-semibold text-[var(--ink)]">
                {formatMs(report.latency.p50_ms)}
              </p>
            </div>
            <div className="rounded-[6px] bg-[var(--bg)] p-3.5">
              <p className="text-[12px] text-[var(--muted-ink)]">p90</p>
              <p className="mt-1 text-[20px] font-semibold text-[var(--ink)]">
                {formatMs(report.latency.p90_ms)}
              </p>
            </div>
          </div>
          <p className="text-[13px] text-[var(--muted-ink)] tabular-nums">
            {report.latency.n
              ? `Measured across ${report.latency.n} completed voice turns (single-clock browser ear-to-ear).`
              : "No live voice turn latency samples recorded."}
          </p>
        </section>
      </div>

      {/* Honesty notes from report.notes */}
      {report.notes.length > 0 && (
        <section
          aria-labelledby="honesty-notes-heading"
          className="rounded-[8px] bg-[var(--surface)] p-5 sm:p-6 space-y-3"
        >
          <div className="flex items-center gap-2">
            <Info
              className="size-4 text-[var(--brand-accent)]"
              aria-hidden="true"
            />
            <h2
              id="honesty-notes-heading"
              className="text-[17px] font-semibold text-[var(--ink)]"
            >
              Method & honesty notes
            </h2>
          </div>
          <ul className="space-y-2 text-[14px] leading-[1.55] text-[var(--muted-ink)] list-disc pl-5">
            {report.notes.map((note, idx) => (
              <li key={idx}>{note}</li>
            ))}
          </ul>
          <p className="text-[12px] text-[var(--muted-ink)] pt-1 tabular-nums">
            {report.verified_ratio !== null
              ? `Verified quotes: ${Math.round(report.verified_ratio * 100)}%`
              : null}
            {report.model ? ` · Assessor: ${report.model}` : ""}
            {report.prompt_version ? ` (${report.prompt_version})` : ""}
          </p>
        </section>
      )}

      {/* Full transcript view (GET /api/sessions/{id}/transcript) */}
      {renderTranscriptSection()}
    </div>
  );
}
