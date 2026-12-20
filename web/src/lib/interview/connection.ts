import {
  CLOSE,
  DOWNLINK_HEADER_BYTES,
  UPLINK_FRAME_BYTES,
  parseDownlinkHeader,
  wsBaseFromApi,
  type Caption,
  type ClientMessage,
  type ConnectionStatus,
  type NoticeCode,
  type ServerMessage,
  type ServerState,
  type TurnMetric,
  type UseInterviewOptions,
} from "@/lib/protocol";
import { endSession, getSession } from "@/lib/api";

const TEXT_ANSWER_MAX_CHARS = 2_000;
const DEFAULT_BACKOFF_MS: readonly number[] = [500, 1_000, 2_000, 4_000];
const DEFAULT_MAX_PRE_SOCKET_FRAMES = 64; // ~2.0 s of 32 ms frames
const DEFAULT_MAX_BUFFERED_AMOUNT = 32_768; // 32 KB (~1 s uplink cap)
const DEFAULT_PING_INTERVAL_MS = 20_000;
const HEADSET_VAD_GRACE_MS = 300; // stress-test M7: ignore local VAD for first ~300 ms of gen
const HEADSET_DUCK_DELAY_MS = 100; // latency council §3: duck at ~100 ms sustained speech
const HEADSET_DUCK_GAIN = 0.25; // -12 dB

export interface WebSocketLike {
  binaryType: string;
  readonly readyState: number;
  readonly bufferedAmount: number;
  send(data: string | ArrayBuffer): void;
  close(code?: number, reason?: string): void;
  onopen: ((ev: unknown) => void) | null;
  onmessage: ((ev: { data: unknown }) => void) | null;
  onerror: ((ev: unknown) => void) | null;
  onclose: ((ev: { code: number; reason?: string }) => void) | null;
}

export interface InterviewSnapshot {
  status: ConnectionStatus;
  serverState: ServerState | null;
  topic: { index: number; total: number; name: string } | null;
  clock: { elapsed_s: number; limit_s: number };
  captions: Caption[];
  notice: { code: NoticeCode; message: string } | null;
  userSpeaking: boolean;
  aiSpeaking: boolean;
  metrics: TurnMetric[];
  endedReportPath: string | null;
  error: string | null;
}

export interface InterviewConnectionCallbacks {
  onStateChange?: (snapshot: InterviewSnapshot) => void;
  onAudioChunk?: (gen: number, seq: number, pcm: ArrayBuffer) => void;
  onFlush?: (gen: number) => void;
  onResetPlayback?: () => void;
  onSetMicGated?: (gated: boolean) => void;
  onDuck?: (gain: number, rampMs?: number) => void;
  onEnded?: () => void;
  getOutputLatencySec?: () => number;
}

export interface InterviewConnectionDeps {
  createWebSocket?: (url: string) => WebSocketLike;
  now?: () => number;
  setTimer?: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>;
  clearTimer?: (id: ReturnType<typeof setTimeout>) => void;
  maxPreSocketFrames?: number;
  maxBufferedAmount?: number;
  backoffMs?: readonly number[];
  pingIntervalMs?: number;
  endSessionRest?: (sessionId: string) => Promise<void>;
  fetchSessionStatus?: (sessionId: string) => Promise<string>;
}

interface QueuedUplinkFrame {
  buffer: ArrayBuffer;
  voiced: boolean;
}

const VALID_SERVER_TYPES = new Set([
  "ready",
  "state",
  "caption",
  "flush",
  "turn_saved",
  "notice",
  "turn_metrics",
  "ended",
  "pong",
]);

/**
 * Serialize a typed client protocol message to JSON.
 */
export function encodeClientMessage(msg: ClientMessage): string {
  return JSON.stringify(msg);
}

/**
 * Safely parse and validate a server JSON text frame.
 */
