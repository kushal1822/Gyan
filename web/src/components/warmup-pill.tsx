"use client";

import * as React from "react";
import { startWarmupPolling, type WarmupState } from "@/lib/api";

interface WarmupPillProps {
  className?: string;
  onStateChange?: (state: WarmupState) => void;
}

export function WarmupPill({
  className = "",
  onStateChange,
}: WarmupPillProps) {
  const [state, setState] = React.useState<WarmupState>("warming");

  React.useEffect(() => {
    const stop = startWarmupPolling((next) => {
      setState(next);
      onStateChange?.(next);
    });
    return stop;
  }, [onStateChange]);

  const shortLabel =
    state === "ready"
      ? "Voice ready"
      : state === "unavailable"
        ? "Voice offline"
        : "Warming up…";

  const fullLabel =
    state === "ready"
      ? "Voice engine ready"
      : state === "unavailable"
        ? "Voice engine waking — retry shortly"
        : "Voice engine warming up…";

  const toneStyle =
    state === "ready"
      ? {
          backgroundColor: "var(--status-demo-bg)",
          color: "var(--status-demo-fg)",
        }
      : state === "unavailable"
        ? {
            backgroundColor: "var(--status-miss-bg)",
            color: "var(--status-miss-fg)",
          }
        : {
            backgroundColor: "var(--surface)",
            color: "var(--ink)",
          };

  return (
    <span
      role="status"
      aria-live="polite"
      data-warmup-state={state}
      style={toneStyle}
      className={`inline-flex items-center gap-2 rounded-[4px] px-3 py-1.5 text-[13px] font-medium leading-none tracking-[-0.005em] whitespace-nowrap ${className}`}
    >
      <span
        aria-hidden="true"
        className={`inline-block size-2 shrink-0 rounded-[2px] ${
          state === "ready"
            ? "bg-current"
            : state === "unavailable"
              ? "bg-current"
              : "bg-[var(--brand-accent)] motion-safe:animate-pulse"
        }`}
      />
      <span className="sm:hidden">{shortLabel}</span>
      <span className="hidden sm:inline">{fullLabel}</span>
    </span>
  );
}
