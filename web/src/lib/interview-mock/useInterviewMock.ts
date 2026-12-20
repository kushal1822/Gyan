"use client";

import * as React from "react";
import type {
  Caption,
  ConnectionStatus,
  NoticeCode,
  ServerState,
  TurnMetric,
  UseInterviewOptions,
  UseInterviewResult,
} from "@/lib/protocol";

const MOCK_TOPICS = [
  { index: 1, total: 4, name: "Distributed rate limiting" },
  { index: 2, total: 4, name: "PostgreSQL lock & query tuning" },
  { index: 3, total: 4, name: "Incident response & postmortems" },
  { index: 4, total: 4, name: "Idempotent webhook processing" },
];

const MOCK_QUESTIONS = [
  "Hello, I’m Gyan, an AI interviewer. Starting with your Redis rate limiter migration — what broke under burst traffic before you moved off per-node memory?",
  "Helpful detail on the fail-open trade-off. Moving to your Postgres settlement ledger — walk me through the hardest lock contention issue you diagnosed yourself.",
  "Clear mechanism and numbers. Next, tell me about a Sev-1 outage you led and what changed afterwards so it could not repeat.",
  "Before we wrap, how did you make your payment webhook consumer idempotent when partners retry out of order?",
];

export interface MockInterviewSeed {
  initialStatus?: ConnectionStatus;
  initialServerState?: ServerState | null;
  initialNotice?: { code: NoticeCode; message: string } | null;
  initialCaptions?: Caption[];
  initialElapsedS?: number;
}

