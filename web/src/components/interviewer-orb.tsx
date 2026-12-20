"use client";

import * as React from "react";
import { ThinkingOrb, type OrbState } from "thinking-orbs";
import { useTheme } from "@/components/theme-provider";
import type { ConnectionStatus, ServerState } from "@/lib/protocol";

interface InterviewerOrbProps {
  connectionStatus: ConnectionStatus;
  serverState: ServerState | null;
  micLevel: number; // 0..1
  aiLevel: number; // 0..1
  userSpeaking: boolean;
  aiSpeaking: boolean;
}

interface OrbVisualSpec {
  orbState: OrbState | null;
  paused: boolean;
  label: string;
  sublabel: string;
  activeLevel: number;
  accentActive: boolean;
}

function mapInterviewToOrb(props: InterviewerOrbProps): OrbVisualSpec {
  const {
    connectionStatus,
    serverState,
    micLevel,
    aiLevel,
    userSpeaking,
    aiSpeaking,
  } = props;

  if (connectionStatus === "ended" || connectionStatus === "error" || connectionStatus === "idle") {
    return {
      orbState: null,
      paused: false,
      label:
        connectionStatus === "ended"
          ? "Interview ended"
          : connectionStatus === "error"
            ? "Connection error"
            : "Ready to begin",
      sublabel:
        connectionStatus === "ended"
          ? "Opening your JD-fit report…"
          : connectionStatus === "error"
            ? "Check connection or resume below."
            : "Click Start to open the live voice room.",
      activeLevel: 0,
      accentActive: false,
    };
  }

  if (connectionStatus === "connecting" || connectionStatus === "reconnecting") {
    return {
      orbState: "connecting",
      paused: false,
      label:
        connectionStatus === "reconnecting"
          ? "Reconnecting…"
          : "Connecting to voice room…",
      sublabel: "Your transcript and clock are preserved.",
      activeLevel: 0,
      accentActive: false,
    };
  }

  if (serverState === "paused") {
    return {
      orbState: "listening",
      paused: true,
      label: "Paused",
      sublabel: "Resume whenever you’re ready.",
      activeLevel: 0,
      accentActive: false,
    };
  }

  if (serverState === "thinking") {
    return {
      orbState: "breathing",
      paused: false,
      label: "Thinking…",
      sublabel: "Preparing the next follow-up.",
      activeLevel: 0.15,
      accentActive: false,
    };
  }

  if (serverState === "speaking" || serverState === "greeting" || aiSpeaking) {
    return {
      orbState: "composing",
      paused: false,
      label: "Interviewer speaking",
      sublabel: "Press Space or Interrupt to jump in.",
      activeLevel: Math.max(0.15, Math.min(1, aiLevel)),
      accentActive: true,
    };
  }

  if (serverState === "ending") {
    return {
      orbState: "working",
      paused: false,
      label: "Wrapping up…",
      sublabel: "Saving the final turn before your report.",
      activeLevel: 0,
      accentActive: false,
    };
  }

  if (serverState === "user_speaking" || userSpeaking) {
    return {
      orbState: "listening",
      paused: false,
      label: "You’re speaking",
      sublabel: "Press Space or Done when you finish your answer.",
      activeLevel: Math.max(0.2, Math.min(1, micLevel)),
      accentActive: true,
    };
  }

  return {
    orbState: "listening",
    paused: false,
    label: "Listening",
    sublabel: "Speak naturally, or press Space when done.",
    activeLevel: Math.min(1, micLevel),
    accentActive: false,
  };
}

export function InterviewerOrb(props: InterviewerOrbProps) {
  const { theme } = useTheme();
  const spec = mapInterviewToOrb(props);

  // Subtle level-driven wrapper ring (never scales the 64px ThinkingOrb canvas itself)
  const ringScale = 1 + spec.activeLevel * 0.16;

  return (
    <div className="flex flex-col items-center justify-center py-6 sm:py-8">
      <div className="relative flex items-center justify-center size-[132px]">
        {/* Subtle audio-reactive level halo around the fixed 64px orb */}
        <div
          aria-hidden="true"
          className="absolute inset-0 rounded-full transition-transform duration-[140ms] motion-reduce:transition-none"
          style={{
            transform: `scale(${ringScale.toFixed(3)})`,
            backgroundColor: spec.accentActive
              ? "color-mix(in srgb, var(--brand-accent) 16%, transparent)"
              : "var(--surface-raised)",
            border: spec.accentActive
              ? "2px solid var(--brand-accent)"
              : "1px solid var(--border)",
          }}
        />
        <div className="relative z-10 flex items-center justify-center size-[88px] rounded-full bg-[var(--bg)]">
          {spec.orbState ? (
            <ThinkingOrb
              state={spec.orbState}
              size={64}
              theme={theme}
              paused={spec.paused}
              aria-hidden="true"
            />
          ) : (
            <span
              aria-hidden="true"
              className="size-4 rounded-full bg-[var(--muted-ink)]/50"
            />
          )}
        </div>
      </div>

      {/* Single authoritative screen-reader announcement for orb state */}
      <div
        role="status"
        aria-live="polite"
        className="mt-5 text-center space-y-1"
      >
        <p className="text-[18px] font-semibold tracking-[-0.02em] text-[var(--ink)]">
          {spec.label}
        </p>
        <p className="text-[14px] text-[var(--muted-ink)]">{spec.sublabel}</p>
      </div>

      {/* Compact live audio level meters (mic + AI) */}
      <div
        aria-hidden="true"
        className="mt-4 flex items-center gap-5 text-[12px] text-[var(--muted-ink)]"
      >
        <div className="flex items-center gap-2">
          <span>Mic</span>
          <div className="w-20 h-1.5 rounded-full bg-[var(--surface-raised)] overflow-hidden">
            <div
              className="h-full bg-[var(--brand-accent)] transition-[width] duration-[90ms]"
              style={{
                width: `${Math.round(Math.min(1, Math.max(0, props.micLevel)) * 100)}%`,
              }}
            />
          </div>
        </div>
        <div className="flex items-center gap-2">
          <span>AI</span>
          <div className="w-20 h-1.5 rounded-full bg-[var(--surface-raised)] overflow-hidden">
            <div
              className="h-full bg-[var(--ink)] transition-[width] duration-[90ms]"
              style={{
                width: `${Math.round(Math.min(1, Math.max(0, props.aiLevel)) * 100)}%`,
              }}
            />
          </div>
        </div>
      </div>
    </div>
  );
}
