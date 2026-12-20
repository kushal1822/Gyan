"use client";

import * as React from "react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { AnimatePresence, motion } from "motion/react";
import { ThinkingOrb } from "thinking-orbs";
import {
  AlertCircle,
  ArrowLeft,
  ArrowRight,
  Clock,
  FileCheck2,
  Info,
  Mic,
  Play,
  ShieldCheck,
} from "lucide-react";
import {
  ApiError,
  endSession,
  getApiBaseUrl,
  getSession,
  submitRecordingConsent,
  type SessionDetail,
} from "@/lib/api";
import { getOrCreateOwnerKey } from "@/lib/owner";
import {
  loadEchoMode,
  loadMicDeviceId,
  saveEchoMode,
  saveMicDeviceId,
} from "@/lib/echo-mode-store";
import type { EchoMode } from "@/lib/protocol";
import {
  isMockSessionId,
  realUseInterview,
  useInterviewMock,
  type MockInterviewSeed,
} from "@/lib/interview-mock";
import { SAMPLE_SESSION_DETAIL } from "@/lib/interview-mock/fixtures";
import { planPreviewNextStep, sessionLanding } from "@/lib/session-status";
import { useTheme } from "@/components/theme-provider";
import { PreflightStep } from "@/components/session/preflight-step";
import { LiveRoom } from "@/components/session/live-room";
import { Skeleton } from "@/components/ui/skeleton";

type FlowStep =
  | "loading"
  | "planning"
  | "plan_preview"
  | "consent"
  | "preflight"
  | "resume_gate"
  | "live"
  | "ended"
  | "error";

function getMockScenario(sessionId: string): {
  step: FlowStep;
  session: SessionDetail;
  seed?: MockInterviewSeed;
} | null {
  if (!isMockSessionId(sessionId)) return null;

  if (sessionId === "mock-planning") {
    return {
      step: "planning",
      session: { ...SAMPLE_SESSION_DETAIL, id: sessionId, status: "draft", plan_preview: null },
    };
  }
  if (sessionId === "mock-preview" || sessionId === "mock-planned") {
    return {
      step: "plan_preview",
      session: { ...SAMPLE_SESSION_DETAIL, id: sessionId, status: "planned" },
    };
  }
  if (sessionId === "mock-preflight") {
    return {
      step: "preflight",
      session: { ...SAMPLE_SESSION_DETAIL, id: sessionId, status: "planned" },
    };
  }
  if (sessionId === "mock-consent") {
    return {
      step: "consent",
      session: { ...SAMPLE_SESSION_DETAIL, id: sessionId, status: "planned" },
    };
  }
  if (sessionId === "mock-resume" || sessionId === "mock-paused") {
    return {
      step: "resume_gate",
      session: {
        ...SAMPLE_SESSION_DETAIL,
        id: sessionId,
        status: "paused",
        recording_consent: true,
      },
    };
  }
  if (sessionId === "mock-reconnecting") {
    return {
      step: "live",
      session: {
        ...SAMPLE_SESSION_DETAIL,
        id: sessionId,
        status: "live",
        recording_consent: true,
      },
      seed: {
        initialStatus: "reconnecting",
        initialServerState: "paused",
        initialElapsedS: 194,
        initialCaptions: [
          {
            role: "interviewer",
            seq: 1,
            text: "Starting with your Redis rate limiter migration — what broke under burst traffic before you moved off per-node memory?",
            final: true,
          },
          {
            role: "candidate",
            seq: 2,
            text: "Each API pod kept its own token bucket in memory, so scaling from four to twelve pods multiplied client limits.",
            final: true,
          },
        ],
      },
    };
  }
  // Default mock-* (e.g., mock-live)
  return {
    step: "live",
    session: {
      ...SAMPLE_SESSION_DETAIL,
      id: sessionId,
      status: "live",
      recording_consent: true,
    },
    seed: {
      initialStatus: "live",
      initialServerState: "listening",
      initialElapsedS: 142,
      initialCaptions: [
        {
          role: "interviewer",
          seq: 1,
          text: "Hello, I’m Gyan, an AI interviewer. Starting with your Redis rate limiter migration — what broke under burst traffic before you moved off per-node memory?",
          final: true,
        },
        {
          role: "candidate",
          seq: 2,
          text: "Each API pod kept an in-memory bucket, so scaling out during festival traffic let abusive clients slip past limits.",
          final: true,
        },
        {
          role: "interviewer",
          seq: 3,
          text: "Good catch. How did you keep check-and-increment atomic once you moved to Redis?",
          final: true,
        },
      ],
    },
  };
}