export function decodeServerMessage(raw: string): ServerMessage | null {
  try {
    const parsed: unknown = JSON.parse(raw);
    if (
      typeof parsed === "object" &&
      parsed !== null &&
      "t" in parsed &&
      typeof (parsed as { t: unknown }).t === "string" &&
      VALID_SERVER_TYPES.has((parsed as { t: string }).t)
    ) {
      return parsed as ServerMessage;
    }
    return null;
  } catch {
    return null;
  }
}

/**
 * Map protocol terminal close codes (4001/4401/4404/4409/4429) to clear user messages.
 * Returns null for abnormal/transient close codes that should trigger reconnect.
 */
export function closeCodeMessage(code: number): string | null {
  switch (code) {
    case CLOSE.superseded:
      return "This interview was opened in another tab or window. Click Resume to continue here.";
    case CLOSE.auth:
      return "Authentication failed or recording consent is missing. Reload and grant consent to continue.";
    case CLOSE.notFound:
      return "Interview session not found. It may have expired or been deleted.";
    case CLOSE.notLive:
      return "This interview session is not active or cannot be resumed.";
    case CLOSE.capacity:
      return "Gyan is currently at capacity or has reached its daily limit. Please try again later.";
    default:
      return null;
  }
}

export function initialInterviewSnapshot(): InterviewSnapshot {
  return {
    status: "idle",
    serverState: null,
    topic: null,
    clock: { elapsed_s: 0, limit_s: 0 },
    captions: [],
    notice: null,
    userSpeaking: false,
    aiSpeaking: false,
    metrics: [],
    endedReportPath: null,
    error: null,
  };
}

/**
 * Framework-agnostic WebSocket protocol client for `/ws/interview/{sessionId}`.
 * Handles auth handshake, bounded silence-shedding uplink queue, downlink
 * generation filtering, speakers-mode gating, single-clock ear-to-ear metrics,
 * and exponential reconnect backoff.
 */
export class InterviewConnection {
  private options: UseInterviewOptions;
  private callbacks: InterviewConnectionCallbacks;
  private createWebSocket: (url: string) => WebSocketLike;
  private now: () => number;
  private setTimer: (fn: () => void, ms: number) => ReturnType<typeof setTimeout>;
  private clearTimer: (id: ReturnType<typeof setTimeout>) => void;
  private maxPreSocketFrames: number;
  private maxBufferedAmount: number;
  private backoffMs: readonly number[];
  private pingIntervalMs: number;
  private endSessionRest: (sessionId: string) => Promise<void>;
  private fetchSessionStatus: (sessionId: string) => Promise<string>;

  private ws: WebSocketLike | null = null;
  private isReady = false;
  private hasBeenReady = false;
  private initialMode: "start" | "resume" = "start";
  private intentionalClose = false;
  private endingRequested = false;
  private endInFlight = false;
  private ended = false;

  private reconnectAttempt = 0;
  private reconnectTimer: ReturnType<typeof setTimeout> | null = null;
  private pingTimer: ReturnType<typeof setTimeout> | null = null;
  private duckTimer: ReturnType<typeof setTimeout> | null = null;

  private uplinkQueue: QueuedUplinkFrame[] = [];
  private flushedUpToGen = 0;
  private activePlaybackGen = 0;
  /** Last gen whose `started` reached the server; a reopened gen is not announced twice. */
  private announcedPlaybackGen = 0;
  private activePlayedMs = 0;
  private playbackStartedPerfMs = 0;
  private speechOnsetPerfMs: number | null = null;

  private lastVoicedAudioTime: number | null = null;
  private latestInterviewerSeq = 0;
  private lastMetricsSentSeq = 0;
  private pendingClientMetric: { gen: number; earToEarMs: number } | null = null;
  private lastRttMs: number | null = null;

  private snapshot: InterviewSnapshot = initialInterviewSnapshot();

