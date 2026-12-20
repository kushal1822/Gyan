"use client";

import * as React from "react";
import Link from "next/link";
import { useRouter, useSearchParams } from "next/navigation";
import {
  AlertCircle,
  ArrowRight,
  Clock,
  FileCheck2,
  Play,
  Trash2,
} from "lucide-react";
import {
  ApiError,
  createSampleSession,
  deleteAllHistory,
  deleteSession,
  getHistory,
  type HistoryItem,
} from "@/lib/api";
import { FIXTURE_HISTORY } from "@/lib/interview-mock/fixtures";
import {
  formatHeadline,
  historyEntry,
  type HistoryEntryView,
} from "@/lib/session-status";
import { Button } from "@/components/ui/button";
import { Skeleton } from "@/components/ui/skeleton";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
  AlertDialogTrigger,
} from "@/components/ui/alert-dialog";

function formatDate(iso: string): string {
  try {
    const d = new Date(iso);
    return new Intl.DateTimeFormat("en", {
      month: "short",
      day: "numeric",
      hour: "2-digit",
      minute: "2-digit",
    }).format(d);
  } catch {
    return iso;
  }
}

function formatDuration(seconds: number | null): string {
  if (seconds === null || seconds < 0) return "—";
  const m = Math.floor(seconds / 60);
  const s = Math.floor(seconds % 60);
  return `${m}:${String(s).padStart(2, "0")}`;
}

const CHIP_STYLES: Record<HistoryEntryView["tone"], React.CSSProperties> = {
  done: {
    backgroundColor: "var(--status-demo-bg)",
    color: "var(--status-demo-fg)",
  },
  active: {
    backgroundColor: "var(--status-partial-bg)",
    color: "var(--status-partial-fg)",
  },
  failed: {
    backgroundColor: "var(--status-miss-bg)",
    color: "var(--status-miss-fg)",
  },
  neutral: {
    backgroundColor: "var(--status-na-bg)",
    color: "var(--status-na-fg)",
  },
};

const ACTION_LABELS: Record<HistoryEntryView["action"], string> = {
  report: "Open report",
  resume: "Resume",
  continue_setup: "Continue setup",
  details: "View details",
};

