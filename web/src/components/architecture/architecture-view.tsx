"use client";

import * as React from "react";
import { useSearchParams } from "next/navigation";
import { Activity, ExternalLink, FileCode2 } from "lucide-react";
import { ApiError, getLatencyStats, type LatencyStats } from "@/lib/api";
import { FIXTURE_LATENCY_STATS } from "@/lib/interview-mock/fixtures";
import { Skeleton } from "@/components/ui/skeleton";
import { useTheme } from "@/components/theme-provider";

const TOC_ITEMS = [
  { id: "overview", label: "Overview" },
  { id: "system-context", label: "System context" },
  { id: "live-turn", label: "Live turn" },
  { id: "barge-in-resume", label: "Barge-in & resume" },
  { id: "data-privacy", label: "Data & privacy" },
  { id: "decisions", label: "Decisions" },
  { id: "measured-latency", label: "Measured latency" },
  { id: "industry-baseline", label: "Industry baseline" },
  { id: "honest-limits", label: "Honest limits" },
];

type ClaimKind = "implemented" | "designed" | "measured";

function ClaimTag({ kind, note }: { kind: ClaimKind; note?: string }) {
  const style: React.CSSProperties =
    kind === "measured"
      ? {
          backgroundColor: "var(--status-demo-bg)",
          color: "var(--status-demo-fg)",
        }
      : kind === "implemented"
        ? {
            backgroundColor: "var(--surface-raised)",
            color: "var(--ink)",
          }
        : {
            backgroundColor: "var(--status-na-bg)",
            color: "var(--status-na-fg)",
          };
  return (
    <span
      className="inline-flex items-center rounded-[3px] border border-[var(--border)] px-2 py-0.5 text-[12px] font-medium whitespace-nowrap"
      style={style}
    >
      {note ? `${kind} · ${note}` : kind}
    </span>
  );
}

function InteractiveDiagram({
  id,
  title,
  caption,
  htmlSrc,
  svgSrc,
  heightClass = "h-[520px] sm:h-[620px]",
}: {
  id: string;
  title: string;
  caption: string;
  htmlSrc: string;
  svgSrc: string;
  heightClass?: string;
}) {
  // Archify reads ?theme= before first paint, so the diagram follows the app
  // theme instead of the OS preference (the sandboxed iframe has no storage).
  const { theme } = useTheme();
  const themedSrc = `${htmlSrc}?theme=${theme}`;
  return (
    <figure
      data-diagram-slot={id}
      className="mt-4 rounded-[6px] border border-[var(--border)] bg-[var(--surface)] overflow-hidden"
    >
      <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-[var(--border)] bg-[var(--surface-raised)]">
        <span className="text-[14px] font-semibold text-[var(--ink)]">
          {title}
        </span>
        <div className="flex items-center gap-3 text-[13px]">
          <a
            href={svgSrc}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1 text-[var(--muted-ink)] hover:text-[var(--ink)] transition-colors"
          >
            <FileCode2 className="size-3.5" aria-hidden="true" />
            <span>Static SVG</span>
          </a>
          <a
            href={themedSrc}
            target="_blank"
            rel="noopener noreferrer"
            className="inline-flex items-center gap-1 font-medium text-[var(--ink)] hover:text-[var(--brand-accent)] transition-colors"
          >
            <span>Open full screen</span>
            <ExternalLink className="size-3.5" aria-hidden="true" />
          </a>
        </div>
      </div>

      <div className="w-full bg-[var(--bg)]">
        <iframe
          src={themedSrc}
          title={title}
          sandbox="allow-scripts"
          className={`w-full ${heightClass} border-0 block bg-[var(--bg)]`}
        />
        <noscript>
          <div className="p-4 bg-[var(--bg)] overflow-x-auto">
            {/* eslint-disable-next-line @next/next/no-img-element */}
            <img
              src={svgSrc}
              alt={title}
              className="w-full h-auto block"
            />
          </div>
        </noscript>
      </div>

      <figcaption className="px-4 py-3 border-t border-[var(--border)] text-[13px] leading-[1.5] text-[var(--muted-ink)]">
        {caption}
      </figcaption>
    </figure>
  );
}

function formatMs(val: number | null | undefined): string {
  if (val === null || val === undefined) return "—";
  return `${Math.round(val).toLocaleString()} ms`;
}