  constructor(
    options: UseInterviewOptions,
    callbacks: InterviewConnectionCallbacks = {},
    deps: InterviewConnectionDeps = {},
  ) {
    this.options = options;
    this.callbacks = callbacks;
    this.createWebSocket =
      deps.createWebSocket ?? ((url) => new WebSocket(url) as unknown as WebSocketLike);
    this.now = deps.now ?? (() => (typeof performance !== "undefined" ? performance.now() : Date.now()));
    this.setTimer = deps.setTimer ?? ((fn, ms) => setTimeout(fn, ms));
    this.clearTimer = deps.clearTimer ?? ((id) => clearTimeout(id));
    this.maxPreSocketFrames = deps.maxPreSocketFrames ?? DEFAULT_MAX_PRE_SOCKET_FRAMES;
    this.maxBufferedAmount = deps.maxBufferedAmount ?? DEFAULT_MAX_BUFFERED_AMOUNT;
    this.backoffMs = deps.backoffMs ?? DEFAULT_BACKOFF_MS;
    this.pingIntervalMs = deps.pingIntervalMs ?? DEFAULT_PING_INTERVAL_MS;
    this.endSessionRest = deps.endSessionRest ?? endSession;
    this.fetchSessionStatus =
      deps.fetchSessionStatus ?? (async (id) => (await getSession(id)).status);
  }

  getSnapshot(): InterviewSnapshot {
    return this.snapshot;
  }

  getLastRttMs(): number | null {
    return this.lastRttMs;
  }

  updateOptions(next: UseInterviewOptions): void {
    this.options = next;
  }

  /**
   * Open the interview WebSocket in "start" or "resume" mode.
   * Manual calls reset reconnect backoff and clear previous error state.
   */
  connect(mode: "start" | "resume"): void {
    if (this.endInFlight || this.hasEnded) return;
    this.clearReconnectTimer();
    this.clearPingTimer();
    this.clearDuckTimer();
    this.detachAndCloseSocket();

    this.intentionalClose = false;
    this.endingRequested = false;
    this.ended = false;
    this.isReady = false;
    this.hasBeenReady = false;
    this.initialMode = mode;
    this.reconnectAttempt = 0;

    this.patchSnapshot({
      status: "connecting",
      error: null,
    });
    this.openSocket(mode);
  }

  private openSocket(mode: "start" | "resume"): void {
    const url = `${wsBaseFromApi(this.options.apiUrl)}/ws/interview/${this.options.sessionId}`;
    const ws = this.createWebSocket(url);
    ws.binaryType = "arraybuffer";
    this.ws = ws;

    ws.onopen = () => {
      if (this.ws !== ws) return;
      this.sendJsonRaw(ws, {
        t: "auth",
        owner_key: this.options.ownerKey,
        mode,
        echo_mode: this.options.echoMode,
      });
    };

    ws.onmessage = (ev) => {
      if (this.ws !== ws) return;
      if (ev.data instanceof ArrayBuffer) {
        this.handleDownlinkBinary(ev.data);
      } else if (typeof ev.data === "string") {
        this.handleDownlinkJson(ev.data);
      }
    };

    ws.onerror = () => {
      // Browser WebSockets always follow onerror with onclose; let onclose drive reconnect/error.
    };

    ws.onclose = (ev) => {
      if (this.ws !== ws) return;
      this.ws = null;
      this.isReady = false;
      this.clearPingTimer();
      this.clearDuckTimer();

      // Stop any active playback on disconnect so stale TTS never lingers
      if (this.snapshot.aiSpeaking || this.activePlaybackGen > 0) {
        if (this.activePlaybackGen > 0) {
          this.callbacks.onFlush?.(this.activePlaybackGen);
        }
        this.callbacks.onDuck?.(1.0, 10);
        if (this.options.echoMode === "speakers") {
          this.callbacks.onSetMicGated?.(false);
        }
      }

      if (this.intentionalClose || this.ended) {
        return;
      }

      const code = typeof ev?.code === "number" ? ev.code : 1006;
      const terminalMsg = closeCodeMessage(code);
      if (terminalMsg !== null) {
        this.patchSnapshot({
          status: "error",
          aiSpeaking: false,
          error: terminalMsg,
        });
        if (code === CLOSE.notLive) {
          void this.openReportIfSessionEnded();
        }
        return;
      }

      if (code === 1000) {
        this.patchSnapshot({
          status: this.endingRequested ? "ended" : "idle",
          aiSpeaking: false,
        });
        return;
      }

      // Abnormal close: exponential backoff 0.5 / 1 / 2 / 4 s -> then "error" with manual resume
      if (this.reconnectAttempt < this.backoffMs.length) {
        const delayMs = this.backoffMs[this.reconnectAttempt++];
        this.patchSnapshot({
          status: "reconnecting",
          aiSpeaking: false,
        });
        this.reconnectTimer = this.setTimer(() => {
          this.reconnectTimer = null;
          if (!this.intentionalClose && !this.ended) {
            this.openSocket(this.hasBeenReady ? "resume" : this.initialMode);
          }
        }, delayMs);
      } else {
        this.patchSnapshot({
          status: "error",
          aiSpeaking: false,
          error: "Connection lost after multiple retry attempts. Click Resume to reconnect.",
        });
      }
    };
  }

