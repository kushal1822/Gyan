"use client";

import { useEffect, useState } from "react";
import type { EchoMode } from "@/lib/protocol";
import { useInterview } from "@/lib/interview/useInterview";

const DEFAULT_API_URL =
  process.env.NEXT_PUBLIC_API_URL || "http://127.0.0.1:8000";

export function DevInterviewClient() {
  const [apiUrl, setApiUrl] = useState(DEFAULT_API_URL);
  const [sessionId, setSessionId] = useState("");
  const [ownerKey, setOwnerKey] = useState("");
  const [echoMode, setEchoMode] = useState<EchoMode>("headset");
  const [typedText, setTypedText] = useState("");

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const pApi = params.get("api");
    const pSession = params.get("sessionId");
    const pOwner = params.get("ownerKey");
    const pEcho = params.get("echoMode");
    setTimeout(() => {
      if (pApi) setApiUrl(pApi);
      if (pSession) setSessionId(pSession);
      if (pOwner) setOwnerKey(pOwner);
      if (pEcho === "speakers" || pEcho === "headset") setEchoMode(pEcho);
    }, 0);
  }, []);

  const interview = useInterview({
    sessionId,
    apiUrl,
    ownerKey,
    echoMode,
  });

  return (
    <main className="mx-auto flex w-full max-w-3xl flex-col gap-4 p-6 font-sans text-zinc-900 dark:text-zinc-100">
      <header className="flex items-center justify-between border-b border-zinc-200 pb-3 dark:border-zinc-800">
        <h1 className="text-lg font-semibold">Gyan G1 useInterview Harness (dev-only)</h1>
        <div className="flex gap-2 font-mono text-xs">
          <span data-testid="status" className="rounded bg-zinc-200 px-2 py-1 dark:bg-zinc-800">
            {interview.status}
          </span>
          <span data-testid="server-state" className="rounded bg-zinc-200 px-2 py-1 dark:bg-zinc-800">
            {interview.serverState ?? "none"}
          </span>
        </div>
      </header>

      <section className="grid grid-cols-2 gap-3 rounded border border-zinc-200 p-4 text-xs dark:border-zinc-800">
        <label className="flex flex-col gap-1">
          API URL
          <input
            data-testid="api-url"
            className="rounded border px-2 py-1 font-mono"
            value={apiUrl}
            onChange={(e) => setApiUrl(e.target.value)}
          />
        </label>
        <label className="flex flex-col gap-1">
          Echo mode
          <select
            data-testid="echo-mode"
            className="rounded border px-2 py-1"
            value={echoMode}
            onChange={(e) => setEchoMode(e.target.value as EchoMode)}
          >
            <option value="headset">headset</option>
            <option value="speakers">speakers</option>
          </select>
        </label>
        <label className="flex flex-col gap-1">
          Session ID
          <input
            data-testid="session-id"
            className="rounded border px-2 py-1 font-mono"
            value={sessionId}
            onChange={(e) => setSessionId(e.target.value)}
          />
        </label>
        <label className="flex flex-col gap-1">
          Owner Key
          <input
            data-testid="owner-key"
            className="rounded border px-2 py-1 font-mono"
            value={ownerKey}
            onChange={(e) => setOwnerKey(e.target.value)}
          />
        </label>
      </section>

      <section className="flex flex-wrap gap-2">
        <button
          data-testid="start-btn"
          type="button"
          onClick={() => void interview.start()}
          className="rounded bg-zinc-900 px-4 py-2 text-sm text-white dark:bg-zinc-100 dark:text-zinc-900"
        >
          Start
        </button>
        <button
          data-testid="resume-btn"
          type="button"
          onClick={() => void interview.resume()}
          className="rounded border px-4 py-2 text-sm"
        >
          Resume
        </button>
        <button
          data-testid="done-btn"
          type="button"
          onClick={interview.doneSpeaking}
          className="rounded border px-4 py-2 text-sm"
        >
          Done Speaking
        </button>
        <button
          data-testid="interrupt-btn"
          type="button"
          onClick={interview.interrupt}
          className="rounded border px-4 py-2 text-sm"
        >
          Interrupt
        </button>
        <button
          data-testid="end-btn"
          type="button"
          onClick={interview.end}
          className="rounded border border-red-400 px-4 py-2 text-sm text-red-600"
        >
          End
        </button>
      </section>

      {interview.error && (
        <div data-testid="error" className="rounded border border-red-400 bg-red-50 p-3 text-sm text-red-800">
          {interview.error}
        </div>
      )}

      {interview.notice && (
        <div data-testid="notice" className="rounded border border-amber-400 bg-amber-50 p-3 text-sm text-amber-900">
          [{interview.notice.code}] {interview.notice.message}
        </div>
      )}

      <section className="grid grid-cols-4 gap-2 rounded border border-zinc-200 p-3 font-mono text-xs dark:border-zinc-800">
        <div>
          Mic: <strong data-testid="mic-level">{interview.micLevel.toFixed(2)}</strong>
        </div>
        <div>
          AI: <strong data-testid="ai-level">{interview.aiLevel.toFixed(2)}</strong>
        </div>
        <div>
          Clock:{" "}
          <strong data-testid="clock">
            {interview.clock.elapsed_s}/{interview.clock.limit_s}s
          </strong>
        </div>
        <div>
          AI speaking: <strong data-testid="ai-speaking">{String(interview.aiSpeaking)}</strong>
        </div>
        <div className="col-span-2">
          Topic: <strong data-testid="topic">{interview.topic?.name ?? "—"}</strong>
        </div>
        <div className="col-span-2">
          Report: <strong data-testid="report-path">{interview.endedReportPath ?? "—"}</strong>
        </div>
      </section>

      <section className="flex gap-2">
        <input
          data-testid="text-answer-input"
          className="flex-1 rounded border px-3 py-2 text-sm"
          value={typedText}
          onChange={(e) => setTypedText(e.target.value)}
          placeholder="Typed fallback answer…"
        />
        <button
          data-testid="send-text-btn"
          type="button"
          onClick={() => {
            interview.sendText(typedText);
            setTypedText("");
          }}
          className="rounded bg-blue-600 px-4 py-2 text-sm text-white"
        >
          Send Text
        </button>
      </section>

      <section className="rounded border border-zinc-200 p-3 dark:border-zinc-800">
        <h2 className="mb-2 text-sm font-semibold">Captions ({interview.captions.length})</h2>
        <ul data-testid="captions" className="flex flex-col gap-2 text-sm">
          {interview.captions.map((c) => (
            <li
              key={`${c.role}-${c.seq}`}
              data-testid={`caption-${c.role}`}
              className="rounded bg-zinc-100 p-2 dark:bg-zinc-900"
            >
              <strong className="mr-2 font-mono text-xs">
                {c.role} #{c.seq} {c.final ? "(final)" : "(live)"}
              </strong>
              {c.text}
            </li>
          ))}
        </ul>
      </section>

      <section className="rounded border border-zinc-200 p-3 font-mono text-xs dark:border-zinc-800">
        <h2 className="mb-2 font-sans text-sm font-semibold">
          Turn Metrics ({interview.metrics.length})
        </h2>
        <pre data-testid="metrics">{JSON.stringify(interview.metrics, null, 2)}</pre>
      </section>
    </main>
  );
}
