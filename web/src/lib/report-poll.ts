import type { ReportEnvelope } from "./api";

export const REPORT_POLL_INTERVAL_MS = 2_500;
export const REPORT_POLL_LIMIT_MS = 180_000;

export type ReportPollState = "building" | "ready" | "retryable" | "failed";

/** What the report page shows after a poll; only "building" keeps polling. */
export function reportPollState(
  envelope: ReportEnvelope,
  elapsedMs: number
): ReportPollState {
  if (envelope.status === "ready" && envelope.report) return "ready";
  if (envelope.status === "failed" || envelope.status === "ready") return "failed";
  if (envelope.error !== null || elapsedMs >= REPORT_POLL_LIMIT_MS) return "retryable";
  return "building";
}

const FAILURE_MESSAGES: Record<string, string> = {
  timeout:
    "The feedback model took too long to answer. Your transcript is preserved — retry in a minute.",
  content_filter:
    "The feedback model declined to assess this interview. Your transcript is preserved — you can retry safely.",
};

const GENERIC_FAILURE =
  "The feedback pass did not finish. Your transcript is preserved — you can retry safely.";

/** User-facing sentence for a failed report's stored error code. */
export function reportFailureMessage(code: string | null): string {
  return (code && FAILURE_MESSAGES[code]) || GENERIC_FAILURE;
}

export interface ReportPollDeps {
  fetchReport: (signal: AbortSignal) => Promise<ReportEnvelope>;
  onResult: (envelope: ReportEnvelope, state: ReportPollState) => void;
  onError: (err: unknown) => void;
  now?: () => number;
  setTimer?: (fn: () => void, ms: number) => unknown;
  clearTimer?: (handle: unknown) => void;
}

export interface ReportRetryDeps {
  retry: () => Promise<void>;
  isMounted: () => boolean;
  onQueued: () => void;
  onError: (err: unknown) => void;
}

/** Queue a report retry; errors go to inline retryError without replacing the Retry view. */
export async function requestReportRetry(deps: ReportRetryDeps): Promise<void> {
  try {
    await deps.retry();
    if (!deps.isMounted()) return;
    deps.onQueued();
  } catch (err) {
    if (!deps.isMounted()) return;
    deps.onError(err);
  }
}

/** Poll until the report stops building; returns a stop function, usable immediately. */
export function startReportPoll(deps: ReportPollDeps): () => void {
  const now = deps.now ?? Date.now;
  const setTimer = deps.setTimer ?? ((fn: () => void, ms: number) => setTimeout(fn, ms));
  const clearTimer =
    deps.clearTimer ?? ((handle: unknown) => clearTimeout(handle as ReturnType<typeof setTimeout>));
  const controller = new AbortController();
  const startedAt = now();
  let stopped = false;
  let timer: unknown = null;

  async function tick(): Promise<void> {
    timer = null;
    try {
      const envelope = await deps.fetchReport(controller.signal);
      if (stopped) return;
      const state = reportPollState(envelope, now() - startedAt);
      deps.onResult(envelope, state);
      if (state === "building") timer = setTimer(tick, REPORT_POLL_INTERVAL_MS);
    } catch (err) {
      if (stopped) return;
      if (err instanceof DOMException && err.name === "AbortError") return;
      deps.onError(err);
    }
  }

  void tick();
  return () => {
    stopped = true;
    if (timer !== null) clearTimer(timer);
    controller.abort();
  };
}