const HOP_BUDGET_ROWS: {
  stage: string;
  measured: string;
  target: string;
  kind: ClaimKind;
  notes: string;
}[] = [
  {
    stage: "STT EOS → transcript (400 ms silence)",
    measured: "999 ms p50 · 1,084 ms p90",
    target: "~1,000 ms (600 ms default: 1,124 ms p50)",
    kind: "measured",
    notes: "18 Dec spike, Prisma v3.0 en-IN; decode 580–940 ms, zero processing events",
  },
  {
    stage: "STT explicit commit (Done / Space)",
    measured: "429 ms p50 (n=2; decode 302–478 ms)",
    target: "≤500 ms post-commit",
    kind: "measured",
    notes: "Saves ~300–570 ms vs silence gate; configurable via STT_COMMIT_AFTER_SILENCE_MS",
  },
  {
    stage: "LLM first speakable clause (≥4 words)",
    measured: "Qwen 315 ms p50 (p90 435 ms) · Evon 447 ms (p90 691 ms)",
    target: "≤600 ms",
    kind: "measured",
    notes: "~1.1K-token prompt; Qwen TTFT 284 ms (29/30 ok), Evon TTFT 388 ms (10/10), 20B 532 ms",
  },
  {
    stage: "TTS first PCM chunk (warm socket)",
    measured: "115 ms p50 · 132 ms p90 · 139 ms max (n=8)",
    target: "≤200 ms",
    kind: "measured",
    notes: "Timbre v3.0 raw 24 kHz linear PCM (Shivani); cold socket connect 284–668 ms",
  },
  {
    stage: "Relay + browser playout pre-buffer",
    measured: "100–150 ms (estimated)",
    target: "≤160 ms",
    kind: "designed",
    notes: "~70 ms India↔Singapore RTT + 60 ms AudioWorklet pre-buffer; unmeasured on Render",
  },
  {
    stage: "Combined warm ear-to-ear p50",
    measured: "~1.3–1.4 s w/ commit · ~1.55–1.65 s silence-gated",
    target: "p50 ≤1.3 s · p90 ≤1.8 s · p95 ≤2.0 s",
    kind: "designed",
    notes: "Directional sum from spike; hosted Render p50/p90 will populate below once deployed",
  },
];

const DECISIONS: {
  id: string;
  title: string;
  kind: ClaimKind;
  decision: string;
  rejected: string;
}[] = [
  {
    id: "ADR-0001",
    title: "Hand-rolled FastAPI actor relay over Pipecat",
    kind: "implemented",
    decision:
      "One single-consumer SessionRuntime actor per live room over a pure-Python core (api/app/runtime/actor.py, api/app/interview/live.py).",
    rejected:
      "Rejected Pipecat + pipecat-gnani==0.6.1 (pins websockets<16 vs our >=17.4; lacks raw Gnani commit/VAD/idle headers; Render Free 0.1 vCPU rules out local ONNX Silero/Smart-Turn; JS WS client does not reconnect) and LangGraph (redundant checkpoint store beside Postgres).",
  },
  {
    id: "ADR-0002",
    title: "Sequential LLM routing (no hedging) & separate offline chains",
    kind: "implemented",
    decision:
      "Live: groq-qwen → evon → groq-gpt-oss-20b, failing over sequentially at most once and strictly before audio (1,500 ms first-token deadline, Evon Semaphore(1) + 1,500 ms cooldown). Planner: 20B-first (120B rejected strict PlanDraft on 18 Dec). Assessor: 120B-first with 5,800-token budget.",
    rejected:
      "Rejected delayed hedging (doubles free-tier quota burn and locks Evon's single slot into cooldown), live tool calls (~0.9–1.1 s extra latency), and failover on 400 content_filter / 503 guardrail_unavailable.",
  },
  {
    id: "ADR-0003",
    title: "One WebSocket instead of WebRTC for the browser voice leg",
    kind: "implemented",
    decision:
      "One binary+JSON WSS (/ws/interview/{id}, per-message deflate off on both hops) with 1,024-byte 16 kHz uplink frames and gen-tagged 24 kHz downlink PCM.",
    rejected:
      "Rejected WebRTC / LiveKit Cloud / SmallWebRTCTransport for v1 (no UDP or TURN on Render Free; extra deployment target). Upgrade trigger: >1 audible stall/min or p95 >2.5 s on a phone hotspot moves only the browser leg to LiveKit Cloud.",
  },
  {
    id: "ADR-0004",
    title: "Whole-turn quote verification, code-computed levels & Not assessed",
    kind: "implemented",
    decision:
      "Four binary checks per JD requirement (own_actions, mechanism, result, judgement), whole-turn normalized token match with a 3-token negation guard, UI rendering the stored transcript span, and deterministic levels 1–4 with forced not_assessed for unasked or <15-word requirements.",
    rejected:
      "Rejected 0–100 vanity scores (hide rubric leniency and penalise unasked topics) and fuzzy quote matching (can pass a flipped negation).",
  },
  {
    id: "ADR-0005",
    title: "No-login 128-bit owner key, split consent & 30-day text-only retention",
    kind: "implemented",
    decision:
      "Browser generates a random 128-bit ownerKey in localStorage, sent in X-Owner-Key and the first WS auth frame (never in URLs); server stores only sha256(key), strips contact PII before planning, stores zero raw audio, and purges expired sessions hourly under a Postgres advisory lock.",
    rejected:
      "Rejected user accounts (friction), cross-site HttpOnly cookies via Vercel rewrite (unverified proxy timeout during Render's ~60 s wake), and /h/<key> restore URLs (credential leakage).",
  },
];

