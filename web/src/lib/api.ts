import { getOrCreateOwnerKey } from "./owner";
import { NOTICE_VERSION, type EchoMode, type Report } from "./protocol";

export function getApiBaseUrl(): string {
  const raw = process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000";
  return raw.replace(/\/+$/, "");
}

export type ApiErrorCode =
  | "not_found"
  | "forbidden"
  | "invalid_file"
  | "scanned_pdf"
  | "too_large"
  | "consent_required"
  | "capacity"
  | "daily_budget"
  | "rate_limited"
  | "planning_failed"
  | "not_ended"
  | "network_error"
  | "unknown";

export interface ApiErrorPayload {
  error: {
    code: ApiErrorCode;
    message: string;
  };
}

export class ApiError extends Error {
  readonly code: ApiErrorCode;
  readonly status: number;

  constructor(code: ApiErrorCode, message: string, status: number) {
    super(message);
    this.name = "ApiError";
    this.code = code;
    this.status = status;
  }
}

export type SessionDuration = 3 | 5 | 8 | 10;

export type SessionStatus =
  | "draft"
  | "planned"
  | "consented"
  | "live"
  | "paused"
  | "analyzing"
  | "ready"
  | "failed"
  | "abandoned";

export interface SessionPrefs {
  duration_min: SessionDuration;
  focus: string[];
}

export interface CreateSessionResponse {
  id: string;
  status: SessionStatus;
  trimmed: {
    resume: boolean;
    jd: boolean;
  };
}

export interface SampleSessionResponse {
  id: string;
  status: SessionStatus;
}

export interface PlanPreviewTopic {
  name: string;
  why: string;
}

export interface PlanPreviewRequirement {
  text: string;
  priority: "must" | "nice";
}

export interface SessionDetail {
  id: string;
  status: SessionStatus;
  role_title: string | null;
  prefs: SessionPrefs;
  plan_preview: {
    topics: PlanPreviewTopic[];
    requirements: PlanPreviewRequirement[];
  } | null;
  recording_consent: boolean;
  error: string | null;
  limits: {
    duration_min: number;
  };
}

export type ReportStatus = "pending" | "running" | "ready" | "failed";

export interface ReportEnvelope {
  status: ReportStatus;
  report: Report | null;
  error: string | null;
}

export interface TurnView {
  seq: number;
  role: "interviewer" | "candidate";
  text: string;
  spoken_text?: string | null;
  interrupted?: boolean;
  created_at?: string | null;
}

export interface TranscriptResponse {
  turns: TurnView[];
}

export interface HistoryItem {
  id: string;
  role_title: string | null;
  created_at: string;
  duration_s: number | null;
  status: SessionStatus;
  headline: Report["headline"] | null;
}

export interface HistoryResponse {
  sessions: HistoryItem[];
}

export interface LatencyStats {
  env: "prod" | "local";
  n: number;
  p50_ms: number | null;
  p90_ms: number | null;
  max_ms: number | null;
  updated_at: string | null;
}

export type WarmupState = "warming" | "ready" | "unavailable";

function parseApiError(status: number, body: unknown): ApiError {
  if (
    body &&
    typeof body === "object" &&
    "error" in body &&
    body.error &&
    typeof body.error === "object"
  ) {
    const err = body.error as { code?: unknown; message?: unknown };
    const code =
      typeof err.code === "string" ? (err.code as ApiErrorCode) : "unknown";
    const message =
      typeof err.message === "string" && err.message.trim().length > 0
        ? err.message
        : `Request failed (${status})`;
    return new ApiError(code, message, status);
  }
  if (status === 404) return new ApiError("not_found", "Session not found.", status);
  if (status === 403 || status === 401) {
    return new ApiError(
      "forbidden",
      "This session belongs to a different browser key.",
      status
    );
  }
  if (status === 413) {
    return new ApiError("too_large", "File exceeds the 3 MB limit.", status);
  }
  if (status === 429) {
    return new ApiError(
      "rate_limited",
      "Too many requests right now. Wait a moment and try again.",
      status
    );
  }
  return new ApiError("unknown", `Unexpected server response (${status}).`, status);
}

interface RequestOptions {
  method?: "GET" | "POST" | "DELETE";
  body?: BodyInit | null;
  headers?: Record<string, string>;
  ownerScoped?: boolean;
  signal?: AbortSignal;
}

async function request<T>(path: string, opts: RequestOptions = {}): Promise<T> {
  const {
    method = "GET",
    body = null,
    headers = {},
    ownerScoped = true,
    signal,
  } = opts;

  const finalHeaders: Record<string, string> = { ...headers };
  if (ownerScoped) {
    const ownerKey = getOrCreateOwnerKey();
    if (ownerKey) {
      finalHeaders["X-Owner-Key"] = ownerKey;
    }
  }

  let res: Response;
  try {
    res = await fetch(`${getApiBaseUrl()}${path}`, {
      method,
      headers: finalHeaders,
      body,
      cache: "no-store",
      signal,
    });
  } catch (err) {
    if (err instanceof DOMException && err.name === "AbortError") {
      throw err;
    }
    throw new ApiError(
      "network_error",
      "Could not reach the Gyan voice server. It may still be waking up.",
      0
    );
  }

  if (res.status === 204 || res.status === 202) {
    const contentLength = res.headers.get("content-length");
    if (res.status === 204 || contentLength === "0") {
      return undefined as T;
    }
    try {
      return (await res.json()) as T;
    } catch {
      return undefined as T;
    }
  }

  let parsed: unknown = null;
  try {
    parsed = await res.json();
  } catch {
    parsed = null;
  }

  if (!res.ok) {
    throw parseApiError(res.status, parsed);
  }

  return parsed as T;
}