function RealLiveRoomContainer({
  sessionId,
  roleTitle,
  echoMode,
  deviceId,
  autoAction,
}: {
  sessionId: string;
  roleTitle: string | null;
  echoMode: EchoMode;
  deviceId?: string;
  autoAction: "start" | "resume" | null;
}) {
  const ownerKey = React.useMemo(() => getOrCreateOwnerKey(), []);
  const interview = realUseInterview({
    sessionId,
    apiUrl: getApiBaseUrl(),
    ownerKey,
    echoMode,
    deviceId,
  });

  const startedRef = React.useRef(false);
  React.useEffect(() => {
    if (startedRef.current || !autoAction) return;
    startedRef.current = true;
    if (autoAction === "resume") {
      void interview.resume();
    } else {
      void interview.start();
    }
  }, [autoAction, interview]);

  return (
    <LiveRoom
      sessionId={sessionId}
      roleTitle={roleTitle}
      echoMode={echoMode}
      interview={interview}
    />
  );
}

function MockLiveRoomContainer({
  sessionId,
  roleTitle,
  echoMode,
  deviceId,
  autoAction,
  seed,
}: {
  sessionId: string;
  roleTitle: string | null;
  echoMode: EchoMode;
  deviceId?: string;
  autoAction: "start" | "resume" | null;
  seed?: MockInterviewSeed;
}) {
  const ownerKey = React.useMemo(() => getOrCreateOwnerKey(), []);
  const interview = useInterviewMock(
    {
      sessionId,
      apiUrl: getApiBaseUrl(),
      ownerKey,
      echoMode,
      deviceId,
    },
    seed
  );

  const startedRef = React.useRef(false);
  React.useEffect(() => {
    if (startedRef.current || !autoAction) return;
    if (seed?.initialStatus && seed.initialStatus !== "idle") {
      startedRef.current = true;
      return;
    }
    startedRef.current = true;
    if (autoAction === "resume") {
      void interview.resume();
    } else {
      void interview.start();
    }
  }, [autoAction, interview, seed?.initialStatus]);

  return (
    <LiveRoom
      sessionId={sessionId}
      roleTitle={roleTitle}
      echoMode={echoMode}
      interview={interview}
    />
  );
}