  /**
   * Queue and send a continuous 1,024-byte (512-sample, 16 kHz PCM16) uplink frame.
   * Enforces bounded pre-socket buffer and bufferedAmount cap by dropping oldest
   * silence frames first without ever reordering surviving frames.
   */
  sendAudioFrame(
    buffer: ArrayBuffer,
    voiced: boolean,
    lastVoicedAudioTime: number | null,
  ): void {
    if (lastVoicedAudioTime !== null && voiced) {
      this.lastVoicedAudioTime = lastVoicedAudioTime;
    }
    if (buffer.byteLength !== UPLINK_FRAME_BYTES) return;
    if (this.intentionalClose || this.ended) return;

    this.uplinkQueue.push({ buffer, voiced });
    this.trimUplinkQueue();
    this.drainUplinkQueue();
  }

  private trimUplinkQueue(): void {
    while (this.uplinkQueue.length > this.maxPreSocketFrames) {
      const oldestSilenceIdx = this.uplinkQueue.findIndex((item) => !item.voiced);
      if (oldestSilenceIdx !== -1) {
        this.uplinkQueue.splice(oldestSilenceIdx, 1);
      } else {
        this.uplinkQueue.shift();
      }
    }
  }

  private drainUplinkQueue(): void {
    const ws = this.ws;
    if (!ws || ws.readyState !== 1 || !this.isReady) return;

    while (this.uplinkQueue.length > 0) {
      if (ws.bufferedAmount >= this.maxBufferedAmount) {
        break;
      }
      const next = this.uplinkQueue.shift()!;
      ws.send(next.buffer);
    }
  }