export function useInterviewMock(
  options: UseInterviewOptions,
  seed: MockInterviewSeed = {}
): UseInterviewResult {
  const { sessionId, echoMode } = options;

  const [status, setStatus] = React.useState<ConnectionStatus>(
    seed.initialStatus ?? "idle"
  );
  const [serverState, setServerState] = React.useState<ServerState | null>(
    seed.initialServerState ?? null
  );
  const [topicIdx, setTopicIdx] = React.useState(0);
  const [elapsedS, setElapsedS] = React.useState(seed.initialElapsedS ?? 0);
  const [captions, setCaptions] = React.useState<Caption[]>(
    seed.initialCaptions ?? []
  );
  const [notice] = React.useState<{
    code: NoticeCode;
    message: string;
  } | null>(
    seed.initialNotice ??
      (echoMode === "speakers"
        ? {
            code: "headphones_recommended",
            message:
              "Speakers mode active: mic is gated while the AI speaks. Press Space or Interrupt to jump in.",
          }
        : null)
  );
  const [micLevel, setMicLevel] = React.useState(0);
  const [aiLevel, setAiLevel] = React.useState(0);
  const [metrics, setMetrics] = React.useState<TurnMetric[]>([
    {
      seq: 1,
      ear_to_ear_ms: 1180,
      spans: {
        eos_to_transcript_ms: 340,
        llm_first_clause_ms: 490,
        tts_first_audio_ms: 210,
        server_total_ms: 1040,
        provider: "evon-v3.5",
      },
    },
  ]);
  const [endedReportPath, setEndedReportPath] = React.useState<string | null>(
    null
  );
  const [error, setError] = React.useState<string | null>(null);

  const seqRef = React.useRef(seed.initialCaptions?.length ?? 0);
  const timersRef = React.useRef<ReturnType<typeof setTimeout>[]>([]);

  const schedule = React.useCallback((fn: () => void, ms: number) => {
    const id = setTimeout(fn, ms);
    timersRef.current.push(id);
    return id;
  }, []);

  React.useEffect(() => {
    return () => {
      timersRef.current.forEach(clearTimeout);
      timersRef.current = [];
    };
  }, []);

  // Active clock ticker when live
  React.useEffect(() => {
    if (status !== "live" || serverState === "paused") return;
    const interval = setInterval(() => {
      setElapsedS((s) => Math.min(480, s + 1));
    }, 1000);
    return () => clearInterval(interval);
  }, [status, serverState]);

  // Subtle level oscillation for visual feedback in mock mode
  React.useEffect(() => {
    if (status !== "live") return;
    const interval = setInterval(() => {
      if (serverState === "speaking" || serverState === "greeting") {
        setAiLevel(0.35 + Math.random() * 0.45);
        setMicLevel(0.03);
      } else if (serverState === "listening" || serverState === "user_speaking") {
        setMicLevel(0.18 + Math.random() * 0.38);
        setAiLevel(0);
      } else {
        setMicLevel(0.02);
        setAiLevel(0);
      }
    }, 180);
    return () => clearInterval(interval);
  }, [status, serverState]);

  const deliverInterviewerTurn = React.useCallback(
    (questionText: string, nextTopicIdx: number) => {
      const turnSeq = ++seqRef.current;
      setTopicIdx(nextTopicIdx);
      setServerState("speaking");
      setCaptions((prev) => [
        ...prev,
        {
          role: "interviewer",
          seq: turnSeq,
          text: questionText,
          final: false,
        },
      ]);
      schedule(() => {
        setCaptions((prev) =>
          prev.map((c) =>
            c.seq === turnSeq && c.role === "interviewer"
              ? { ...c, final: true }
              : c
          )
        );
        setServerState("listening");
      }, 2400);
    },
    [schedule]
  );

  const start = React.useCallback(async () => {
    setError(null);
    setStatus("connecting");
    schedule(() => {
      setStatus("live");
      setServerState("greeting");
      deliverInterviewerTurn(MOCK_QUESTIONS[0], 0);
    }, 350);
  }, [deliverInterviewerTurn, schedule]);

  const resume = React.useCallback(async () => {
    setError(null);
    setStatus("connecting");
    schedule(() => {
      setStatus("live");
      const welcomeSeq = ++seqRef.current;
      setServerState("speaking");
      setCaptions((prev) => [
        ...prev,
        {
          role: "interviewer",
          seq: welcomeSeq,
          text: "Welcome back — your transcript so far is saved. Pick up where you left off on PostgreSQL lock tuning whenever you’re ready.",
          final: true,
        },
      ]);
      schedule(() => {
        setServerState("listening");
      }, 1600);
    }, 350);
  }, [schedule]);

  const advanceAfterCandidate = React.useCallback(
    (candidateText: string) => {
      const candSeq = ++seqRef.current;
      setCaptions((prev) => [
        ...prev,
        { role: "candidate", seq: candSeq, text: candidateText, final: true },
      ]);
      setServerState("thinking");
      const nextIdx = Math.min(MOCK_TOPICS.length - 1, topicIdx + 1);
      schedule(() => {
        const latency = 980 + Math.round(Math.random() * 420);
        setMetrics((prev) => [
          ...prev,
          {
            seq: candSeq + 1,
            ear_to_ear_ms: latency,
            spans: {
              eos_to_transcript_ms: 310,
              llm_first_clause_ms: 460,
              tts_first_audio_ms: 190,
              server_total_ms: latency - 110,
              provider: "evon-v3.5",
            },
          },
        ]);
        deliverInterviewerTurn(MOCK_QUESTIONS[nextIdx], nextIdx);
      }, 950);
    },
    [deliverInterviewerTurn, schedule, topicIdx]
  );

  const doneSpeaking = React.useCallback(() => {
    if (status !== "live") return;
    advanceAfterCandidate(
      "I replaced per-node token buckets with an atomic Redis Lua sliding window and added a 20 ms fail-open circuit breaker."
    );
  }, [advanceAfterCandidate, status]);

  const interrupt = React.useCallback(() => {
    if (status !== "live") return;
    timersRef.current.forEach(clearTimeout);
    timersRef.current = [];
    setCaptions((prev) =>
      prev.map((c, idx) =>
        idx === prev.length - 1 && c.role === "interviewer"
          ? { ...c, final: true }
          : c
      )
    );
    setServerState("listening");
  }, [status]);

  const sendText = React.useCallback(
    (text: string) => {
      const trimmed = text.trim();
      if (!trimmed || status !== "live") return;
      advanceAfterCandidate(trimmed.slice(0, 2000));
    },
    [advanceAfterCandidate, status]
  );

  const end = React.useCallback(() => {
    timersRef.current.forEach(clearTimeout);
    timersRef.current = [];
    setServerState("ending");
    schedule(() => {
      setStatus("ended");
      setEndedReportPath(`/s/${encodeURIComponent(sessionId)}/report`);
    }, 300);
  }, [schedule, sessionId]);

  const userSpeaking = serverState === "user_speaking";
  const aiSpeaking = serverState === "speaking" || serverState === "greeting";

  // Match real useInterview Spacebar Done / Interrupt shortcut
  React.useEffect(() => {
    if (status !== "live") return;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.code !== "Space" || e.repeat || e.altKey || e.ctrlKey || e.metaKey) {
        return;
      }
      const target = e.target;
      if (target instanceof HTMLElement) {
        if (target.isContentEditable) return;
        const tag = target.tagName;
        if (
          tag === "INPUT" ||
          tag === "TEXTAREA" ||
          tag === "SELECT" ||
          tag === "BUTTON" ||
          tag === "A"
        ) {
          return;
        }
      }
      if (aiSpeaking) {
        e.preventDefault();
        interrupt();
      } else if (serverState === "listening" || serverState === "user_speaking") {
        e.preventDefault();
        doneSpeaking();
      }
    };
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [aiSpeaking, doneSpeaking, interrupt, serverState, status]);

  return {
    status,
    serverState,
    topic: status === "live" || status === "reconnecting" ? MOCK_TOPICS[topicIdx] : null,
    clock: { elapsed_s: elapsedS, limit_s: 480 },
    captions,
    notice,
    micLevel: status === "live" ? micLevel : 0,
    aiLevel: status === "live" ? aiLevel : 0,
    userSpeaking,
    aiSpeaking,
    metrics,
    endedReportPath,
    error,
    start,
    resume,
    doneSpeaking,
    interrupt,
    sendText,
    end,
  };
}