export function ArchitectureView() {
  const searchParams = useSearchParams();
  const mockMode = searchParams.get("mock") === "1";

  const [stats, setStats] = React.useState<LatencyStats | null>(() =>
    mockMode ? FIXTURE_LATENCY_STATS : null
  );
  const [statsLoading, setStatsLoading] = React.useState(() => !mockMode);
  const [statsError, setStatsError] = React.useState<string | null>(null);

  React.useEffect(() => {
    if (mockMode) return;

    const controller = new AbortController();
    getLatencyStats(controller.signal)
      .then((data) => {
        setStats(data);
        setStatsError(null);
        setStatsLoading(false);
      })
      .catch((err) => {
        if (err instanceof DOMException && err.name === "AbortError") return;
        setStatsError(
          err instanceof ApiError
            ? err.message
            : "Latency telemetry endpoint is currently unreachable."
        );
        setStatsLoading(false);
      });
    return () => controller.abort();
  }, [mockMode]);

  return (
    <div className="grid grid-cols-1 lg:grid-cols-12 gap-8 lg:gap-10 items-start">
      {/* Left sticky section index on desktop */}
      <aside className="lg:col-span-3 lg:sticky lg:top-8 space-y-4 min-w-0">
        <h1 className="text-[28px] sm:text-[32px] font-semibold tracking-[-0.035em] leading-[1.08] text-[var(--ink)]">
          Architecture
        </h1>
        <p className="text-[14px] text-[var(--muted-ink)] leading-[1.5]">
          How Gyan runs real-time voice interviews, barge-in, epoch-fenced
          resume, quote verification, and privacy boundaries.
        </p>
        <div className="flex flex-wrap gap-1.5 pt-1">
          <ClaimTag kind="measured" />
          <ClaimTag kind="implemented" />
          <ClaimTag kind="designed" />
        </div>
        <nav
          aria-label="Architecture sections"
          className="flex flex-wrap lg:flex-col gap-1 pt-2"
        >
          {TOC_ITEMS.map((item) => (
            <a
              key={item.id}
              href={`#${item.id}`}
              className="rounded-[4px] px-3 py-1.5 text-[14px] text-[var(--muted-ink)] hover:text-[var(--ink)] hover:bg-[var(--surface)] transition-colors"
            >
              {item.label}
            </a>
          ))}
        </nav>
      </aside>

      {/* Main technical sections */}
      <div className="lg:col-span-9 space-y-12 min-w-0">
        {/* 1. Overview */}
        <section id="overview" className="space-y-4 scroll-mt-8">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-[24px] font-semibold text-[var(--ink)]">
              Overview
            </h2>
            <ClaimTag
              kind="implemented"
              note="pending end-to-end hosted voice pass"
            />
          </div>

          <div className="rounded-[6px] border-l-4 border-[var(--brand-accent)] bg-[var(--surface)] p-5 space-y-2 max-w-[72ch]">
            <p className="text-[15px] font-semibold text-[var(--ink)]">
              Why Pydantic AI offline, conductor live
            </p>
            <p className="text-[15px] leading-[1.6] text-[var(--muted-ink)]">
              Gyan uses Pydantic AI strictly for offline jobs — pre-call
              interview planning and post-call JD-fit assessment — where native
              JSON schemas,{" "}
              <code className="font-mono text-[0.9em] rounded bg-[var(--bg)] px-1.5 py-0.5 text-[var(--ink)]">
                output_validator
              </code>
              , and{" "}
              <code className="font-mono text-[0.9em] rounded bg-[var(--bg)] px-1.5 py-0.5 text-[var(--ink)]">
                ModelRetry
              </code>{" "}
              enforce verbatim quote verification without a user waiting on
              audio. During the live interview, a deterministic Python conductor
              owns every clock, follow-up budget, and topic transition while
              streaming one plain-text LLM call per turn with an advisory
              leading control tag. Splitting the two keeps live turns free of
              tool-call round trips (~0.9–1.1 s each) while keeping structured
              verification strict where evidence matters.
            </p>
          </div>

          <p className="text-[16px] leading-[1.6] text-[var(--ink)] max-w-[72ch]">
            A Next.js 16 browser client captures 16 kHz PCM16 frames in an
            AudioWorklet, streams them over one WebSocket to a FastAPI relay on
            Render Free Singapore, and plays generation-tagged 24 kHz PCM16
            clauses back through a ring buffer. Every claim on this page is
            tagged as{" "}
            <strong className="font-semibold">measured</strong> (recorded from
            real API calls),{" "}
            <strong className="font-semibold">implemented</strong> (in code and
            unit/contract tests; full browser↔Render↔Gnani voice loop pending
            hosted verification), or{" "}
            <strong className="font-semibold">designed</strong> (target,
            estimate, or upgrade trigger).
          </p>
        </section>

        {/* 2. System context */}
        <section id="system-context" className="space-y-3 scroll-mt-8">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-[24px] font-semibold text-[var(--ink)]">
              System context
            </h2>
            <ClaimTag kind="implemented" />
          </div>
          <p className="text-[16px] leading-[1.6] text-[var(--muted-ink)] max-w-[72ch]">
            Browser tabs never receive provider keys. Next.js on Vercel Hobby
            serves the UI; REST and live voice WebSocket traffic go directly to
            the single-worker FastAPI relay on Render Free Singapore, which
            enforces{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              Origin
            </code>{" "}
            checks, SHA-256 owner hashes,{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              CF-Connecting-IP
            </code>{" "}
            rate limits, an 18/20 Gnani socket budget, 1.1 s request pacing, and
            Neon-persisted daily quotas.
          </p>

          <InteractiveDiagram
            id="system-context"
            title="System context & trust boundaries"
            caption="Interactive Archify diagram — click any node to inspect its source file paths and line ranges in the Semantic Passport. Render Free Singapore isolates API keys and daily quota checks from the browser and Vercel edge."
            htmlSrc="/architecture/system-context.html"
            svgSrc="/architecture/system-context.svg"
            heightClass="h-[540px] sm:h-[620px]"
          />
        </section>

        {/* 3. Live turn */}
        <section id="live-turn" className="space-y-4 scroll-mt-8">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-[24px] font-semibold text-[var(--ink)]">
              Live turn
            </h2>
            <ClaimTag kind="measured" note="18 Dec spike" />
            <ClaimTag kind="implemented" note="actor + providers" />
          </div>
          <p className="text-[16px] leading-[1.6] text-[var(--muted-ink)] max-w-[72ch]">
            The capture worklet emits exact 1,024-byte frames (512 samples at
            16 kHz = 32 ms) continuously with WebSocket compression off on both
            hops.{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              GnaniSttLink
            </code>{" "}
            paces frames on a monotonic 32 ms deadline (dropping only silence
            frames on a stall, never bursting speech). Final Prisma v3.0
            segments merge into one open candidate turn; once the progress-aware
            audio gate or Done/Space{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              commit
            </code>{" "}
            closes the turn, Neon persistence runs concurrently with the LLM
            stream and blocks the first reply audio until committed.
          </p>

          <InteractiveDiagram
            id="live-turn"
            title="Live voice turn sequence with measured 18 Dec spike timings"
            caption="Interactive sequence across Browser AudioWorklets, SessionRuntime actor, Gnani Prisma STT, sequential LLM Router (Qwen → Evon → gpt-oss-20b), Gnani Timbre TTS (2nd-complete handling), and Neon Postgres."
            htmlSrc="/architecture/live-turn.html"
            svgSrc="/architecture/live-turn.svg"
            heightClass="h-[600px] sm:h-[680px]"
          />

          {/* Static waterfall chart */}
          <figure className="mt-6 rounded-[6px] border border-[var(--border)] bg-[var(--surface)] overflow-hidden">
            <div className="flex flex-wrap items-center justify-between gap-2 px-4 py-3 border-b border-[var(--border)] bg-[var(--surface-raised)]">
              <span className="text-[14px] font-semibold text-[var(--ink)]">
                Latency budget per hop (measured 18 Dec, dev laptop → Gnani/Groq)
              </span>
              <a
                href="/architecture/latency-waterfall.svg"
                target="_blank"
                rel="noopener noreferrer"
                className="inline-flex items-center gap-1 text-[13px] font-medium text-[var(--ink)] hover:text-[var(--brand-accent)] transition-colors"
              >
                <span>Open SVG</span>
                <ExternalLink className="size-3.5" aria-hidden="true" />
              </a>
            </div>
            <div className="w-full bg-[#f5f5f5] p-3 sm:p-4 overflow-x-auto">
              {/* eslint-disable-next-line @next/next/no-img-element */}
              <img
                src="/architecture/latency-waterfall.svg"
                alt="Waterfall chart showing measured 18 Dec spike p50 latency per hop: STT 400 ms silence gate 999 ms, Groq Qwen first clause +315 ms (Evon 447 ms), Gnani TTS first audio +115 ms, estimated relay and playout +125 ms to 1,554 ms silence-gated total, and explicit commit saving -570 ms to 984 ms post-commit."
                className="w-full h-auto block"
              />
            </div>
            <figcaption className="px-4 py-3 border-t border-[var(--border)] text-[13px] leading-[1.5] text-[var(--muted-ink)]">
              Solid bars are measured p50 values from the 18 Dec 2026 spike (dev
              laptop in India → Gnani/Groq); the dashed bar is an estimated
              relay + playout allowance (100–150 ms). Explicit commit via Done /
              Space (429 ms p50) cuts 570 ms off the 400 ms silence gate.
            </figcaption>
          </figure>

          {/* Measured vs target breakdown */}
          <div className="mt-4 rounded-[6px] border border-[var(--border)] bg-[var(--surface)] overflow-hidden">
            <div className="px-4 py-3 border-b border-[var(--border)] bg-[var(--surface-raised)] flex flex-wrap items-center justify-between gap-2">
              <span className="text-[14px] font-semibold text-[var(--ink)]">
                Measured spike vs warm targets
              </span>
              <span className="text-[12px] text-[var(--muted-ink)]">
                Context only: Mercor Monty reports ~700 ms on a dedicated WebRTC
                stack (not a Gyan target)
              </span>
            </div>
            <div className="overflow-x-auto">
              <table className="w-full text-left border-collapse text-[13px]">
                <thead>
                  <tr className="border-b border-[var(--border)] text-[var(--muted-ink)]">
                    <th className="py-2.5 px-4 font-medium">Stage</th>
                    <th className="py-2.5 px-4 font-medium">Spike / estimate</th>
                    <th className="py-2.5 px-4 font-medium">Target</th>
                    <th className="py-2.5 px-4 font-medium">Status</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--border)]">
                  {HOP_BUDGET_ROWS.map((row) => (
                    <tr key={row.stage} className="align-top">
                      <td className="py-2.5 px-4">
                        <p className="font-medium text-[var(--ink)]">
                          {row.stage}
                        </p>
                        <p className="text-[12px] text-[var(--muted-ink)] mt-0.5">
                          {row.notes}
                        </p>
                      </td>
                      <td className="py-2.5 px-4 font-mono text-[12px] text-[var(--ink)] tabular-nums">
                        {row.measured}
                      </td>
                      <td className="py-2.5 px-4 font-mono text-[12px] text-[var(--muted-ink)] tabular-nums">
                        {row.target}
                      </td>
                      <td className="py-2.5 px-4">
                        <ClaimTag kind={row.kind} />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          </div>
        </section>

        {/* 4. Barge-in & resume */}
        <section id="barge-in-resume" className="space-y-3 scroll-mt-8">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-[24px] font-semibold text-[var(--ink)]">
              Barge-in &amp; resume
            </h2>
            <ClaimTag kind="implemented" note="contract-tested; pending live mic E2E" />
          </div>
          <p className="text-[16px] leading-[1.6] text-[var(--muted-ink)] max-w-[72ch]">
            Every interviewer utterance increments a 32-bit generation ID (
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              [gen:u32][seq:u32]
            </code>
            ). On headset barge-in (−12 dB local duck at 100 ms, hard stop at
            375 ms sustained VAD confirmed by Gnani{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              speech_start
            </code>{" "}
            after a 300 ms initial grace window) or Space / Interrupt, the actor
            emits{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              flush&#123;gen&#125;
            </code>
            , cancels the active LLM and TTS tasks, computes{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              spoken_text
            </code>{" "}
            from client{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              played_ms
            </code>
            , and keeps only heard words in LLM history. On laptop speakers, the
            preflight echo test sets{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              speakers
            </code>{" "}
            mode, which sends zero-filled uplink frames while AI plays, applies
            a 3 s token-overlap echo guard, and keeps Space / Interrupt crisp.
            Page reloads, network drops, host restarts, and second tabs all use
            one Postgres compare-and-set{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              connection_epoch
            </code>{" "}
            resume path (closing superseded sockets with code{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              4001
            </code>
            ).
          </p>

          <InteractiveDiagram
            id="barge-in-resume"
            title="Session lifecycle: barge-in, Done/commit & epoch-fenced resume"
            caption="Interactive Archify lifecycle diagram — covers the happy turn loop, speculative-LLM cancellation when speech resumes, Done/Space commit (2.5 s timeout), generation-fenced barge-in flush, and disconnect → paused → CAS epoch resume."
            htmlSrc="/architecture/session-lifecycle.html"
            svgSrc="/architecture/session-lifecycle.svg"
            heightClass="h-[520px] sm:h-[600px]"
          />
        </section>

        {/* 5. Data & privacy */}
        <section id="data-privacy" className="space-y-3 scroll-mt-8 max-w-[72ch]">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-[24px] font-semibold text-[var(--ink)]">
              Data &amp; privacy
            </h2>
            <ClaimTag kind="implemented" />
          </div>
          <ul className="space-y-2.5 text-[15px] leading-[1.6] text-[var(--muted-ink)] list-disc pl-5">
            <li>
              <strong className="text-[var(--ink)]">What goes where:</strong>{" "}
              extracted résumé and JD text go to Groq for planning and
              assessment; live audio streams through FastAPI RAM to Gnani
              Prisma v3.0 (STT) and spoken replies come back from Gnani Timbre
              v3.0 (TTS); live turns stream to Groq Qwen, Gnani Evon v3.5, or
              Groq gpt-oss-20b. We name every processor up front and do not
              claim upstream zero-retention.
            </li>
            <li>
              <strong className="text-[var(--ink)]">Split consent:</strong> an
              unticked data-processing checkbox gates upload before any model
              sees résumé or JD text; a separate AI-interviewer disclosure and
              recording consent screen gates the microphone and WebSocket{" "}
              <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
                attach
              </code>
              .
            </li>
            <li>
              <strong className="text-[var(--ink)]">No raw audio or files stored:</strong>{" "}
              PCM frames exist in RAM only and uploaded PDF/DOCX binaries are
              discarded immediately after text extraction. Direct contact PII
              (emails, phone numbers, profile URLs) is redacted before planning,
              and neither audio nor transcripts are written to server logs.
            </li>
            <li>
              <strong className="text-[var(--ink)]">30-day retention &amp; deletion:</strong>{" "}
              sessions carry an indexed 30-day{" "}
              <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
                expires_at
              </code>
              ; expired rows are hidden on every read and purged hourly under{" "}
              <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
                pg_try_advisory_lock
              </code>
              . Users can cascade-delete one session or all history immediately
              from History (Neon’s point-in-time restore window is disclosed).
            </li>
            <li>
              <strong className="text-[var(--ink)]">No-login owner key:</strong>{" "}
              a browser-generated 128-bit random key in{" "}
              <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
                localStorage[&quot;gyan.ownerKey&quot;]
              </code>{" "}
              travels in{" "}
              <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
                X-Owner-Key
              </code>{" "}
              and the first WS{" "}
              <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
                auth
              </code>{" "}
              frame (never in URLs). Only{" "}
              <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
                sha256(key)
              </code>{" "}
              is stored, and owner-scoped responses carry{" "}
              <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
                Cache-Control: no-store
              </code>
              .
            </li>
          </ul>
        </section>

        {/* 6. Decisions */}
        <section id="decisions" className="space-y-4 scroll-mt-8 max-w-[72ch]">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-[24px] font-semibold text-[var(--ink)]">
              Decisions
            </h2>
            <ClaimTag kind="implemented" note="recorded in docs/adr/0001–0005" />
          </div>
          <p className="text-[15px] leading-[1.55] text-[var(--muted-ink)]">
            Every hard-to-reverse trade-off is documented as an ADR under{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              docs/adr/
            </code>{" "}
            alongside domain terms in{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              docs/GLOSSARY.md
            </code>
            .
          </p>
          <div className="space-y-3">
            {DECISIONS.map((d) => (
              <div
                key={d.id}
                className="rounded-[6px] border border-[var(--border)] bg-[var(--surface)] p-4 space-y-1.5"
              >
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <h3 className="text-[16px] font-semibold text-[var(--ink)]">
                    <span className="font-mono text-[13px] text-[var(--muted-ink)] mr-2">
                      {d.id}
                    </span>
                    {d.title}
                  </h3>
                  <ClaimTag kind={d.kind} />
                </div>
                <p className="text-[14px] leading-[1.55] text-[var(--ink)]">
                  {d.decision}
                </p>
                <p className="text-[13px] leading-[1.55] text-[var(--muted-ink)]">
                  {d.rejected}
                </p>
              </div>
            ))}
          </div>
        </section>

        {/* 7. Measured latency (live GET /api/stats/latency) */}
        <section id="measured-latency" className="space-y-4 scroll-mt-8 max-w-[72ch]">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-[24px] font-semibold text-[var(--ink)]">
              Measured latency
            </h2>
            <ClaimTag kind="measured" />
          </div>
          <p className="text-[15px] leading-[1.55] text-[var(--muted-ink)]">
            Live aggregated single-clock browser ear-to-ear turn timings from{" "}
            <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
              GET /api/stats/latency
            </code>{" "}
            (aggregates only — never transcript text or session IDs; scoped to
            this environment so local and production runs never mix).
          </p>

          {statsLoading ? (
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
              {[1, 2, 3, 4].map((k) => (
                <Skeleton
                  key={k}
                  className="h-24 rounded-[6px] bg-[var(--surface)]"
                />
              ))}
            </div>
          ) : statsError ? (
            <div className="rounded-[6px] bg-[var(--surface)] p-5 text-[14px] text-[var(--muted-ink)] flex items-center gap-3">
              <Activity className="size-4 shrink-0" aria-hidden="true" />
              <span>{statsError}</span>
            </div>
          ) : stats && stats.n > 0 ? (
            <div className="space-y-3">
              <div className="grid grid-cols-2 sm:grid-cols-4 gap-3">
                <div className="rounded-[6px] border border-[var(--border)] bg-[var(--surface)] p-4">
                  <p className="text-[13px] text-[var(--muted-ink)]">
                    Median (p50)
                  </p>
                  <p className="mt-1 text-[24px] font-semibold text-[var(--ink)] tabular-nums">
                    {formatMs(stats.p50_ms)}
                  </p>
                </div>
                <div className="rounded-[6px] border border-[var(--border)] bg-[var(--surface)] p-4">
                  <p className="text-[13px] text-[var(--muted-ink)]">p90</p>
                  <p className="mt-1 text-[24px] font-semibold text-[var(--ink)] tabular-nums">
                    {formatMs(stats.p90_ms)}
                  </p>
                </div>
                <div className="rounded-[6px] border border-[var(--border)] bg-[var(--surface)] p-4">
                  <p className="text-[13px] text-[var(--muted-ink)]">
                    Worst (max)
                  </p>
                  <p className="mt-1 text-[24px] font-semibold text-[var(--ink)] tabular-nums">
                    {formatMs(stats.max_ms)}
                  </p>
                </div>
                <div className="rounded-[6px] border border-[var(--border)] bg-[var(--surface)] p-4">
                  <p className="text-[13px] text-[var(--muted-ink)]">
                    Sample turns (N)
                  </p>
                  <p className="mt-1 text-[24px] font-semibold text-[var(--ink)] tabular-nums">
                    {stats.n}
                  </p>
                </div>
              </div>
              <p className="text-[13px] text-[var(--muted-ink)] tabular-nums">
                Environment: <strong className="text-[var(--ink)]">{stats.env}</strong>
                {" · "}N = {stats.n}
                {stats.updated_at ? ` · Updated ${stats.updated_at}` : ""}
              </p>
            </div>
          ) : (
            <div className="rounded-[6px] border border-[var(--border)] bg-[var(--surface)] p-5 text-[14px] text-[var(--muted-ink)]">
              No completed live turns recorded in this environment yet (N = 0,
              env = {stats?.env ?? "local"}). Complete an interview to populate
              live ear-to-ear percentiles; per-hop spike measurements from 18
              Dec 2026 are shown in the waterfall above.
            </div>
          )}

          <div className="rounded-[6px] border border-[var(--border)] bg-[var(--surface)] p-4 text-[13px] leading-[1.55] text-[var(--muted-ink)] space-y-1">
            <p className="font-semibold text-[var(--ink)]">
              18 Dec 2026 provider spike provenance (directional, dev laptop in
              India → Gnani / Groq)
            </p>
            <p>
              TTS warm first audio: N=8 (p50 115 ms, p90 132 ms, max 139 ms;
              socket connect 284–668 ms). STT Prisma v3.0: 14 sessions, 0 errors
              (400 ms silence → p50 999 ms, p90 1,084 ms; explicit commit N=2 →
              p50 429 ms). LLM streamed (~1.1K tokens): Groq Qwen N=29/30 (1
              429 at 7K TPM; first clause p50 315 ms), Gnani Evon N=10/10 (first
              clause p50 447 ms), Groq gpt-oss-20b N=10/10 (TTFT p50 532 ms),
              tag compliance 54/54.
            </p>
          </div>
        </section>

        {/* 8. Industry baseline & where Gyan goes further */}
        <section
          id="industry-baseline"
          className="space-y-4 scroll-mt-8 max-w-[72ch]"
        >
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-[24px] font-semibold text-[var(--ink)]">
              Industry baseline &amp; where Gyan goes further
            </h2>
            <ClaimTag kind="implemented" />
            <ClaimTag kind="designed" note="market comparison from vendor docs" />
          </div>
          <p className="text-[15px] leading-[1.55] text-[var(--muted-ink)]">
            Compared against documented B2C practice tools (Huru, Final Round
            AI, Yoodli) and enterprise AI interviewers (Mercor Monty, HeyMilo)
            as of December 2026.
          </p>

          <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
            <div className="rounded-[6px] border border-[var(--border)] bg-[var(--surface)] p-4 space-y-2">
              <h3 className="text-[15px] font-semibold text-[var(--ink)]">
                Where Gyan goes further
              </h3>
              <ul className="space-y-1.5 text-[14px] leading-[1.55] text-[var(--muted-ink)] list-disc pl-5">
                <li>
                  <strong className="text-[var(--ink)]">Mechanical quote verification:</strong>{" "}
                  every cited claim is matched verbatim against the joined
                  candidate turn with a 3-token negation guard and rendered from
                  stored text.
                </li>
                <li>
                  <strong className="text-[var(--ink)]">Candidate-facing coverage honesty:</strong>{" "}
                  deterministic coverage guard forces{" "}
                  <code className="font-mono text-[0.9em]">not_assessed</code>{" "}
                  whenever a requirement was never asked or had &lt;15 words.
                </li>
                <li>
                  <strong className="text-[var(--ink)]">Durable epoch-fenced resume:</strong>{" "}
                  reloading mid-answer rehydrates from Postgres, closes stale
                  tabs with 4001, and recaps only what was actually saved.
                </li>
                <li>
                  <strong className="text-[var(--ink)]">Résumé-biased ASR &amp; echo test:</strong>{" "}
                  Prisma v3.0{" "}
                  <code className="font-mono text-[0.9em]">keyterms</code> and{" "}
                  <code className="font-mono text-[0.9em]">topic</code> derive
                  from the uploaded résumé/JD; preflight measures echo instead
                  of only saying &quot;use headphones&quot;.
                </li>
                <li>
                  <strong className="text-[var(--ink)]">Zero sign-up, zero stored audio &amp; live latency:</strong>{" "}
                  owner-key privacy, one-click cascade delete, and real latency
                  aggregates on this page.
                </li>
              </ul>
            </div>

            <div className="rounded-[6px] border border-[var(--border)] bg-[var(--surface)] p-4 space-y-2">
              <h3 className="text-[15px] font-semibold text-[var(--ink)]">
                Explicitly not matched (v1 trade-offs)
              </h3>
              <ul className="space-y-1.5 text-[14px] leading-[1.55] text-[var(--muted-ink)] list-disc pl-5">
                <li>
                  <strong className="text-[var(--ink)]">Video &amp; presence analytics:</strong>{" "}
                  audio-only; no webcam, eye-contact, or avatar scoring (Huru).
                </li>
                <li>
                  <strong className="text-[var(--ink)]">Audio recording &amp; synced replay:</strong>{" "}
                  deliberately omitted so raw voice is never stored.
                </li>
                <li>
                  <strong className="text-[var(--ink)]">Enterprise container pools &amp; ~700 ms latency:</strong>{" "}
                  Mercor Monty runs warm per-session containers on Modal over
                  Daily WebRTC; Gyan runs one Render Free worker over WSS.
                </li>
                <li>
                  <strong className="text-[var(--ink)]">WebRTC lossy-network resilience:</strong>{" "}
                  TCP head-of-line blocking accepted on v1 free hosting
                  (LiveKit Cloud is the documented upgrade path).
                </li>
                <li>
                  <strong className="text-[var(--ink)]">Benchmarks, question libraries &amp; languages:</strong>{" "}
                  no percentile cohorts, no static bank, English (en-IN) only.
                </li>
              </ul>
            </div>
          </div>
        </section>

        {/* 9. Honest limits */}
        <section id="honest-limits" className="space-y-3 scroll-mt-8 max-w-[72ch]">
          <div className="flex flex-wrap items-center gap-2.5">
            <h2 className="text-[24px] font-semibold text-[var(--ink)]">
              Honest limits
            </h2>
            <ClaimTag kind="implemented" />
          </div>
          <ul className="space-y-2 text-[15px] leading-[1.55] text-[var(--muted-ink)] list-disc pl-5">
            <li>
              <strong className="text-[var(--ink)]">Free-tier cold starts:</strong>{" "}
              Render Free sleeps after 15 minutes without traffic and takes up
              to ~60 s to wake (shown honestly by the header warm-up pill; the
              sample persona lets reviewers inspect setup while the API wakes).
            </li>
            <li>
              <strong className="text-[var(--ink)]">Strict free-tier quotas:</strong>{" "}
              Groq (100 RPD/model, 8K TPM), Evon (1 slot, 100K TPD), and Gnani
              (1 req/s, 20 WS) bound concurrency to{" "}
              <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
                MAX_LIVE_SESSIONS=1
              </code>{" "}
              by default. Neon’s{" "}
              <code className="font-mono text-[0.9em] rounded bg-[var(--surface)] px-1.5 py-0.5 text-[var(--ink)]">
                daily_usage
              </code>{" "}
              ledger surfaces busy/quota states cleanly instead of failing
              silently.
            </li>
            <li>
              <strong className="text-[var(--ink)]">Speakers vs headset:</strong>{" "}
              hands-free barge-in works on a headset; laptop speakers gate the
              mic during AI speech and rely on Space / Interrupt to avoid
              acoustic echo loops.
            </li>
            <li>
              <strong className="text-[var(--ink)]">Single-WebSocket transport:</strong>{" "}
              lossy mobile networks can experience TCP head-of-line stalls
              (mitigated by bounded silence-shedding queues and 60 ms adaptive
              playout buffering, not eliminated).
            </li>
            <li>
              <strong className="text-[var(--ink)]">What quote verification proves:</strong>{" "}
              code verifies that a quoted span exists verbatim in the stored ASR
              transcript without dropping a nearby negator — not that speech
              recognition was error-free or that a practice judgement equals a
              hiring decision.
            </li>
            <li>
              <strong className="text-[var(--ink)]">End-to-end verification status:</strong>{" "}
              individual Gnani/Groq hops were measured in the 18 Dec spike and
              actor/provider/UI suites pass locally; the full wired hosted
              browser↔Render↔Gnani voice loop is implemented and pending its
              first post-deploy live smoke run.
            </li>
          </ul>
        </section>
      </div>
    </div>
  );
}