export function SessionFlow({ sessionId }: { sessionId: string }) {
  const router = useRouter();
  const { theme } = useTheme();
  const mockScenario = React.useMemo(
    () => getMockScenario(sessionId),
    [sessionId]
  );
  const mockMode = mockScenario !== null;

  const [step, setStep] = React.useState<FlowStep>(
    mockScenario ? mockScenario.step : "loading"
  );
  const [session, setSession] = React.useState<SessionDetail | null>(
    mockScenario ? mockScenario.session : null
  );
  const storedEchoMode = React.useSyncExternalStore<EchoMode | null>(
    () => () => {},
    () => loadEchoMode(() => window.sessionStorage, sessionId),
    () => null
  );
  const [chosenEchoMode, setChosenEchoMode] = React.useState<EchoMode | null>(null);
  const echoMode: EchoMode =
    chosenEchoMode ?? storedEchoMode ?? (sessionId === "mock-live" ? "speakers" : "headset");
  const chooseEchoMode = React.useCallback(
    (mode: EchoMode) => {
      setChosenEchoMode(mode);
      saveEchoMode(() => window.sessionStorage, sessionId, mode);
    },
    [sessionId]
  );
  const storedMicDeviceId = React.useSyncExternalStore<string | null>(
    () => () => {},
    () => loadMicDeviceId(() => window.sessionStorage, sessionId),
    () => null
  );
  const [chosenMicDeviceId, setChosenMicDeviceId] = React.useState<
    string | null | undefined
  >(undefined);
  const micDeviceId =
    chosenMicDeviceId !== undefined ? chosenMicDeviceId : storedMicDeviceId;
  const chooseMicDeviceId = React.useCallback(
    (deviceId: string | null) => {
      const normalized = deviceId?.trim() || null;
      setChosenMicDeviceId(normalized);
      saveMicDeviceId(() => window.sessionStorage, sessionId, normalized);
    },
    [sessionId]
  );
  const [liveAutoAction, setLiveAutoAction] = React.useState<
    "start" | "resume" | null
  >(null);
  const [consentSubmitting, setConsentSubmitting] = React.useState(false);
  const [endingBusy, setEndingBusy] = React.useState(false);
  const [errorMsg, setErrorMsg] = React.useState<string | null>(null);
  const trimmedRaw = React.useSyncExternalStore<string | null>(
    () => () => {},
    () => {
      try {
        return window.sessionStorage.getItem(`gyan.trimmed.${sessionId}`);
      } catch {
        return null;
      }
    },
    () => null
  );

  const trimmedNotice = React.useMemo(() => {
    if (!trimmedRaw) return null;
    try {
      const parsed = JSON.parse(trimmedRaw) as {
        resume?: boolean;
        jd?: boolean;
      };
      if (parsed.resume || parsed.jd) {
        return {
          resume: Boolean(parsed.resume),
          jd: Boolean(parsed.jd),
        };
      }
    } catch {
      // Ignore malformed storage entries
    }
    return null;
  }, [trimmedRaw]);

  // Initial load & polling while planning (real sessions only)
  React.useEffect(() => {
    if (mockMode) return;

    let cancelled = false;
    let pollTimer: ReturnType<typeof setTimeout> | null = null;
    const controller = new AbortController();

    async function fetchDetail() {
      try {
        const detail = await getSession(sessionId, controller.signal);
        if (cancelled) return;
        setSession(detail);
        setErrorMsg(null);

        const landing = sessionLanding(detail.status, detail.recording_consent);
        switch (landing) {
          case "report":
            router.replace(`/s/${encodeURIComponent(sessionId)}/report`);
            return;
          case "failed":
            setErrorMsg(
              detail.error ||
                "Planning failed for this session. Please check your résumé and try again."
            );
            setStep("error");
            return;
          case "abandoned":
            setStep("ended");
            return;
          case "planning":
            setStep("planning");
            pollTimer = setTimeout(fetchDetail, 2_000);
            return;
          default:
            setStep(landing);
        }
      } catch (err) {
        if (cancelled) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        setErrorMsg(
          err instanceof ApiError
            ? err.message
            : "Could not load this interview session."
        );
        setStep("error");
      }
    }

    void fetchDetail();
    return () => {
      cancelled = true;
      if (pollTimer) clearTimeout(pollTimer);
      controller.abort();
    };
  }, [mockMode, router, sessionId]);

  async function handleAcceptConsent() {
    if (consentSubmitting) return;
    setConsentSubmitting(true);
    setErrorMsg(null);
    try {
      if (!mockMode) {
        // Provisional: the mic check that follows sets the final mode, sent in the WS auth frame.
        await submitRecordingConsent(sessionId, echoMode);
      }
      setSession((prev) =>
        prev ? { ...prev, recording_consent: true } : prev
      );
      setStep("preflight");
    } catch (err) {
      setErrorMsg(
        err instanceof ApiError
          ? err.message
          : "Could not save recording consent. Please retry."
      );
    } finally {
      setConsentSubmitting(false);
    }
  }

  async function handleEndFromGate() {
    if (endingBusy) return;
    setEndingBusy(true);
    try {
      if (!mockMode) {
        await endSession(sessionId);
      }
      router.push(`/s/${encodeURIComponent(sessionId)}/report`);
    } catch (err) {
      setErrorMsg(
        err instanceof ApiError
          ? err.message
          : "Could not end this session right now."
      );
      setEndingBusy(false);
    }
  }

  const trimmedBanner = trimmedNotice && (trimmedNotice.resume || trimmedNotice.jd) && (
    <div
      role="status"
      className="mb-6 rounded-[6px] p-4 flex items-start gap-3 text-[14px]"
      style={{
        backgroundColor: "var(--status-partial-bg)",
        color: "var(--status-partial-fg)",
      }}
    >
      <Info className="size-4 mt-0.5 shrink-0" aria-hidden="true" />
      <span>
        {trimmedNotice.resume && trimmedNotice.jd
          ? "Notice: both your résumé and job description were trimmed to fit the planning token budget."
          : trimmedNotice.resume
            ? "Notice: your résumé was trimmed to fit the planning token budget."
            : "Notice: your job description was trimmed to fit the planning token budget."}
      </span>
    </div>
  );

  return (
    <div>
      {trimmedBanner}

      <AnimatePresence mode="wait" initial={false}>
        {step === "loading" && (
          <motion.div
            key="loading"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.18 }}
            className="max-w-[780px] mx-auto space-y-4"
          >
            <Skeleton className="h-10 w-72 bg-[var(--surface)]" />
            <Skeleton className="h-44 w-full bg-[var(--surface)]" />
            <Skeleton className="h-32 w-full bg-[var(--surface)]" />
          </motion.div>
        )}

        {step === "error" && (
          <motion.div
            key="error"
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.18 }}
            className="max-w-[640px] mx-auto rounded-[8px] bg-[var(--surface)] p-6 sm:p-8 space-y-5"
          >
            <div className="flex items-start gap-3">
              <AlertCircle
                className="size-5 mt-0.5 shrink-0 text-[var(--destructive)]"
                aria-hidden="true"
              />
              <div className="space-y-1.5">
                <h1 className="text-[22px] font-semibold text-[var(--ink)]">
                  Unable to open this session
                </h1>
                <p className="text-[15px] text-[var(--muted-ink)]">
                  {errorMsg || "This session could not be loaded."}
                </p>
              </div>
            </div>
            <div className="flex flex-wrap gap-3">
              <Link
                href="/setup"
                className="inline-flex h-11 items-center justify-center rounded-[4px] bg-[var(--brand-accent)] px-5 text-[15px] font-semibold text-[var(--brand-accent-ink)] hover:bg-[var(--brand-accent-hover)]"
              >
                Start a new setup
              </Link>
              <Link
                href="/"
                className="inline-flex h-11 items-center justify-center rounded-[4px] bg-[var(--bg)] px-5 text-[15px] font-medium text-[var(--ink)] hover:bg-[var(--surface-raised)]"
              >
                Back to home
              </Link>
            </div>
          </motion.div>
        )}

        {step === "ended" && (
          <motion.div
            key="ended"
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.18 }}
            className="max-w-[640px] mx-auto rounded-[8px] bg-[var(--surface)] p-6 sm:p-8 space-y-5"
          >
            <div className="space-y-1.5">
              <h1 className="text-[22px] font-semibold text-[var(--ink)]">
                This interview has ended
              </h1>
              <p className="text-[15px] text-[var(--muted-ink)]">
                It was closed before you finished. Your saved answers and any
                feedback are on the report page.
              </p>
            </div>
            <div className="flex flex-wrap gap-3">
              <Link
                href={`/s/${encodeURIComponent(sessionId)}/report`}
                className="inline-flex h-11 items-center justify-center gap-1.5 rounded-[4px] bg-[var(--brand-accent)] px-5 text-[15px] font-semibold text-[var(--brand-accent-ink)] hover:bg-[var(--brand-accent-hover)]"
              >
                <FileCheck2 className="size-4" aria-hidden="true" />
                <span>Open report</span>
              </Link>
              <Link
                href="/setup"
                className="inline-flex h-11 items-center justify-center rounded-[4px] bg-[var(--bg)] px-5 text-[15px] font-medium text-[var(--ink)] hover:bg-[var(--surface-raised)]"
              >
                Start a new setup
              </Link>
            </div>
          </motion.div>
        )}

        {step === "planning" && (
          <motion.div
            key="planning"
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.2 }}
            className="max-w-[780px] mx-auto space-y-6"
          >
            <div
              role="status"
              aria-live="polite"
              className="rounded-[8px] bg-[var(--surface)] p-6 flex items-center gap-4"
            >
              <ThinkingOrb
                state="weaving"
                size={20}
                theme={theme}
                aria-hidden="true"
              />
              <div>
                <h1 className="text-[20px] font-semibold text-[var(--ink)]">
                  Building your interview plan…
                </h1>
                <p className="text-[14px] text-[var(--muted-ink)] mt-0.5">
                  Mapping your résumé projects against the job requirements.
                  Usually takes 5–15 seconds.
                </p>
              </div>
            </div>

            <div className="space-y-3" aria-hidden="true">
              <Skeleton className="h-24 w-full rounded-[6px] bg-[var(--surface)]" />
              <Skeleton className="h-24 w-full rounded-[6px] bg-[var(--surface)]" />
              <Skeleton className="h-24 w-full rounded-[6px] bg-[var(--surface)]" />
            </div>
          </motion.div>
        )}

        {step === "plan_preview" && session && (
          <motion.div
            key="plan_preview"
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.2 }}
            className="max-w-[820px] mx-auto space-y-6"
          >
            <div className="flex flex-col sm:flex-row sm:items-end justify-between gap-4">
              <div>
                <h1 className="text-[28px] sm:text-[36px] font-semibold tracking-[-0.035em] leading-[1.08] text-[var(--ink)]">
                  {session.role_title || "Your interview plan"}
                </h1>
                <p className="mt-2 text-[15px] text-[var(--muted-ink)] max-w-[58ch]">
                  Here are the topics Gyan will explore and why each matters for
                  this role. Exact questions stay hidden until the live voice
                  room opens.
                </p>
              </div>

              <span className="inline-flex items-center gap-1.5 whitespace-nowrap shrink-0 rounded-[4px] bg-[var(--surface)] px-3 py-1.5 text-[14px] font-semibold tabular-nums self-start sm:self-auto">
                <Clock className="size-4 shrink-0 text-[var(--brand-accent)]" aria-hidden="true" />
                <span>{session.limits.duration_min} min limit</span>
              </span>
            </div>

            {/* Topics + why (never the questions) */}
            <section
              aria-labelledby="topics-preview-heading"
              className="space-y-3"
            >
              <h2
                id="topics-preview-heading"
                className="text-[16px] font-semibold text-[var(--ink)]"
              >
                Planned topics ({session.plan_preview?.topics.length ?? 0})
              </h2>
              <div className="space-y-2.5">
                {(session.plan_preview?.topics ?? []).map((topic) => (
                  <div
                    key={topic.name}
                    className="rounded-[6px] bg-[var(--surface)] p-5 space-y-1.5"
                  >
                    <h3 className="text-[17px] font-semibold text-[var(--ink)]">
                      {topic.name}
                    </h3>
                    <p className="text-[14px] leading-[1.55] text-[var(--muted-ink)]">
                      {topic.why}
                    </p>
                  </div>
                ))}
              </div>
            </section>

            {/* Requirements mapped from JD */}
            {(session.plan_preview?.requirements.length ?? 0) > 0 && (
              <section
                aria-labelledby="reqs-preview-heading"
                className="rounded-[8px] bg-[var(--surface)] p-5 sm:p-6 space-y-3"
              >
                <h2
                  id="reqs-preview-heading"
                  className="text-[16px] font-semibold text-[var(--ink)]"
                >
                  Requirements tracked for your report
                </h2>
                <ul className="space-y-2">
                  {session.plan_preview?.requirements.map((req) => (
                    <li
                      key={req.text}
                      className="flex items-start justify-between gap-3 rounded-[4px] bg-[var(--bg)] px-3.5 py-2.5 text-[14px]"
                    >
                      <span className="text-[var(--ink)]">{req.text}</span>
                      <span
                        className="shrink-0 rounded-[3px] px-2 py-0.5 text-[12px] font-semibold"
                        style={
                          req.priority === "must"
                            ? {
                                backgroundColor: "var(--surface-raised)",
                                color: "var(--ink)",
                              }
                            : {
                                backgroundColor: "var(--status-na-bg)",
                                color: "var(--status-na-fg)",
                              }
                        }
                      >
                        {req.priority === "must" ? "Must-have" : "Nice-to-have"}
                      </span>
                    </li>
                  ))}
                </ul>
              </section>
            )}

            <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-3 pt-2">
              <Link
                href="/setup"
                className="inline-flex h-11 items-center justify-center rounded-[4px] bg-[var(--surface)] px-5 text-[15px] font-medium text-[var(--ink)] hover:bg-[var(--surface-raised)]"
              >
                Change résumé / JD
              </Link>
              <button
                type="button"
                onClick={() =>
                  setStep(planPreviewNextStep(session.recording_consent))
                }
                className="inline-flex h-12 items-center justify-center gap-2 rounded-[4px] bg-[var(--brand-accent)] px-6 text-[16px] font-semibold text-[var(--brand-accent-ink)] hover:bg-[var(--brand-accent-hover)] cursor-pointer"
              >
                <span>
                  {session.recording_consent
                    ? "Continue to mic check"
                    : "Continue to AI disclosure"}
                </span>
                <ArrowRight className="size-4" aria-hidden="true" />
              </button>
            </div>
          </motion.div>
        )}

        {step === "preflight" && (
          <motion.div
            key="preflight"
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.2 }}
          >
            <PreflightStep
              mockMode={mockMode}
              echoMode={echoMode}
              initialDeviceId={micDeviceId ?? undefined}
              onEchoModeChange={chooseEchoMode}
              onBack={() => setStep("plan_preview")}
              onContinue={(deviceId) => {
                chooseMicDeviceId(deviceId ?? null);
                setLiveAutoAction("start");
                setStep("live");
              }}
            />
          </motion.div>
        )}

        {step === "consent" && (
          <motion.div
            key="consent"
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.2 }}
            className="max-w-[680px] mx-auto space-y-4"
          >
            <button
              type="button"
              onClick={() => setStep("plan_preview")}
              className="inline-flex min-h-10 items-center gap-1.5 rounded-[4px] px-1 text-[14px] font-medium text-[var(--muted-ink)] hover:text-[var(--ink)] transition-colors cursor-pointer"
            >
              <ArrowLeft className="size-4 shrink-0" aria-hidden="true" />
              <span>Back to interview plan</span>
            </button>

            <div className="rounded-[8px] bg-[var(--surface)] p-6 sm:p-8 space-y-5">
              <div className="flex items-start gap-3">
                <ShieldCheck
                  className="size-6 mt-1 shrink-0 text-[var(--brand-accent)]"
                  aria-hidden="true"
                />
                <h1 className="text-[26px] sm:text-[32px] font-semibold tracking-[-0.035em] leading-[1.1] text-[var(--ink)]">
                  You are about to speak with an AI interviewer
                </h1>
              </div>

              <div className="space-y-3 text-[15px] leading-[1.55] text-[var(--muted-ink)]">
                <p>
                  <strong className="text-[var(--ink)]">AI disclosure:</strong>{" "}
                  Gyan is an automated AI voice mock interviewer, not a human
                  recruiter. Feedback levels are practice judgements, not hiring
                  decisions.
                </p>
                <p>
                  <strong className="text-[var(--ink)]">
                    Microphone & transcript:
                  </strong>{" "}
                  Your microphone audio streams live to Gnani for speech
                  recognition and voice replies.{" "}
                  <strong className="text-[var(--ink)]">
                    No raw audio is saved.
                  </strong>{" "}
                  The text transcript is stored for 30 days under this browser’s
                  key so your JD-fit report can cite exact quotes, and you can
                  delete it anytime.
                </p>
              </div>

              <div className="rounded-[6px] bg-[var(--bg)] p-4 flex items-start gap-2.5 text-[14px]">
                <Mic
                  className="size-4 mt-0.5 shrink-0 text-[var(--brand-accent)]"
                  aria-hidden="true"
                />
                <span className="text-[var(--ink)]">
                  Next comes a quick microphone and echo check. Your browser asks
                  for mic access only after you agree.
                </span>
              </div>

              {errorMsg && (
                <div
                  role="alert"
                  className="rounded-[4px] p-3.5 text-[14px]"
                  style={{
                    backgroundColor: "var(--status-miss-bg)",
                    color: "var(--status-miss-fg)",
                  }}
                >
                  {errorMsg}
                </div>
              )}

              {/* Equal-weight buttons — zero dark-pattern asymmetry */}
              <div className="pt-2 grid grid-cols-1 sm:grid-cols-2 gap-3">
                <Link
                  href="/"
                  className="inline-flex h-12 items-center justify-center rounded-[4px] bg-[var(--bg)] border border-[var(--border)] px-5 text-[15px] font-semibold text-[var(--ink)] hover:bg-[var(--surface-raised)] transition-colors"
                >
                  Decline and leave
                </Link>
                <button
                  type="button"
                  onClick={handleAcceptConsent}
                  disabled={consentSubmitting}
                  className="inline-flex h-12 items-center justify-center gap-2 rounded-[4px] bg-[var(--brand-accent)] px-5 text-[15px] font-semibold text-[var(--brand-accent-ink)] hover:bg-[var(--brand-accent-hover)] transition-colors disabled:opacity-60 cursor-pointer"
                >
                  <span>
                    {consentSubmitting
                      ? "Saving consent…"
                      : "I agree — check my mic"}
                  </span>
                  <ArrowRight className="size-4" aria-hidden="true" />
                </button>
              </div>
            </div>
          </motion.div>
        )}

        {step === "resume_gate" && session && (
          <motion.div
            key="resume_gate"
            initial={{ opacity: 0, y: 6 }}
            animate={{ opacity: 1, y: 0 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.2 }}
            className="max-w-[640px] mx-auto rounded-[8px] bg-[var(--surface)] p-6 sm:p-8 space-y-5"
          >
            <h1 className="text-[28px] sm:text-[32px] font-semibold tracking-[-0.035em] leading-[1.1] text-[var(--ink)]">
              Welcome back
            </h1>
            <p className="text-[15px] leading-[1.55] text-[var(--muted-ink)]">
              Your interview for{" "}
              <strong className="text-[var(--ink)]">
                {session.role_title || "this role"}
              </strong>{" "}
              is paused. Everything you answered so far is saved, and the clock
              stayed paused while disconnected.
            </p>

            {errorMsg && (
              <div
                role="alert"
                className="rounded-[4px] p-3.5 text-[14px]"
                style={{
                  backgroundColor: "var(--status-miss-bg)",
                  color: "var(--status-miss-fg)",
                }}
              >
                {errorMsg}
              </div>
            )}

            <div className="pt-2 flex flex-col sm:flex-row gap-3">
              <button
                type="button"
                onClick={() => {
                  setLiveAutoAction("resume");
                  setStep("live");
                }}
                className="inline-flex min-h-12 py-2.5 flex-1 items-center justify-center gap-2 rounded-[4px] bg-[var(--brand-accent)] px-5 text-[15px] font-semibold text-[var(--brand-accent-ink)] hover:bg-[var(--brand-accent-hover)] transition-colors cursor-pointer"
              >
                <Play className="size-4 shrink-0" aria-hidden="true" />
                <span>Resume interview</span>
              </button>

              <button
                type="button"
                onClick={handleEndFromGate}
                disabled={endingBusy}
                className="inline-flex min-h-12 py-2.5 items-center justify-center rounded-[4px] bg-[var(--bg)] border border-[var(--border)] px-5 text-[15px] font-medium text-[var(--ink)] hover:bg-[var(--surface-raised)] transition-colors disabled:opacity-60 cursor-pointer"
              >
                {endingBusy ? "Ending…" : "End & view report"}
              </button>
            </div>
          </motion.div>
        )}

        {step === "live" && (
          <motion.div
            key="live"
            initial={{ opacity: 0 }}
            animate={{ opacity: 1 }}
            exit={{ opacity: 0 }}
            transition={{ duration: 0.2 }}
          >
            {mockMode ? (
              <MockLiveRoomContainer
                sessionId={sessionId}
                roleTitle={session?.role_title ?? null}
                echoMode={echoMode}
                deviceId={micDeviceId ?? undefined}
                autoAction={liveAutoAction}
                seed={mockScenario?.seed}
              />
            ) : (
              <RealLiveRoomContainer
                sessionId={sessionId}
                roleTitle={session?.role_title ?? null}
                echoMode={echoMode}
                deviceId={micDeviceId ?? undefined}
                autoAction={liveAutoAction}
              />
            )}
          </motion.div>
        )}
      </AnimatePresence>
    </div>
  );
}
