"use client";

import * as React from "react";
import { useRouter } from "next/navigation";
import { ThinkingOrb } from "thinking-orbs";
import {
  AlertTriangle,
  Check,
  Hand,
  Headphones,
  Keyboard,
  PhoneOff,
  Radio,
  Send,
  WifiOff,
} from "lucide-react";
import type { Caption, EchoMode, UseInterviewResult } from "@/lib/protocol";
import { useTheme } from "@/components/theme-provider";
import { InterviewerOrb } from "@/components/interviewer-orb";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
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

interface LiveRoomProps {
  sessionId: string;
  roleTitle: string | null;
  echoMode: EchoMode;
  interview: UseInterviewResult;
}

function formatClock(seconds: number): string {
  const safe = Math.max(0, Math.floor(seconds));
  const m = Math.floor(safe / 60);
  const s = safe % 60;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
}

/**
 * Merge candidate segments sharing the same seq, while keeping chronological order.
 * Protocol guarantees candidate captions arrive per segment and re-send merged turn text.
 */
function mergeCaptions(raw: Caption[]): Caption[] {
  const out: Caption[] = [];
  const indexByKey = new Map<string, number>();

  for (const item of raw) {
    const key = `${item.role}:${item.seq}`;
    const existingIdx = indexByKey.get(key);
    if (existingIdx !== undefined) {
      out[existingIdx] = item;
    } else {
      indexByKey.set(key, out.length);
      out.push(item);
    }
  }
  return out;
}

function formatLatency(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "—";
  if (ms >= 1000) return `${(ms / 1000).toFixed(2)} s`;
  return `${Math.round(ms)} ms`;
}

