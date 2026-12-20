// Wire protocol mirror (FROZEN; see docs/protocol.md — that file wins on any disagreement).

export const UPLINK_SAMPLE_RATE = 16_000;
export const UPLINK_FRAME_SAMPLES = 512;
export const UPLINK_FRAME_BYTES = 1_024; // PCM16 LE mono, 32 ms
export const DOWNLINK_SAMPLE_RATE = 24_000;
export const DOWNLINK_HEADER_BYTES = 8; // [gen: u32 LE][seq: u32 LE]
export const OWNER_KEY_STORAGE = "gyan.ownerKey";
export const NOTICE_VERSION = "v1";

export const CLOSE = {
  superseded: 4001,
  auth: 4401,
  notFound: 4404,
  notLive: 4409,
  capacity: 4429,
} as const;

export type EchoMode = "headset" | "speakers";
export type ServerState =
  | "greeting"
  | "listening"
  | "user_speaking"
  | "thinking"
  | "speaking"
  | "paused"
  | "ending";
export type NoticeCode =
  | "not_saved_yet"
  | "degraded_llm"
  | "typed_mode"
  | "capacity"
  | "headphones_recommended"
  | "stt_reconnecting"
  | "time_warning"
  | "input_blocked";

export type ClientMessage =
  | { t: "auth"; owner_key: string; mode: "start" | "resume"; echo_mode: EchoMode }
  | { t: "vad"; speaking: boolean; at_ms: number }
  | { t: "playback"; gen: number; event: "started" | "done"; played_ms: number }
  | { t: "interrupt"; gen: number; played_ms: number }
  | { t: "done_speaking" }
  | { t: "text_answer"; text: string }
  | { t: "end" }
  | { t: "client_metrics"; seq: number; ear_to_ear_ms: number | null; stop_ms: number | null }
  | { t: "ping"; at_ms: number };

export type ServerMessage =
  | { t: "ready"; session_id: string; epoch: number; resumed: boolean }
  | {
      t: "state";
      state: ServerState;
      clock_s: number;
      limit_s: number;
      topic: { index: number; total: number; name: string } | null;
    }
  | { t: "caption"; role: "interviewer" | "candidate"; seq: number; text: string; final: boolean }
  | { t: "flush"; gen: number }
  | { t: "turn_saved"; seq: number }
  | { t: "notice"; code: NoticeCode; message: string }
  | { t: "turn_metrics"; seq: number; spans: Record<string, number | string | null> }
  | {
      t: "ended";
      reason: "completed" | "candidate_ended" | "time_limit" | "error";
      report_path: string;
    }
  | { t: "pong"; at_ms: number; server_ms: number };

export function parseDownlinkHeader(buf: ArrayBuffer): { gen: number; seq: number; pcm: Int16Array } {
  const view = new DataView(buf);
  const gen = view.getUint32(0, true);
  const seq = view.getUint32(4, true);
  return { gen, seq, pcm: new Int16Array(buf.slice(DOWNLINK_HEADER_BYTES)) };
}

export function wsBaseFromApi(apiUrl: string): string {
  return apiUrl.replace(/^http/, "ws").replace(/\/$/, "");
}

// ---- Report (mirror of api/app/core/types.py Report) ----
export type RequirementStatus = "demonstrated" | "partial" | "not_demonstrated" | "not_assessed";
export type Check = "own_actions" | "mechanism" | "result" | "judgement";
export interface Quote { turn_seq: number; text: string; start: number; end: number }
export interface CheckResult { name: Check; met: boolean; evidence: Quote[] }
export interface RequirementResult {
  req_id: string;
  text: string;
  priority: "must" | "nice";
  status: RequirementStatus;
  level: number | null;
  checks: CheckResult[];
  strength_note: string | null;
  gap_note: string | null;
  stronger_answer_outline: string | null;
  drill: string | null;
}
export interface Report {
  headline: { demonstrated: number; partial: number; not_demonstrated: number; not_assessed: number; total: number };
  requirements: RequirementResult[];
  strengths: { req_id: string; note: string; quote: Quote }[];
  gaps: { req_id: string; said: Quote | null; missing_check: Check; outline: string; drill: string }[];
  delivery: {
    words_per_minute: number | null;
    talk_ratio: number | null;
    avg_response_delay_s: number | null;
    longest_answer_s: number | null;
    answers: number;
    interruptions: number;
  };
  latency: { p50_ms?: number | null; p90_ms?: number | null; n?: number | null };
  verified_ratio: number | null;
  model: string | null;
  prompt_version: string | null;
  notes: string[];
}

// ---- Live-room hook contract (implemented in web/src/lib/interview/useInterview.ts) ----
export interface Caption { role: "interviewer" | "candidate"; seq: number; text: string; final: boolean }
export interface TurnMetric { seq: number; ear_to_ear_ms: number | null; spans: Record<string, number | string | null> }
export type ConnectionStatus = "idle" | "connecting" | "live" | "reconnecting" | "ended" | "error";
export interface UseInterviewResult {
  status: ConnectionStatus;
  serverState: ServerState | null;
  topic: { index: number; total: number; name: string } | null;
  clock: { elapsed_s: number; limit_s: number };
  captions: Caption[];
  notice: { code: NoticeCode; message: string } | null;
  micLevel: number; // 0..1, for the orb/meter
  aiLevel: number; // 0..1, playback level
  userSpeaking: boolean;
  aiSpeaking: boolean;
  metrics: TurnMetric[];
  endedReportPath: string | null;
  error: string | null;
  start: () => Promise<void>; // must be called from a user gesture
  resume: () => Promise<void>; // must be called from a user gesture
  doneSpeaking: () => void;
  interrupt: () => void;
  sendText: (text: string) => void;
  end: () => void;
}
export interface UseInterviewOptions {
  sessionId: string;
  apiUrl: string; // NEXT_PUBLIC_API_URL
  ownerKey: string;
  echoMode: EchoMode;
  /** Client-only microphone deviceId chosen in preflight; never sent on the wire. */
  deviceId?: string;
}
