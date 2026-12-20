"use client";

import * as React from "react";
import {
  AlertCircle,
  ArrowLeft,
  ArrowRight,
  CheckCircle2,
  Headphones,
  Mic,
  RefreshCw,
  Volume2,
} from "lucide-react";
import type { EchoMode } from "@/lib/protocol";
import {
  listMics,
  runEchoTest,
  useMicLevel,
  type EchoTestResult,
  type MicDevice,
} from "@/lib/interview-mock";
import { Button } from "@/components/ui/button";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";

interface PreflightStepProps {
  mockMode: boolean;
  echoMode: EchoMode;
  initialDeviceId?: string;
  onEchoModeChange: (mode: EchoMode) => void;
  onBack: () => void;
  onContinue: (deviceId?: string) => void;
}

export function PreflightStep({
  mockMode,
  echoMode,
  initialDeviceId,
  onEchoModeChange,
  onBack,
  onContinue,
}: PreflightStepProps) {
  const [devices, setDevices] = React.useState<MicDevice[]>([]);
  const [selectedDeviceId, setSelectedDeviceId] = React.useState<string>(
    () => initialDeviceId ?? ""
  );
  const [micCheckEnabled, setMicCheckEnabled] = React.useState<boolean>(true);
  const [testingEcho, setTestingEcho] = React.useState(false);
  const [echoResult, setEchoResult] = React.useState<EchoTestResult | null>(
    null
  );
  const [echoError, setEchoError] = React.useState<string | null>(null);

  const mic = useMicLevel(
    micCheckEnabled ? selectedDeviceId || undefined : null,
    micCheckEnabled && !testingEcho,
    mockMode
  );

  const refreshMics = React.useCallback(async () => {
    try {
      const list = await listMics(mockMode);
      setDevices(list);
      setSelectedDeviceId((prev) =>
        prev && list.some((d) => d.deviceId === prev)
          ? prev
          : list.length > 0
            ? list[0].deviceId
            : ""
      );
    } catch {
      // Ignore device listing errors before permission
    }
  }, [mockMode]);

  React.useEffect(() => {
    let active = true;
    listMics(mockMode)
      .then((list) => {
        if (!active) return;
        setDevices(list);
        setSelectedDeviceId((prev) =>
          prev && list.some((d) => d.deviceId === prev)
            ? prev
            : list.length > 0
              ? list[0].deviceId
              : ""
        );
      })
      .catch(() => {});
    return () => {
      active = false;
    };
  }, [mockMode, mic.active]);

  async function handleRunEchoTest() {
    setTestingEcho(true);
    setEchoError(null);
    mic.stop();
    try {
      const res = await runEchoTest(
        { deviceId: selectedDeviceId || undefined },
        mockMode
      );
      setEchoResult(res);
      onEchoModeChange(res.mode);
    } catch (err) {
      setEchoError(
        err instanceof Error
          ? err.message
          : "Echo test could not access your microphone. Using speakers mode safely."
      );
      onEchoModeChange("speakers");
    } finally {
      setTestingEcho(false);
    }
  }

  const levelPct = Math.round(Math.min(1, Math.max(0, mic.level)) * 100);

  return (
    <div className="space-y-6 max-w-[780px] mx-auto">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-[28px] sm:text-[34px] font-semibold tracking-[-0.035em] leading-[1.08] text-[var(--ink)]">
            Check microphone & audio
          </h1>
          <p className="mt-2 text-[15px] text-[var(--muted-ink)] max-w-[54ch]">
            Confirm your microphone picks up your voice and run a quick 2-second
            echo test so speaker playback never interrupts you.
          </p>
        </div>

        <span
          className="inline-flex items-center gap-1.5 rounded-[4px] px-3 py-1.5 text-[13px] font-semibold"
          style={{
            backgroundColor:
              echoMode === "speakers"
                ? "var(--status-partial-bg)"
                : "var(--surface)",
            color:
              echoMode === "speakers"
                ? "var(--status-partial-fg)"
                : "var(--ink)",
          }}
        >
          <Headphones className="size-3.5" aria-hidden="true" />
          <span>Headphones recommended</span>
        </span>
      </div>

      {mic.error && (
        <div
          role="alert"
          className="rounded-[6px] p-4 flex items-start gap-3 text-[14px]"
          style={{
            backgroundColor: "var(--status-miss-bg)",
            color: "var(--status-miss-fg)",
          }}
        >
          <AlertCircle className="size-4 mt-0.5 shrink-0" aria-hidden="true" />
          <div className="space-y-1">
            <p className="font-semibold">Microphone access needed</p>
            <p>{mic.error}</p>
            <p className="opacity-90">
              Allow microphone permission in your browser bar and retry, or
              continue and use the typed-answer fallback in the room.
            </p>
          </div>
        </div>
      )}

      {/* Microphone picker & live level meter */}
      <section
        aria-labelledby="mic-check-heading"
        className="rounded-[8px] bg-[var(--surface)] p-5 sm:p-6 space-y-5"
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <Mic className="size-4 text-[var(--brand-accent)]" aria-hidden="true" />
            <h2
              id="mic-check-heading"
              className="text-[17px] font-semibold text-[var(--ink)]"
            >
              Microphone & level meter
            </h2>
          </div>

          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => {
              setMicCheckEnabled(true);
              void refreshMics();
              void mic.start();
            }}
            className="h-8 rounded-[4px] text-[13px] cursor-pointer"
          >
            <RefreshCw className="size-3.5 mr-1.5" aria-hidden="true" />
            Refresh devices
          </Button>
        </div>

        <div className="space-y-2">
          <label
            htmlFor="mic-device-select"
            className="text-[14px] font-medium text-[var(--ink)]"
          >
            Input device
          </label>
          {devices.length > 0 ? (
            <Select
              value={selectedDeviceId || devices[0]?.deviceId}
              onValueChange={(val) => setSelectedDeviceId(val)}
            >
              <SelectTrigger
                id="mic-device-select"
                className="w-full data-[size=default]:h-11 bg-[var(--bg)] dark:bg-[var(--bg)] dark:hover:bg-[var(--surface-raised)] rounded-[4px] text-[14px]"
              >
                <SelectValue placeholder="Choose a microphone" />
              </SelectTrigger>
              <SelectContent>
                {devices.map((d) => (
                  <SelectItem key={d.deviceId} value={d.deviceId}>
                    {d.label}
                  </SelectItem>
                ))}
              </SelectContent>
            </Select>
          ) : (
            <div className="rounded-[4px] bg-[var(--bg)] px-3.5 py-2.5 text-[14px] text-[var(--muted-ink)]">
              Default system microphone (grant permission to see device names)
            </div>
          )}
        </div>

        <div className="space-y-2">
          <div className="flex items-center justify-between text-[13px]">
            <span className="text-[var(--muted-ink)]">
              Say a test sentence — the bar should move cleanly.
            </span>
            <span className="font-medium text-[var(--ink)] tabular-nums">
              {mic.active ? `${levelPct}%` : "Inactive"}
            </span>
          </div>
          <div
            role="meter"
            aria-label="Microphone input level"
            aria-valuemin={0}
            aria-valuemax={100}
            aria-valuenow={levelPct}
            className="h-3 w-full rounded-[3px] bg-[var(--bg)] overflow-hidden"
          >
            <div
              className="h-full bg-[var(--brand-accent)] transition-[width] duration-[80ms]"
              style={{ width: `${levelPct}%` }}
            />
          </div>
        </div>
      </section>

      {/* Echo test & headset vs speakers mode */}
      <section
        aria-labelledby="echo-check-heading"
        className="rounded-[8px] bg-[var(--surface)] p-5 sm:p-6 space-y-4"
      >
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <Volume2
              className="size-4 text-[var(--brand-accent)]"
              aria-hidden="true"
            />
            <h2
              id="echo-check-heading"
              className="text-[17px] font-semibold text-[var(--ink)]"
            >
              2-second echo test
            </h2>
          </div>

          <Button
            type="button"
            variant="secondary"
            onClick={handleRunEchoTest}
            disabled={testingEcho}
            className="h-10 rounded-[4px] bg-[var(--ink)] text-[var(--bg)] hover:bg-[var(--ink)]/90 px-4 text-[14px] font-semibold cursor-pointer"
          >
            {testingEcho ? "Playing test tone…" : "Run echo test"}
          </Button>
        </div>

        <p className="text-[14px] text-[var(--muted-ink)] leading-[1.5]">
          Plays a short voice-band tone to check whether your microphone hears
          your speakers. On a headset, hands-free barge-in stays active. On
          laptop speakers, Gyan gates your mic during AI speech so you interrupt
          cleanly with{" "}
          <span className="pointer-coarse:hidden">Space</span>
          <span className="hidden pointer-coarse:inline">the Interrupt button</span>.
        </p>

        {echoError && (
          <p
            role="alert"
            className="rounded-[4px] p-3 text-[13px]"
            style={{
              backgroundColor: "var(--status-partial-bg)",
              color: "var(--status-partial-fg)",
            }}
          >
            {echoError}
          </p>
        )}

        {echoResult && (
          <div
            role="status"
            className="rounded-[6px] p-4 flex items-start gap-3 text-[14px]"
            style={
              echoResult.mode === "headset"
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
            <CheckCircle2 className="size-4 mt-0.5 shrink-0" aria-hidden="true" />
            <div>
              <p className="font-semibold">
                {echoResult.mode === "headset"
                  ? "Clean audio path detected — Headset mode"
                  : "Speaker bleed detected — Speakers mode enabled"}
              </p>
              <p className="mt-0.5 text-[13px] opacity-90 tabular-nums">
                Measured speaker bleed: {echoResult.echoDb.toFixed(1)} dB.{" "}
                {echoResult.mode === "headset" ? (
                  <>
                    Hands-free interruption
                    <span className="pointer-coarse:hidden"> and Spacebar both work.</span>
                    <span className="hidden pointer-coarse:inline"> works.</span>
                  </>
                ) : (
                  <>
                    Mic will pause while Gyan speaks; press{" "}
                    <span className="pointer-coarse:hidden">Space or </span>
                    Interrupt to jump in. Plugging in headphones gives the smoothest experience.
                  </>
                )}
              </p>
            </div>
          </div>
        )}

        {/* Explicit manual audio mode toggle */}
        <div className="pt-2 space-y-2">
          <span className="text-[13px] font-medium text-[var(--muted-ink)]">
            Audio mode for this interview
          </span>
          <div
            role="group"
            aria-label="Audio echo mode"
            className="grid grid-cols-1 sm:grid-cols-2 gap-2.5"
          >
            <button
              type="button"
              onClick={() => onEchoModeChange("headset")}
              aria-pressed={echoMode === "headset"}
              className={`rounded-[6px] p-3.5 text-left transition-colors cursor-pointer ${
                echoMode === "headset"
                  ? "bg-[var(--bg)] ring-2 ring-[var(--brand-accent)]"
                  : "bg-[var(--bg)]/60 hover:bg-[var(--bg)]"
              }`}
            >
              <p className="text-[14px] font-semibold text-[var(--ink)]">
                Headset mode
              </p>
              <p className="mt-0.5 text-[13px] text-[var(--muted-ink)]">
                Hands-free barge-in
                <span className="pointer-coarse:hidden"> + Spacebar controls</span>.
              </p>
            </button>

            <button
              type="button"
              onClick={() => onEchoModeChange("speakers")}
              aria-pressed={echoMode === "speakers"}
              className={`rounded-[6px] p-3.5 text-left transition-colors cursor-pointer ${
                echoMode === "speakers"
                  ? "bg-[var(--bg)] ring-2 ring-[var(--brand-accent)]"
                  : "bg-[var(--bg)]/60 hover:bg-[var(--bg)]"
              }`}
            >
              <p className="text-[14px] font-semibold text-[var(--ink)]">
                Speakers mode
              </p>
              <p className="mt-0.5 text-[13px] text-[var(--muted-ink)]">
                Mic gated during AI speech; interrupt via{" "}
                <span className="pointer-coarse:hidden">Space</span>
                <span className="hidden pointer-coarse:inline">the Interrupt button</span>.
              </p>
            </button>
          </div>
        </div>
      </section>

      <div className="flex flex-col-reverse sm:flex-row items-stretch sm:items-center justify-between gap-3 pt-2">
        <Button
          type="button"
          variant="secondary"
          onClick={onBack}
          className="h-11 rounded-[4px] px-5 text-[15px] cursor-pointer"
        >
          <ArrowLeft className="size-4 mr-1.5" aria-hidden="true" />
          Back to plan
        </Button>

        <button
          type="button"
          onClick={() => {
            mic.stop();
            onContinue(selectedDeviceId || undefined);
          }}
          className="inline-flex h-11 items-center justify-center gap-2 rounded-[4px] bg-[var(--brand-accent)] px-6 text-[15px] font-semibold text-[var(--brand-accent-ink)] hover:bg-[var(--brand-accent-hover)] transition-colors cursor-pointer"
        >
          <span>Start interview</span>
          <ArrowRight className="size-4" aria-hidden="true" />
        </button>
      </div>
    </div>
  );
}