export function HistoryView() {
  const router = useRouter();
  const searchParams = useSearchParams();
  const mockParam = searchParams.get("mock");

  const [items, setItems] = React.useState<HistoryItem[]>(() =>
    mockParam === "1" ? FIXTURE_HISTORY : []
  );
  const [loading, setLoading] = React.useState(
    () => mockParam !== "1" && mockParam !== "empty"
  );
  const [error, setError] = React.useState<string | null>(null);
  const [busyId, setBusyId] = React.useState<string | null>(null);
  const [deletingAll, setDeletingAll] = React.useState(false);
  const [sampleLoading, setSampleLoading] = React.useState(false);

  const loadHistory = React.useCallback(async (signal?: AbortSignal) => {
    if (mockParam === "1") {
      setItems(FIXTURE_HISTORY);
      setLoading(false);
      setError(null);
      return;
    }
    if (mockParam === "empty") {
      setItems([]);
      setLoading(false);
      setError(null);
      return;
    }

    setLoading(true);
    setError(null);
    try {
      const res = await getHistory(signal);
      setItems(res.sessions ?? []);
    } catch (err) {
      if (err instanceof DOMException && err.name === "AbortError") return;
      setError(
        err instanceof ApiError
          ? err.message
          : "Could not load your session history. The voice server may still be waking up."
      );
    } finally {
      setLoading(false);
    }
  }, [mockParam]);

  React.useEffect(() => {
    if (mockParam === "1" || mockParam === "empty") return;
    const controller = new AbortController();
    getHistory(controller.signal)
      .then((res) => {
        setItems(res.sessions ?? []);
        setError(null);
        setLoading(false);
      })
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setError(
          err instanceof ApiError
            ? err.message
            : "Could not load your session history. The voice server may still be waking up."
        );
        setLoading(false);
      });
    return () => controller.abort();
  }, [mockParam]);

  async function handleDeleteOne(id: string) {
    setBusyId(id);
    setError(null);
    try {
      if (mockParam !== "1") {
        await deleteSession(id);
      }
      setItems((prev) => prev.filter((item) => item.id !== id));
    } catch (err) {
      setError(
        err instanceof ApiError ? err.message : "Could not delete this session."
      );
    } finally {
      setBusyId(null);
    }
  }

  async function handleDeleteAll() {
    setDeletingAll(true);
    setError(null);
    try {
      if (mockParam !== "1") {
        await deleteAllHistory();
      }
      setItems([]);
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : "Could not delete session history."
      );
    } finally {
      setDeletingAll(false);
    }
  }

  async function handleSampleStart() {
    if (sampleLoading) return;
    setSampleLoading(true);
    setError(null);
    try {
      const created = await createSampleSession();
      router.push(`/s/${encodeURIComponent(created.id)}`);
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.message
          : "Could not start the sample interview."
      );
      setSampleLoading(false);
    }
  }

  return (
    <div className="space-y-8">
      <div className="flex flex-col sm:flex-row sm:items-end justify-between gap-4">
        <div>
          <h1 className="text-[32px] sm:text-[40px] font-semibold tracking-[-0.035em] leading-[1.05] text-[var(--ink)]">
            Session history
          </h1>
          <p className="mt-2 text-[16px] text-[var(--muted-ink)] max-w-[56ch]">
            Sessions created in this browser, keyed to your local owner key.
            Transcripts expire after 30 days and can be deleted anytime.
          </p>
        </div>

        {items.length > 0 && (
          <AlertDialog>
            <AlertDialogTrigger asChild>
              <button
                type="button"
                disabled={deletingAll}
                style={{
                  backgroundColor: "var(--status-miss-bg)",
                  color: "var(--status-miss-fg)",
                }}
                className="inline-flex h-10 items-center justify-center rounded-[4px] px-4 text-[14px] font-semibold self-start sm:self-auto transition-opacity hover:opacity-90 disabled:opacity-50 cursor-pointer"
              >
                <Trash2 className="size-4 mr-1.5" aria-hidden="true" />
                {deletingAll ? "Deleting…" : "Delete all history"}
              </button>
            </AlertDialogTrigger>
            <AlertDialogContent className="bg-[var(--surface-raised)] border-[var(--border)]">
              <AlertDialogHeader>
                <AlertDialogTitle>Delete all sessions?</AlertDialogTitle>
                <AlertDialogDescription>
                  This permanently deletes every interview plan, transcript, and
                  JD-fit report tied to this browser’s owner key. This cannot be
                  undone.
                </AlertDialogDescription>
              </AlertDialogHeader>
              <AlertDialogFooter>
                <AlertDialogCancel className="cursor-pointer">
                  Cancel
                </AlertDialogCancel>
                <AlertDialogAction
                  variant="destructive"
                  onClick={handleDeleteAll}
                  style={{
                    backgroundColor: "var(--status-miss-bg)",
                    color: "var(--status-miss-fg)",
                  }}
                  className="rounded-[4px] font-semibold hover:opacity-90 cursor-pointer"
                >
                  Delete all
                </AlertDialogAction>
              </AlertDialogFooter>
            </AlertDialogContent>
          </AlertDialog>
        )}
      </div>

      {error && (
        <div
          role="alert"
          className="rounded-[6px] p-4 flex flex-wrap items-center justify-between gap-3 text-[14px]"
          style={{
            backgroundColor: "var(--status-miss-bg)",
            color: "var(--status-miss-fg)",
          }}
        >
          <div className="flex items-start gap-2.5">
            <AlertCircle className="size-4 mt-0.5 shrink-0" aria-hidden="true" />
            <span>{error}</span>
          </div>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={() => void loadHistory()}
            className="bg-[var(--bg)] text-[var(--ink)] cursor-pointer"
          >
            Retry
          </Button>
        </div>
      )}

      {loading ? (
        <div className="space-y-3" aria-label="Loading sessions">
          {[1, 2, 3].map((k) => (
            <Skeleton
              key={k}
              className="h-24 w-full rounded-[6px] bg-[var(--surface)]"
            />
          ))}
        </div>
      ) : items.length === 0 ? (
        <div className="rounded-[8px] bg-[var(--surface)] p-8 sm:p-12 text-center space-y-5">
          <div className="space-y-2 max-w-[44ch] mx-auto">
            <h2 className="text-[22px] font-semibold text-[var(--ink)]">
              No interviews saved in this browser yet
            </h2>
            <p className="text-[15px] text-[var(--muted-ink)]">
              Gyan uses a random key stored in your browser instead of a login.
              Start with the bundled sample persona or upload your own résumé.
            </p>
          </div>
          <div className="flex flex-col sm:flex-row items-center justify-center gap-3 pt-1">
            <button
              type="button"
              onClick={handleSampleStart}
              disabled={sampleLoading}
              className="inline-flex h-11 w-full sm:w-auto items-center justify-center gap-2 rounded-[4px] bg-[var(--brand-accent)] px-5 text-[15px] font-semibold text-[var(--brand-accent-ink)] hover:bg-[var(--brand-accent-hover)] cursor-pointer disabled:opacity-60"
            >
              <span>
                {sampleLoading ? "Opening sample…" : "Try the sample interview"}
              </span>
              <ArrowRight className="size-4" aria-hidden="true" />
            </button>
            <Link
              href="/setup"
              className="inline-flex h-11 w-full sm:w-auto items-center justify-center rounded-[4px] bg-[var(--bg)] px-5 text-[15px] font-medium text-[var(--ink)] hover:bg-[var(--surface-raised)]"
            >
              Use my résumé
            </Link>
          </div>
        </div>
      ) : (
        <div className="space-y-3">
          {items.map((item) => {
            const entry = historyEntry(item.status);
            const isResumable = entry.action === "resume";
            const isEnded = entry.action === "report";
            const primaryHref = isEnded
              ? `/s/${encodeURIComponent(item.id)}/report`
              : `/s/${encodeURIComponent(item.id)}`;
            const headline = formatHeadline(item.headline);

            return (
              <article
                key={item.id}
                className="rounded-[6px] bg-[var(--surface)] p-5 flex flex-col md:flex-row md:items-center justify-between gap-4"
              >
                <div className="min-w-0 space-y-1.5">
                  <div className="flex flex-wrap items-center gap-2.5">
                    <h2 className="text-[18px] font-semibold text-[var(--ink)] leading-[1.3]">
                      {item.role_title || "Untitled interview session"}
                    </h2>
                    <span
                      className="inline-flex items-center rounded-[3px] px-2.5 py-0.5 text-[12px] font-semibold"
                      style={CHIP_STYLES[entry.tone]}
                    >
                      {entry.label}
                    </span>
                  </div>

                  <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[13px] text-[var(--muted-ink)] tabular-nums">
                    <span>{formatDate(item.created_at)}</span>
                    <span className="inline-flex items-center gap-1">
                      <Clock className="size-3.5" aria-hidden="true" />
                      {formatDuration(item.duration_s)}
                    </span>
                  </div>

                  {headline && (
                    <p className="text-[14px] font-medium text-[var(--ink)] pt-0.5">
                      {headline}
                    </p>
                  )}
                </div>

                <div className="flex items-center gap-2.5 shrink-0">
                  <Link
                    href={primaryHref}
                    className={`inline-flex h-10 items-center justify-center gap-1.5 rounded-[4px] px-4 text-[14px] font-semibold transition-colors ${
                      isResumable
                        ? "bg-[var(--brand-accent)] text-[var(--brand-accent-ink)] hover:bg-[var(--brand-accent-hover)]"
                        : "bg-[var(--bg)] text-[var(--ink)] hover:bg-[var(--surface-raised)]"
                    }`}
                  >
                    {isEnded ? (
                      <FileCheck2 className="size-4" aria-hidden="true" />
                    ) : entry.action === "details" ? (
                      <AlertCircle className="size-4" aria-hidden="true" />
                    ) : (
                      <Play className="size-3.5" aria-hidden="true" />
                    )}
                    <span>{ACTION_LABELS[entry.action]}</span>
                  </Link>

                  <AlertDialog>
                    <AlertDialogTrigger asChild>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon"
                        disabled={busyId === item.id}
                        aria-label={`Delete session ${item.role_title || item.id}`}
                        className="h-10 w-10 rounded-[4px] text-[var(--muted-ink)] hover:text-[var(--destructive)] cursor-pointer"
                      >
                        <Trash2 className="size-4" aria-hidden="true" />
                      </Button>
                    </AlertDialogTrigger>
                    <AlertDialogContent className="bg-[var(--surface-raised)] border-[var(--border)]">
                      <AlertDialogHeader>
                        <AlertDialogTitle>Delete this session?</AlertDialogTitle>
                        <AlertDialogDescription>
                          This permanently deletes “
                          {item.role_title || "this session"}”, its transcript,
                          and its feedback report.
                        </AlertDialogDescription>
                      </AlertDialogHeader>
                      <AlertDialogFooter>
                        <AlertDialogCancel className="cursor-pointer">
                          Cancel
                        </AlertDialogCancel>
                        <AlertDialogAction
                          variant="destructive"
                          onClick={() => void handleDeleteOne(item.id)}
                          style={{
                            backgroundColor: "var(--status-miss-bg)",
                            color: "var(--status-miss-fg)",
                          }}
                          className="rounded-[4px] font-semibold hover:opacity-90 cursor-pointer"
                        >
                          Delete
                        </AlertDialogAction>
                      </AlertDialogFooter>
                    </AlertDialogContent>
                  </AlertDialog>
                </div>
              </article>
            );
          })}
        </div>
      )}
    </div>
  );
}
