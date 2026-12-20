import type { SessionStatus } from "./api";
import type { Report } from "./protocol";

export type SessionLanding =
  | "planning"
  | "plan_preview"
  | "preflight"
  | "resume_gate"
  | "report"
  | "failed"
  | "abandoned";

export type HistoryAction = "report" | "resume" | "continue_setup" | "details";

export interface HistoryEntryView {
  label: string;
  tone: "done" | "active" | "failed" | "neutral";
  action: HistoryAction;
}

export function formatHeadline(headline: Report["headline"] | null): string | null {
  if (!headline) return null;
  return `Demonstrated ${headline.demonstrated} of ${headline.total} requirements · ${headline.not_assessed} not assessed`;
}

/** Which step of the session page a freshly loaded session opens on. */
export function sessionLanding(
  status: SessionStatus,
  recordingConsent: boolean
): SessionLanding {
  switch (status) {
    case "draft":
      return "planning";
    case "consented":
      return recordingConsent ? "preflight" : "plan_preview";
    case "live":
    case "paused":
      return "resume_gate";
    case "analyzing":
    case "ready":
      return "report";
    case "failed":
      return "failed";
    case "abandoned":
      return "abandoned";
    default:
      return "plan_preview";
  }
}

/** Next step from Plan Preview: skip re-asking consent once already recorded. */
export function planPreviewNextStep(
  recordingConsent: boolean
): "consent" | "preflight" {
  return recordingConsent ? "preflight" : "consent";
}

export function historyEntry(status: SessionStatus): HistoryEntryView {
  switch (status) {
    case "live":
      return { label: "Live", tone: "active", action: "resume" };
    case "paused":
      return { label: "Paused", tone: "active", action: "resume" };
    case "analyzing":
      return { label: "Analyzing", tone: "active", action: "report" };
    case "ready":
      return { label: "Completed", tone: "done", action: "report" };
    case "abandoned":
      return { label: "Ended", tone: "neutral", action: "report" };
    case "failed":
      return { label: "Failed", tone: "failed", action: "details" };
    case "draft":
      return { label: "In setup", tone: "neutral", action: "continue_setup" };
    default:
      return { label: "Planned", tone: "neutral", action: "continue_setup" };
  }
}