export async function checkHealth(signal?: AbortSignal): Promise<boolean> {
  try {
    const res = await fetch(`${getApiBaseUrl()}/healthz`, {
      method: "GET",
      cache: "no-store",
      signal,
    });
    if (!res.ok) return false;
    const data = (await res.json()) as { status?: string };
    return data?.status === "ok";
  } catch {
    return false;
  }
}

/**
 * Polls GET /healthz every 3 s for up to 90 s.
 * Treats network errors and non-200 responses as "warming".
 * Returns a stop function.
 */
export function startWarmupPolling(
  onState: (state: WarmupState) => void,
  options: { intervalMs?: number; timeoutMs?: number } = {}
): () => void {
  const intervalMs = options.intervalMs ?? 3_000;
  const timeoutMs = options.timeoutMs ?? 90_000;
  const startedAt = Date.now();
  let stopped = false;
  let timer: ReturnType<typeof setTimeout> | null = null;
  let controller: AbortController | null = null;

  const tick = async () => {
    if (stopped) return;
    controller = new AbortController();
    const ok = await checkHealth(controller.signal);
    if (stopped) return;

    if (ok) {
      onState("ready");
      return;
    }

    if (Date.now() - startedAt >= timeoutMs) {
      onState("unavailable");
      return;
    }

    onState("warming");
    timer = setTimeout(tick, intervalMs);
  };

  onState("warming");
  void tick();

  return () => {
    stopped = true;
    if (timer) clearTimeout(timer);
    if (controller) controller.abort();
  };
}

export interface CreateSessionInput {
  resumeFile?: File | null;
  resumeText?: string;
  jdText: string;
  prefs: SessionPrefs;
  dataConsent: boolean;
}

export async function createSession(
  input: CreateSessionInput
): Promise<CreateSessionResponse> {
  if (!input.dataConsent) {
    throw new ApiError(
      "consent_required",
      "Please confirm the data-processing notice before continuing.",
      400
    );
  }
  const form = new FormData();
  if (input.resumeFile) {
    form.append("resume_file", input.resumeFile);
  } else if (input.resumeText !== undefined) {
    form.append("resume_text", input.resumeText);
  }
  form.append("jd_text", input.jdText);
  form.append("prefs", JSON.stringify(input.prefs));
  form.append("data_consent", NOTICE_VERSION);

  return request<CreateSessionResponse>("/api/sessions", {
    method: "POST",
    body: form,
    ownerScoped: true,
  });
}

export async function createSampleSession(): Promise<SampleSessionResponse> {
  return request<SampleSessionResponse>("/api/sessions/sample", {
    method: "POST",
    ownerScoped: true,
  });
}

export async function getSession(
  sessionId: string,
  signal?: AbortSignal
): Promise<SessionDetail> {
  return request<SessionDetail>(`/api/sessions/${encodeURIComponent(sessionId)}`, {
    method: "GET",
    ownerScoped: true,
    signal,
  });
}

export async function submitRecordingConsent(
  sessionId: string,
  echoMode: EchoMode
): Promise<void> {
  await request<void>(`/api/sessions/${encodeURIComponent(sessionId)}/consent`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      notice_version: NOTICE_VERSION,
      echo_mode: echoMode,
    }),
    ownerScoped: true,
  });
}

export async function endSession(sessionId: string): Promise<void> {
  await request<void>(`/api/sessions/${encodeURIComponent(sessionId)}/end`, {
    method: "POST",
    ownerScoped: true,
  });
}

export async function getReport(
  sessionId: string,
  signal?: AbortSignal
): Promise<ReportEnvelope> {
  return request<ReportEnvelope>(
    `/api/sessions/${encodeURIComponent(sessionId)}/report`,
    {
      method: "GET",
      ownerScoped: true,
      signal,
    }
  );
}

export async function retryReport(sessionId: string): Promise<void> {
  await request<void>(
    `/api/sessions/${encodeURIComponent(sessionId)}/report/retry`,
    {
      method: "POST",
      ownerScoped: true,
    }
  );
}

export async function getTranscript(
  sessionId: string,
  signal?: AbortSignal
): Promise<TranscriptResponse> {
  return request<TranscriptResponse>(
    `/api/sessions/${encodeURIComponent(sessionId)}/transcript`,
    {
      method: "GET",
      ownerScoped: true,
      signal,
    }
  );
}

export async function getHistory(signal?: AbortSignal): Promise<HistoryResponse> {
  return request<HistoryResponse>("/api/history", {
    method: "GET",
    ownerScoped: true,
    signal,
  });
}

export async function deleteSession(sessionId: string): Promise<void> {
  await request<void>(`/api/sessions/${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
    ownerScoped: true,
  });
}

export async function deleteAllHistory(): Promise<void> {
  await request<void>("/api/history", {
    method: "DELETE",
    ownerScoped: true,
  });
}

export async function getLatencyStats(
  signal?: AbortSignal
): Promise<LatencyStats> {
  return request<LatencyStats>("/api/stats/latency", {
    method: "GET",
    ownerScoped: false,
    signal,
  });
}