export function LiveRoom({
  sessionId,
  roleTitle,
  echoMode,
  interview,
}: LiveRoomProps) {
  const router = useRouter();
  const { theme } = useTheme();

  const [typedOpen, setTypedOpen] = React.useState(false);
  const [typedValue, setTypedValue] = React.useState("");
  const captionsLogRef = React.useRef<HTMLDivElement>(null);

  const mergedCaptions = React.useMemo(
    () => mergeCaptions(interview.captions),
    [interview.captions]
  );
  const lastCaptionText =
    mergedCaptions.length > 0
      ? mergedCaptions[mergedCaptions.length - 1].text
      : "";
  const typedVisible = typedOpen || interview.notice?.code === "typed_mode";

  // Auto-scroll only the captions log container (never hijack window scroll on mobile)
  React.useEffect(() => {
    const el = captionsLogRef.current;
    if (el) {
      el.scrollTop = el.scrollHeight;
    }
  }, [mergedCaptions.length, lastCaptionText]);

  // Redirect to report as soon as ended
  React.useEffect(() => {
    if (interview.status === "ended" || interview.endedReportPath) {
      const target =
        interview.endedReportPath ||
        `/s/${encodeURIComponent(sessionId)}/report`;
      router.replace(target);
    }
  }, [interview.endedReportPath, interview.status, router, sessionId]);

  const lastMetric =
    interview.metrics.length > 0
      ? interview.metrics[interview.metrics.length - 1]
      : null;

  const remainingS = Math.max(
    0,
    interview.clock.limit_s - interview.clock.elapsed_s
  );
  const timeLow = interview.clock.limit_s > 0 && remainingS <= 90;

  const micGated =
    echoMode === "speakers" &&
    (interview.aiSpeaking ||
      interview.serverState === "speaking" ||
      interview.serverState === "greeting");

  const isRecording =
    interview.status === "live" &&
    interview.serverState !== "paused" &&
    interview.serverState !== "ending" &&
    !micGated;

  function handleSendTyped(e: React.FormEvent) {
    e.preventDefault();
    const clean = typedValue.trim();
    if (!clean) return;
    interview.sendText(clean.slice(0, 2000));
    setTypedValue("");
  }

  return (
    <div className="space-y-4">
      {/* Always-visible identity, recording, topic, clock, and latency HUD bar */}
      <div className="rounded-[8px] bg-[var(--surface)] px-4 py-3 flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-center gap-2.5">
          {/* Always-visible AI interviewer badge */}
          <span className="inline-flex items-center gap-1.5 rounded-[4px] bg-[var(--ink)] text-[var(--bg)] px-2.5 py-1 text-[13px] font-semibold">
            AI interviewer
          </span>

          {/* Always-visible recording indicator */}
          <span
            role="status"
            className="inline-flex items-center gap-1.5 rounded-[4px] px-2.5 py-1 text-[13px] font-semibold"
            style={
              isRecording
                ? {
                    backgroundColor: "var(--status-miss-bg)",
                    color: "var(--status-miss-fg)",
                  }
                : {
                    backgroundColor: "var(--bg)",
                    color: "var(--muted-ink)",
                  }
            }
          >
            <Radio
              className={`size-3.5 ${isRecording ? "motion-safe:animate-pulse" : ""}`}
              aria-hidden="true"
            />
            <span>
              {interview.status === "reconnecting"
                ? "Mic paused"
                : micGated
                  ? "Mic gated"
                  : isRecording
                    ? "Recording"
                    : "Standby"}
            </span>
          </span>

          {echoMode === "speakers" &&
            interview.notice?.code !== "headphones_recommended" && (
              <span
                className="inline-flex items-center gap-1.5 rounded-[4px] px-2.5 py-1 text-[12px] font-medium"
                style={{
                  backgroundColor: "var(--status-partial-bg)",
                  color: "var(--status-partial-fg)",
                }}
              >
                <Headphones className="size-3.5" aria-hidden="true" />
                <span>Speakers · headphones recommended</span>
              </span>
            )}
        </div>

        <div className="flex flex-wrap items-center gap-4 text-[14px] tabular-nums">
          {interview.topic && (
            <span className="text-[var(--ink)] font-medium">
              Topic {interview.topic.index}/{interview.topic.total}
              <span className="hidden sm:inline text-[var(--muted-ink)] font-normal">
                {" "}
                · {interview.topic.name}
              </span>
            </span>
          )}

          {/* Clock vs limit */}
          <span
            aria-label={`Elapsed time ${formatClock(interview.clock.elapsed_s)} of ${formatClock(interview.clock.limit_s)}`}
            className="rounded-[4px] px-2.5 py-1 font-semibold"
            style={
              timeLow
                ? {
                    backgroundColor: "var(--status-partial-bg)",
                    color: "var(--status-partial-fg)",
                  }
                : {
                    backgroundColor: "var(--bg)",
                    color: "var(--ink)",
                  }
            }
          >
            {formatClock(interview.clock.elapsed_s)} /{" "}
            {formatClock(interview.clock.limit_s)}
          </span>

          {/* Tiny Latency HUD (last turn ear-to-ear) */}
          <span
            title={
              lastMetric
                ? `Last turn ear-to-ear latency (${Object.entries(
                    lastMetric.spans
                  )
                    .map(([k, v]) => `${k}: ${v}`)
                    .join(", ")})`
                : "Ear-to-ear latency appears after the first turn"
            }
            className="text-[12px] text-[var(--muted-ink)]"
          >
            Turn:{" "}
            <strong className="text-[var(--ink)] font-medium">
              {formatLatency(lastMetric?.ear_to_ear_ms)}
            </strong>
          </span>
        </div>
      </div>

      <h1 className="text-[14px] font-medium tracking-normal text-[var(--muted-ink)] px-1">
        {roleTitle || "Live voice interview"}
        {interview.topic && (
          <span className="sm:hidden"> · {interview.topic.name}</span>
        )}
      </h1>

      {/* Reconnecting banner */}
      {interview.status === "reconnecting" && (
        <div
          role="alert"
          className="rounded-[6px] p-4 flex items-center justify-between gap-3 text-[14px] font-medium"
          style={{
            backgroundColor: "var(--status-partial-bg)",
            color: "var(--status-partial-fg)",
          }}
        >
          <div className="flex items-center gap-3">
            <WifiOff className="size-4 shrink-0" aria-hidden="true" />
            <span>
              Connection lost — reconnecting… Your transcript and clock are
              paused safely.
            </span>
          </div>
          <ThinkingOrb
            state="connecting"
            size={20}
            theme={theme}
            aria-hidden="true"
          />
        </div>
      )}

      {/* Protocol notice banner */}
      {interview.notice && (
        <div
          role="status"
          aria-live="polite"
          className="rounded-[6px] px-4 py-3 flex items-start gap-2.5 text-[14px]"
          style={{
            backgroundColor: "var(--status-partial-bg)",
            color: "var(--status-partial-fg)",
          }}
        >
          <AlertTriangle className="size-4 mt-0.5 shrink-0" aria-hidden="true" />
          <span>{interview.notice.message}</span>
        </div>
      )}

      {/* Error banner */}
      {interview.error && (
        <div
          role="alert"
          className="rounded-[6px] px-4 py-3 flex flex-wrap items-center justify-between gap-3 text-[14px]"
          style={{
            backgroundColor: "var(--status-miss-bg)",
            color: "var(--status-miss-fg)",
          }}
        >
          <span>{interview.error}</span>
          {interview.status !== "ended" && (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => void interview.resume()}
              className="bg-[var(--bg)] text-[var(--ink)] cursor-pointer"
            >
              Try reconnecting
            </Button>
          )}
        </div>
      )}

      {/* Main split: Orb stage + Live captions */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-4 items-stretch">
        {/* Orb stage */}
        <section
          aria-label="Interviewer status"
          className="lg:col-span-5 rounded-[8px] bg-[var(--surface)] p-5 flex flex-col justify-between"
        >
          <InterviewerOrb
            connectionStatus={interview.status}
            serverState={interview.serverState}
            micLevel={interview.micLevel}
            aiLevel={interview.aiLevel}
            userSpeaking={interview.userSpeaking}
            aiSpeaking={interview.aiSpeaking}
          />

          {/* Primary voice turn controls */}
          <div className="pt-4 border-t border-[var(--border)] space-y-3">
            {interview.status === "idle" && (
              <button
                type="button"
                onClick={() => void interview.start()}
                className="h-12 w-full rounded-[4px] bg-[var(--brand-accent)] text-[var(--brand-accent-ink)] px-4 text-[15px] font-semibold inline-flex items-center justify-center gap-2 hover:bg-[var(--brand-accent-hover)] transition-colors cursor-pointer"
              >
                <span>Start voice session</span>
              </button>
            )}

            <div className="grid grid-cols-2 gap-2.5">
              <button
                type="button"
                onClick={interview.doneSpeaking}
                disabled={
                  interview.status !== "live" ||
                  interview.aiSpeaking ||
                  interview.serverState === "thinking" ||
                  interview.serverState === "ending"
                }
                className="h-12 rounded-[4px] bg-[var(--brand-accent)] text-[var(--brand-accent-ink)] px-4 text-[15px] font-semibold inline-flex items-center justify-center gap-2 hover:bg-[var(--brand-accent-hover)] transition-colors disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer"
              >
                <Check className="size-4 shrink-0" aria-hidden="true" />
                <span>
                  Done<span className="pointer-coarse:hidden"> (Space)</span>
                </span>
              </button>

              <button
                type="button"
                onClick={interview.interrupt}
                disabled={interview.status !== "live" || !interview.aiSpeaking}
                className={`h-12 rounded-[4px] px-4 text-[15px] font-semibold inline-flex items-center justify-center gap-2 transition-colors disabled:opacity-40 disabled:cursor-not-allowed cursor-pointer ${
                  interview.aiSpeaking
                    ? "bg-[var(--ink)] text-[var(--bg)] hover:opacity-90"
                    : "bg-[var(--bg)] text-[var(--ink)] hover:bg-[var(--surface-raised)]"
                }`}
              >
                <Hand className="size-4 shrink-0" aria-hidden="true" />
                <span>Interrupt</span>
              </button>
            </div>

            <div className="flex items-center justify-between gap-2 pt-1">
              <button
                type="button"
                onClick={() => setTypedOpen((v) => !v)}
                aria-expanded={typedVisible}
                className="inline-flex min-h-10 items-center gap-1.5 rounded-[4px] px-2.5 py-2 text-[13px] font-medium text-[var(--muted-ink)] hover:text-[var(--ink)] hover:bg-[var(--bg)] cursor-pointer"
              >
                <Keyboard className="size-3.5" aria-hidden="true" />
                <span>
                  {typedVisible ? "Hide typed answer" : "Type answer instead"}
                </span>
              </button>

              <AlertDialog>
                <AlertDialogTrigger asChild>
                  <button
                    type="button"
                    className="inline-flex min-h-10 items-center gap-1.5 rounded-[4px] px-3 py-2 text-[13px] font-medium text-[var(--status-miss-fg)] hover:bg-[var(--status-miss-bg)] cursor-pointer"
                  >
                    <PhoneOff className="size-3.5" aria-hidden="true" />
                    <span>End interview</span>
                  </button>
                </AlertDialogTrigger>
                <AlertDialogContent className="bg-[var(--surface-raised)] border-[var(--border)]">
                  <AlertDialogHeader>
                    <AlertDialogTitle>End this interview now?</AlertDialogTitle>
                    <AlertDialogDescription>
                      Gyan will save everything you’ve said so far and build
                      your JD-fit report. Topics not reached will be marked Not
                      assessed.
                    </AlertDialogDescription>
                  </AlertDialogHeader>
                  <AlertDialogFooter>
                    <AlertDialogCancel className="cursor-pointer">
                      Keep talking
                    </AlertDialogCancel>
                    <AlertDialogAction
                      onClick={interview.end}
                      className="bg-[var(--brand-accent)] text-[var(--brand-accent-ink)] font-semibold hover:bg-[var(--brand-accent-hover)] cursor-pointer"
                    >
                      End & build report
                    </AlertDialogAction>
                  </AlertDialogFooter>
                </AlertDialogContent>
              </AlertDialog>
            </div>

            <p className="text-[12px] text-[var(--muted-ink)] pointer-coarse:hidden">
              Shortcut: press <kbd className="rounded bg-[var(--bg)] px-1.5 py-0.5 font-medium text-[var(--ink)]">Space</kbd> when done speaking, or while the AI speaks to interrupt.
            </p>
          </div>
        </section>

        {/* Live captions panel — aria-live region, plain text only */}
        <section
          aria-labelledby="live-captions-heading"
          className="lg:col-span-7 rounded-[8px] bg-[var(--surface)] p-5 flex flex-col min-h-[380px] max-h-[560px]"
        >
          <div className="flex items-center justify-between pb-3 border-b border-[var(--border)]">
            <h2
              id="live-captions-heading"
              className="text-[15px] font-semibold text-[var(--ink)]"
            >
              Live captions
            </h2>
            <span className="text-[12px] text-[var(--muted-ink)]">
              Updated live · as transcribed
            </span>
          </div>

          <div
            ref={captionsLogRef}
            role="log"
            aria-live="polite"
            aria-relevant="additions text"
            className="flex-1 overflow-y-auto py-4 space-y-3 pr-1"
          >
            {mergedCaptions.length === 0 ? (
              <p className="text-[14px] text-[var(--muted-ink)] py-8 text-center">
                Captions will appear here as soon as the AI interviewer greets
                you.
              </p>
            ) : (
              mergedCaptions.map((cap) => {
                const isInterviewer = cap.role === "interviewer";
                return (
                  <div
                    key={`${cap.role}:${cap.seq}`}
                    className={`rounded-[6px] p-4 ${
                      isInterviewer
                        ? "bg-[var(--bg)]"
                        : "bg-[var(--surface-raised)] border border-[var(--border)]"
                    }`}
                  >
                    <div className="flex items-center justify-between gap-2 text-[12px] text-[var(--muted-ink)]">
                      <span className="font-semibold text-[var(--ink)]">
                        {isInterviewer ? "Gyan · AI interviewer" : "You"}
                      </span>
                      <span>
                        {cap.final ? `Turn ${cap.seq}` : "speaking…"}
                      </span>
                    </div>
                    <p className="mt-1.5 text-[15px] leading-[1.55] text-[var(--ink)] whitespace-pre-wrap break-words">
                      {cap.text}
                    </p>
                  </div>
                );
              })
            )}
          </div>

          {/* Typed-answer fallback */}
          {typedVisible && (
            <form
              onSubmit={handleSendTyped}
              className="pt-3 border-t border-[var(--border)] space-y-2"
            >
              <label
                htmlFor="typed-answer-input"
                className="text-[13px] font-medium text-[var(--muted-ink)]"
              >
                Typed answer fallback (max 2,000 characters)
              </label>
              <div className="flex items-end gap-2">
                <Textarea
                  id="typed-answer-input"
                  value={typedValue}
                  onChange={(e) => setTypedValue(e.target.value.slice(0, 2000))}
                  placeholder="Type your response here if your microphone is unavailable…"
                  rows={2}
                  className="bg-[var(--bg)] text-[14px] rounded-[4px] min-h-[52px]"
                />
                <Button
                  type="submit"
                  disabled={
                    interview.status !== "live" || typedValue.trim().length === 0
                  }
                  className="h-12 px-4 rounded-[4px] bg-[var(--brand-accent)] text-[var(--brand-accent-ink)] font-semibold hover:bg-[var(--brand-accent-hover)] shrink-0 cursor-pointer"
                >
                  <Send className="size-4 mr-1.5" aria-hidden="true" />
                  Send
                </Button>
              </div>
              <p className="text-[12px] text-[var(--muted-ink)] tabular-nums text-right">
                {typedValue.length} / 2,000
              </p>
            </form>
          )}
        </section>
      </div>
    </div>
  );
}