  private handleDownlinkBinary(data: ArrayBuffer): void {
    if (data.byteLength < DOWNLINK_HEADER_BYTES) return;
    const { gen, seq, pcm } = parseDownlinkHeader(data);
    if (gen <= this.flushedUpToGen) return;
    if (pcm.byteLength === 0) return;

    if (gen > this.activePlaybackGen) {
      this.activePlaybackGen = gen;
      this.activePlayedMs = 0;
    }
    if (this.options.echoMode === "speakers") {
      this.callbacks.onSetMicGated?.(true);
    }

    const pcmBuf =
      pcm.buffer instanceof ArrayBuffer
        ? pcm.buffer
        : new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength).slice().buffer;
    this.callbacks.onAudioChunk?.(gen, seq, pcmBuf);
  }

  private handleDownlinkJson(raw: string): void {
    const msg = decodeServerMessage(raw);
    if (!msg) return;

    switch (msg.t) {
      case "ready": {
        this.isReady = true;
        this.hasBeenReady = true;
        this.reconnectAttempt = 0;
        // Each new WebSocket attaches to a fresh server SessionRuntime whose gen
        // counter starts from 1; reset client & worklet gen tracking cleanly.
        this.flushedUpToGen = 0;
        this.activePlaybackGen = 0;
        this.announcedPlaybackGen = 0;
        this.activePlayedMs = 0;
        this.pendingClientMetric = null;
        this.lastVoicedAudioTime = null;
        this.speechOnsetPerfMs = null;
        this.callbacks.onResetPlayback?.();
        if (this.options.echoMode === "speakers") {
          this.callbacks.onSetMicGated?.(false);
        }
        this.patchSnapshot({
          status: "live",
          aiSpeaking: false,
          error: null,
        });
        this.scheduleNextPing();
        this.drainUplinkQueue();
        break;
      }

      case "state": {
        this.patchSnapshot({
          serverState: msg.state,
          clock: { elapsed_s: msg.clock_s, limit_s: msg.limit_s },
          topic: msg.topic,
        });
        break;
      }

      case "caption": {
        const captions = this.upsertCaption(this.snapshot.captions, {
          role: msg.role,
          seq: msg.seq,
          text: msg.text,
          final: msg.final,
        });
        let metrics = this.snapshot.metrics;
        if (msg.role === "interviewer") {
          if (msg.seq > this.latestInterviewerSeq) {
            this.latestInterviewerSeq = msg.seq;
          }
          metrics = this.flushPendingClientMetric(metrics);
        }
        this.patchSnapshot({ captions, metrics });
        break;
      }

      case "flush": {
        if (msg.gen > this.flushedUpToGen) {
          this.flushedUpToGen = msg.gen;
        }
        this.callbacks.onFlush?.(msg.gen);
        this.clearDuckTimer();
        this.callbacks.onDuck?.(1.0, 20);

        if (this.snapshot.aiSpeaking && this.activePlaybackGen <= msg.gen) {
          if (this.speechOnsetPerfMs !== null) {
            const stopMs = Math.max(0, Math.round(this.now() - this.speechOnsetPerfMs));
            this.speechOnsetPerfMs = null;
            this.sendJson({
              t: "client_metrics",
              seq: this.latestInterviewerSeq || msg.gen,
              ear_to_ear_ms: null,
              stop_ms: stopMs,
            });
          }
          if (this.options.echoMode === "speakers") {
            this.callbacks.onSetMicGated?.(false);
          }
          this.patchSnapshot({ aiSpeaking: false });
        } else if (this.options.echoMode === "speakers" && this.activePlaybackGen <= msg.gen) {
          this.callbacks.onSetMicGated?.(false);
        }
        break;
      }

      case "turn_saved": {
        if (this.snapshot.notice?.code === "not_saved_yet") {
          this.patchSnapshot({ notice: null });
        }
        break;
      }

      case "notice": {
        this.patchSnapshot({
          notice: { code: msg.code, message: msg.message },
        });
        break;
      }

      case "turn_metrics": {
        let metrics = this.snapshot.metrics;
        if (msg.seq > this.latestInterviewerSeq) {
          this.latestInterviewerSeq = msg.seq;
          metrics = this.flushPendingClientMetric(metrics);
        }
        metrics = this.upsertMetric(metrics, msg.seq, undefined, msg.spans);
        this.patchSnapshot({ metrics });
        break;
      }

      case "ended": {
        this.ended = true;
        this.clearReconnectTimer();
        this.clearPingTimer();
        this.clearDuckTimer();
        this.uplinkQueue = [];
        if (this.options.echoMode === "speakers") {
          this.callbacks.onSetMicGated?.(false);
        }
        this.patchSnapshot({
          status: "ended",
          aiSpeaking: false,
          userSpeaking: false,
          endedReportPath: msg.report_path,
          error:
            msg.reason === "error"
              ? "The interview ended due to a server error. Your saved transcript is in the report."
              : this.snapshot.error,
        });
        this.callbacks.onEnded?.();
        break;
      }

      case "pong": {
        this.lastRttMs = Math.max(0, Math.round(this.now() - msg.at_ms));
        break;
      }
    }
  }

  /** Forward capture worklet VAD edge and handle headset-mode Stage 1 ducking. */
  handleVad(speaking: boolean, lastVoicedAudioTime: number | null): void {
    if (lastVoicedAudioTime !== null) {
      this.lastVoicedAudioTime = lastVoicedAudioTime;
    }

    this.sendJson({
      t: "vad",
      speaking,
      at_ms: Math.round(this.now()),
    });

    if (this.options.echoMode === "headset" && this.snapshot.aiSpeaking) {
      if (speaking) {
        const sincePlaybackStart = this.now() - this.playbackStartedPerfMs;
        if (sincePlaybackStart >= HEADSET_VAD_GRACE_MS) {
          this.speechOnsetPerfMs = this.now();
          this.clearDuckTimer();
          this.duckTimer = this.setTimer(() => {
            this.duckTimer = null;
            if (this.snapshot.userSpeaking && this.snapshot.aiSpeaking) {
              this.callbacks.onDuck?.(HEADSET_DUCK_GAIN, 20);
            }
          }, HEADSET_DUCK_DELAY_MS);
        }
      } else {
        this.clearDuckTimer();
        this.speechOnsetPerfMs = null;
        this.callbacks.onDuck?.(1.0, 60);
      }
    } else if (!speaking) {
      this.clearDuckTimer();
      this.speechOnsetPerfMs = null;
    }

    if (this.snapshot.userSpeaking !== speaking) {
      this.patchSnapshot({ userSpeaking: speaking });
    }
  }

  /** Handle playback worklet first non-silent sample for `gen`. */
  handlePlaybackStarted(gen: number, playedMs: number, audioTimeSec: number): void {
    if (gen <= this.flushedUpToGen) return;

    this.activePlaybackGen = gen;
    this.activePlayedMs = playedMs;
    this.playbackStartedPerfMs = this.now();

    if (this.options.echoMode === "speakers") {
      this.callbacks.onSetMicGated?.(true);
    }

    if (gen === this.announcedPlaybackGen) {
      // A late clause of a reply the server already timed: keep its timing anchored to the
      // first start, and don't turn the gap's sounds into an ear-to-ear sample.
      this.lastVoicedAudioTime = null;
      this.patchSnapshot({ aiSpeaking: true });
      return;
    }
    this.announcedPlaybackGen = gen;

    this.sendJson({
      t: "playback",
      gen,
      event: "started",
      played_ms: playedMs,
    });

    let metrics = this.snapshot.metrics;
    if (this.lastVoicedAudioTime !== null && audioTimeSec > this.lastVoicedAudioTime) {
      const outputLatencySec = this.callbacks.getOutputLatencySec?.() ?? 0;
      const earToEarMs = Math.round(
        (audioTimeSec + outputLatencySec - this.lastVoicedAudioTime) * 1000,
      );
      this.lastVoicedAudioTime = null;

      if (earToEarMs >= 0 && earToEarMs < 60_000) {
        if (this.latestInterviewerSeq > this.lastMetricsSentSeq) {
          const seq = this.latestInterviewerSeq;
          this.lastMetricsSentSeq = seq;
          metrics = this.upsertMetric(metrics, seq, earToEarMs);
          this.sendJson({
            t: "client_metrics",
            seq,
            ear_to_ear_ms: earToEarMs,
            stop_ms: null,
          });
        } else {
          this.pendingClientMetric = { gen, earToEarMs };
        }
      }
    }

    this.patchSnapshot({ aiSpeaking: true, metrics });
  }

  /** Track periodic playback progress (~50 ms) for accurate interrupt `played_ms`. */
  handlePlaybackProgress(gen: number, playedMs: number): void {
    if (gen <= this.flushedUpToGen) return;
    if (gen === this.activePlaybackGen) {
      this.activePlayedMs = playedMs;
    }
  }

  /** Handle playback worklet drain completion for `gen`. */
  handlePlaybackDone(gen: number, playedMs: number): void {
    if (gen <= this.flushedUpToGen) return;
    this.activePlayedMs = playedMs;

    this.sendJson({
      t: "playback",
      gen,
      event: "done",
      played_ms: playedMs,
    });

    if (gen === this.activePlaybackGen) {
      this.clearDuckTimer();
      this.callbacks.onDuck?.(1.0, 20);
      if (this.options.echoMode === "speakers") {
        this.callbacks.onSetMicGated?.(false);
      }
      this.patchSnapshot({ aiSpeaking: false });
    }
  }

  /** Candidate clicked Done / pressed Space while listening. */
  doneSpeaking(): void {
    this.sendJson({ t: "done_speaking" });
  }

  /** Candidate clicked Interrupt / pressed Space while AI is speaking. */
  interrupt(): void {
    const gen = this.activePlaybackGen;
    const playedMs = this.activePlayedMs;

    if (gen > 0) {
      if (gen > this.flushedUpToGen) {
        this.flushedUpToGen = gen;
      }
      this.callbacks.onFlush?.(gen);
    }

    this.clearDuckTimer();
    this.callbacks.onDuck?.(1.0, 10);
    if (this.options.echoMode === "speakers") {
      this.callbacks.onSetMicGated?.(false);
    }

    this.sendJson({
      t: "interrupt",
      gen,
      played_ms: playedMs,
    });

    if (gen > 0) {
      const stopMs =
        this.speechOnsetPerfMs !== null
          ? Math.max(0, Math.round(this.now() - this.speechOnsetPerfMs))
          : 0;
      this.speechOnsetPerfMs = null;
      this.sendJson({
        t: "client_metrics",
        seq: this.latestInterviewerSeq || gen,
        ear_to_ear_ms: null,
        stop_ms: stopMs,
      });
    }

    if (this.snapshot.aiSpeaking) {
      this.patchSnapshot({ aiSpeaking: false });
    }
  }

  /** Send a typed fallback answer (clamped to protocol limit of 2,000 chars). */
  sendText(text: string): void {
    const trimmed = text.trim().slice(0, TEXT_ANSWER_MAX_CHARS);
    if (!trimmed) return;
    this.sendJson({ t: "text_answer", text: trimmed });
  }

  /** True while an End sent over REST has not settled. */
  get isEnding(): boolean {
    return this.endInFlight;
  }

  /** True once the interview has ended and its report is open; it cannot be reconnected. */
  get hasEnded(): boolean {
    return this.snapshot.status === "ended";
  }

  /** Candidate requests to end the interview; uses REST when no socket is open. */
  end(): void {
    this.endingRequested = true;
    if (this.ws && this.ws.readyState === 1) {
      this.sendJson({ t: "end" });
      return;
    }
    void this.endOverRest();
  }

  private async endOverRest(): Promise<void> {
    if (this.ended) return;
    this.ended = true;
    this.endInFlight = true;
    this.clearReconnectTimer();
    this.clearPingTimer();
    this.clearDuckTimer();
    this.detachAndCloseSocket();
    this.uplinkQueue = [];
    // Hides the reconnect banner (and its Resume button) until the end settles.
    this.patchSnapshot({ aiSpeaking: false, error: null });
    try {
      await this.endSessionRest(this.options.sessionId);
    } catch {
      this.endInFlight = false;
      this.ended = false;
      this.patchSnapshot({
        status: "error",
        aiSpeaking: false,
        error: "Could not end the interview right now. Check your connection and try End again.",
      });
      return;
    }
    this.endInFlight = false;
    this.finishWithReport();
  }

  private async openReportIfSessionEnded(): Promise<void> {
    let status: string;
    try {
      status = await this.fetchSessionStatus(this.options.sessionId);
    } catch {
      return;
    }
    if (this.intentionalClose || this.ended || this.ws !== null) return;
    if (status === "analyzing" || status === "ready") {
      this.ended = true;
      this.finishWithReport();
    }
  }

  private finishWithReport(): void {
    if (this.options.echoMode === "speakers") {
      this.callbacks.onSetMicGated?.(false);
    }
    this.patchSnapshot({
      status: "ended",
      aiSpeaking: false,
      userSpeaking: false,
      endedReportPath: `/s/${encodeURIComponent(this.options.sessionId)}/report`,
      error: null,
    });
    this.callbacks.onEnded?.();
  }

  /** Close socket and cancel all timers without triggering reconnect. */
  close(): void {
    this.intentionalClose = true;
    this.isReady = false;
    this.clearReconnectTimer();
    this.clearPingTimer();
    this.clearDuckTimer();
    this.uplinkQueue = [];
    this.detachAndCloseSocket();
  }

  private detachAndCloseSocket(): void {
    const ws = this.ws;
    this.ws = null;
    if (!ws) return;
    ws.onopen = null;
    ws.onmessage = null;
    ws.onerror = null;
    ws.onclose = null;
    try {
      ws.close(1000, "client close");
    } catch {}
  }

  private sendJson(msg: ClientMessage): void {
    const ws = this.ws;
    if (!ws || ws.readyState !== 1) return;
    this.sendJsonRaw(ws, msg);
  }

  private sendJsonRaw(ws: WebSocketLike, msg: ClientMessage): void {
    try {
      ws.send(encodeClientMessage(msg));
    } catch {}
  }

  private flushPendingClientMetric(metrics: TurnMetric[]): TurnMetric[] {
    if (!this.pendingClientMetric) return metrics;
    if (this.latestInterviewerSeq <= this.lastMetricsSentSeq) return metrics;

    const seq = this.latestInterviewerSeq;
    const { earToEarMs } = this.pendingClientMetric;
    this.pendingClientMetric = null;
    this.lastMetricsSentSeq = seq;

    this.sendJson({
      t: "client_metrics",
      seq,
      ear_to_ear_ms: earToEarMs,
      stop_ms: null,
    });

    return this.upsertMetric(metrics, seq, earToEarMs);
  }

  private upsertCaption(list: Caption[], next: Caption): Caption[] {
    const idx = list.findIndex((c) => c.seq === next.seq && c.role === next.role);
    if (idx === -1) {
      return [...list, next];
    }
    const copy = list.slice();
    copy[idx] = next;
    return copy;
  }

  private upsertMetric(
    list: TurnMetric[],
    seq: number,
    earToEarMs?: number | null,
    spans?: Record<string, number | string | null>,
  ): TurnMetric[] {
    const idx = list.findIndex((m) => m.seq === seq);
    if (idx === -1) {
      return [
        ...list,
        {
          seq,
          ear_to_ear_ms: earToEarMs ?? null,
          spans: spans ?? {},
        },
      ];
    }
    const existing = list[idx];
    const copy = list.slice();
    copy[idx] = {
      seq,
      ear_to_ear_ms: earToEarMs !== undefined ? earToEarMs : existing.ear_to_ear_ms,
      spans: spans !== undefined ? { ...existing.spans, ...spans } : existing.spans,
    };
    return copy;
  }

  private scheduleNextPing(): void {
    this.clearPingTimer();
    if (this.pingIntervalMs <= 0) return;
    this.pingTimer = this.setTimer(() => {
      this.pingTimer = null;
      if (this.isReady && this.ws && this.ws.readyState === 1) {
        this.sendJson({ t: "ping", at_ms: Math.round(this.now()) });
        this.scheduleNextPing();
      }
    }, this.pingIntervalMs);
  }

  private clearReconnectTimer(): void {
    if (this.reconnectTimer !== null) {
      this.clearTimer(this.reconnectTimer);
      this.reconnectTimer = null;
    }
  }

  private clearPingTimer(): void {
    if (this.pingTimer !== null) {
      this.clearTimer(this.pingTimer);
      this.pingTimer = null;
    }
  }

  private clearDuckTimer(): void {
    if (this.duckTimer !== null) {
      this.clearTimer(this.duckTimer);
      this.duckTimer = null;
    }
  }

  private patchSnapshot(patch: Partial<InterviewSnapshot>): void {
    this.snapshot = { ...this.snapshot, ...patch };
    this.callbacks.onStateChange?.(this.snapshot);
  }
}
