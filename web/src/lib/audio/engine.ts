// Single-AudioContext capture & playback engine for Gyan.
// Uses ONE native-rate AudioContext for both capture and playback so t0 (last
// voiced capture sample) and t1 (first non-silent playback sample) share one clock.

export interface CaptureFrameEvent {
  buffer: ArrayBuffer; // exact 1,024-byte PCM16 LE mono @ 16 kHz (512 samples)
  level: number; // 0..1 UI level
  rms: number; // linear RMS
  voiced: boolean;
  audioTime: number; // AudioContext seconds at end of frame
  lastVoicedAudioTime: number | null;
}

export interface CaptureVadEvent {
  speaking: boolean;
  audioTime: number;
  lastVoicedAudioTime: number | null;
}

export interface PlaybackStartedEvent {
  gen: number;
  played_ms: number;
  audioTime: number; // AudioContext seconds of first non-silent sample
}

export interface PlaybackProgressEvent {
  gen: number;
  played_ms: number;
  level: number;
}

export interface PlaybackDoneEvent {
  gen: number;
  played_ms: number;
}

export interface AudioEngineCallbacks {
  onFrame?: (event: CaptureFrameEvent) => void;
  onVad?: (event: CaptureVadEvent) => void;
  onPlaybackStarted?: (event: PlaybackStartedEvent) => void;
  onPlaybackProgress?: (event: PlaybackProgressEvent) => void;
  onPlaybackDone?: (event: PlaybackDoneEvent) => void;
  onPlaybackLevel?: (level: number) => void;
  onError?: (error: Error) => void;
}

export interface AudioEngineStartOptions {
  deviceId?: string;
  gated?: boolean;
  vadBoost?: number;
}

export interface AudioEngineStartResult {
  sampleRate: number;
  trackSettings: MediaTrackSettings;
  ecSetting: string | boolean | null;
}

export interface AcquiredMicTrack {
  stream: MediaStream;
  track: MediaStreamTrack;
  settings: MediaTrackSettings;
  ecSetting: string | boolean | null;
}

const CAPTURE_WORKLET_URL = "/worklets/capture-processor.js";
const PLAYBACK_WORKLET_URL = "/worklets/playback-processor.js";
const AUDIO_RESUME_TIMEOUT_MS = 400;

export class AudioActivationError extends Error {
  constructor(message: string) {
    super(message);
    this.name = "AudioActivationError";
  }
}

async function tryResumeContext(ctx: AudioContext): Promise<boolean> {
  if (ctx.state === "running") return true;
  let timer: ReturnType<typeof setTimeout> | null = null;
  try {
    await Promise.race([
      ctx.resume().catch(() => {}),
      new Promise<void>((resolve) => {
        timer = setTimeout(resolve, AUDIO_RESUME_TIMEOUT_MS);
      }),
    ]);
  } finally {
    if (timer !== null) clearTimeout(timer);
  }
  return (ctx.state as AudioContextState) === "running";
}

/**
 * Inspect MediaTrackCapabilities and choose echoCancellation: "all" when the
 * browser explicitly lists it (Chromium M139+ system/WebAudio AEC), else true.
 */
export function selectEchoCancellation(
  capabilities: MediaTrackCapabilities | null | undefined,
): "all" | true {
  if (!capabilities) return true;
  const ec = (capabilities as Record<string, unknown>).echoCancellation;
  if (Array.isArray(ec) && ec.includes("all")) {
    return "all";
  }
  return true;
}

/**
 * Build initial getUserMedia constraints for mono voice capture.
 */
export function buildMicConstraints(deviceId?: string): MediaStreamConstraints {
  const audio: MediaTrackConstraints = {
    echoCancellation: true,
    noiseSuppression: true,
    autoGainControl: true,
    channelCount: 1,
  };
  const trimmed = deviceId?.trim();
  if (trimmed) {
    audio.deviceId = { exact: trimmed };
  }
  return { audio, video: false };
}

/** Build AudioEngine.start options from client-only session preferences. */
export function buildEngineStartOptions(
  deviceId?: string,
  gated = false,
): AudioEngineStartOptions {
  const trimmed = deviceId?.trim();
  return trimmed ? { deviceId: trimmed, gated } : { gated };
}

// A saved mic can disappear (headset unplugged, id rotated); the live room and resume
// gate have no device picker, so fall back to the default mic instead of failing.
const STALE_DEVICE_ERRORS = new Set(["OverconstrainedError", "NotFoundError"]);

async function getUserMediaWithFallback(
  md: MediaDevices,
  deviceId?: string,
): Promise<MediaStream> {
  try {
    return await md.getUserMedia(buildMicConstraints(deviceId));
  } catch (err) {
    const name = (err as { name?: string } | null)?.name ?? "";
    if (!deviceId?.trim() || !STALE_DEVICE_ERRORS.has(name)) throw err;
    console.warn("[gyan-audio] chosen microphone unavailable; using the default microphone");
    return md.getUserMedia(buildMicConstraints(undefined));
  }
}

/**
 * Acquire a microphone MediaStreamTrack, upgrade echoCancellation to "all" when
 * getCapabilities() advertises it, and log track.getSettings().
 */
export async function acquireMicTrack(
  deviceId?: string,
  mediaDevices?: MediaDevices,
): Promise<AcquiredMicTrack> {
  const md =
    mediaDevices ??
    (typeof navigator !== "undefined" ? navigator.mediaDevices : undefined);
  if (!md || typeof md.getUserMedia !== "function") {
    throw new Error("Microphone capture is unavailable in this browser.");
  }

  const stream = await getUserMediaWithFallback(md, deviceId);
  const track = stream.getAudioTracks()[0];
  if (!track) {
    for (const t of stream.getTracks()) t.stop();
    throw new Error("No audio track was returned by the microphone.");
  }

  try {
    const caps =
      typeof track.getCapabilities === "function" ? track.getCapabilities() : null;
    const preferredEc = selectEchoCancellation(caps);
    if (preferredEc === "all" && typeof track.applyConstraints === "function") {
      try {
        await track.applyConstraints({
          echoCancellation: "all" as unknown as boolean,
          noiseSuppression: true,
          autoGainControl: true,
          channelCount: 1,
        });
      } catch (err) {
        console.warn("[gyan/audio] applyConstraints(echoCancellation:'all') fell back to true:", err);
      }
    }
  } catch (err) {
    console.warn("[gyan/audio] getCapabilities inspection failed:", err);
  }

  const settings = typeof track.getSettings === "function" ? track.getSettings() : {};
  console.info("[gyan/audio] mic track settings:", settings);
  const rawEc = (settings as Record<string, unknown>).echoCancellation;
  const ecSetting =
    typeof rawEc === "string" || typeof rawEc === "boolean" ? rawEc : null;

  return { stream, track, settings, ecSetting };
}

/**
 * Map a browser getUserMedia DOMException into a clear user-facing error message.
 */
export function formatMicError(err: unknown): string {
  if (err instanceof Error) {
    switch (err.name) {
      case "NotAllowedError":
      case "PermissionDeniedError":
        return "Microphone access was denied. Allow microphone permission in your browser and try again.";
      case "NotFoundError":
      case "DevicesNotFoundError":
        return "No microphone was found. Connect a microphone and try again.";
      case "NotReadableError":
      case "TrackStartError":
        return "Your microphone is in use by another app or unavailable. Close other apps using the mic and try again.";
      case "OverconstrainedError":
        return "The selected microphone could not be opened. Try switching to the default microphone.";
      default:
        return err.message || "Could not start microphone audio.";
    }
  }
  return "Could not start microphone audio.";
}

/**
 * Owns ONE native-rate AudioContext, mic capture worklet, and TTS playback worklet.
 */
export class AudioEngine {
  private callbacks: AudioEngineCallbacks;
  private ctx: AudioContext | null = null;
  private stream: MediaStream | null = null;
  private sourceNode: MediaStreamAudioSourceNode | null = null;
  private captureNode: AudioWorkletNode | null = null;
  private zeroGainNode: GainNode | null = null;
  private playbackNode: AudioWorkletNode | null = null;
  private trackSettings: MediaTrackSettings | null = null;
  private ecSetting: string | boolean | null = null;
  private closed = false;
  private startPromise: Promise<AudioEngineStartResult> | null = null;

  constructor(callbacks: AudioEngineCallbacks = {}) {
    this.callbacks = callbacks;
  }

  get isRunning(): boolean {
    return this.ctx !== null && !this.closed && this.captureNode !== null;
  }

  /**
   * Acquire mic, create/resume ONE native-rate AudioContext, load both worklets,
   * and wire the audio graph. Must be invoked from a user gesture.
   */
  async start(options: AudioEngineStartOptions = {}): Promise<AudioEngineStartResult> {
    if (this.ctx && !this.closed && this.captureNode && this.playbackNode) {
      if (this.ctx.state === "suspended") {
        const resumed = await tryResumeContext(this.ctx);
        if (!resumed) {
          throw new AudioActivationError(
            "Audio playback is paused by the browser. Click Start voice session to enable audio.",
          );
        }
      }
      if (typeof options.gated === "boolean") {
        this.setGated(options.gated);
      }
      if (typeof options.vadBoost === "number") {
        this.setVadBoost(options.vadBoost);
      }
      return {
        sampleRate: this.ctx.sampleRate,
        trackSettings: this.trackSettings ?? {},
        ecSetting: this.ecSetting,
      };
    }

    if (this.startPromise) {
      return this.startPromise;
    }

    this.closed = false;
    this.startPromise = this._startInternal(options).finally(() => {
      this.startPromise = null;
    });
    return this.startPromise;
  }

  private async _startInternal(
    options: AudioEngineStartOptions,
  ): Promise<AudioEngineStartResult> {
    if (typeof window === "undefined" || typeof AudioContext === "undefined") {
      throw new Error("Web Audio API is unavailable in this environment.");
    }

    // Create ONE native-rate AudioContext and kick off resume() synchronously
    // inside the user gesture before awaiting async I/O.
    const ctx = new AudioContext();
    this.ctx = ctx;
    if (ctx.state === "suspended") {
      void ctx.resume().catch(() => {});
    }

    try {
      // Load local worklets first so a worklet failure cannot orphan a pending getUserMedia stream.
      await Promise.all([
        ctx.audioWorklet.addModule(CAPTURE_WORKLET_URL),
        ctx.audioWorklet.addModule(PLAYBACK_WORKLET_URL),
      ]);

      if (this.closed) {
        if (ctx.state !== "closed") {
          await ctx.close().catch(() => {});
        }
        throw new Error("AudioEngine closed during startup.");
      }

      const acquired = await acquireMicTrack(options.deviceId);
      if (this.closed) {
        for (const t of acquired.stream.getTracks()) t.stop();
        if (ctx.state !== "closed") {
          await ctx.close().catch(() => {});
        }
        throw new Error("AudioEngine closed during startup.");
      }

      this.stream = acquired.stream;
      this.trackSettings = acquired.settings;
      this.ecSetting = acquired.ecSetting;

      // Ensure AudioContext actually transitioned to running (never hang if activation expired).
      const running = await tryResumeContext(ctx);
      if (!running) {
        throw new AudioActivationError(
          "Audio playback requires a click to start. Click Start voice session to begin.",
        );
      }

      if (this.closed) {
        await this.close();
        throw new Error("AudioEngine closed during startup.");
      }

      // Capture chain: mic -> captureNode -> zeroGain(0) -> destination
      // Connecting through gain=0 ensures all browsers reliably pull captureNode.process()
      // while guaranteeing zero mic audio reaches the speaker.
      const source = ctx.createMediaStreamSource(acquired.stream);
      const captureNode = new AudioWorkletNode(ctx, "gyan-capture-processor", {
        numberOfInputs: 1,
        numberOfOutputs: 1,
        outputChannelCount: [1],
      });
      const zeroGain = ctx.createGain();
      zeroGain.gain.value = 0;

      captureNode.port.onmessage = (event: MessageEvent) => {
        const msg = event.data as Record<string, unknown> | null;
        if (!msg || typeof msg.type !== "string") return;
        if (msg.type === "frame" && msg.buffer instanceof ArrayBuffer) {
          this.callbacks.onFrame?.({
            buffer: msg.buffer,
            level: typeof msg.level === "number" ? msg.level : 0,
            rms: typeof msg.rms === "number" ? msg.rms : 0,
            voiced: Boolean(msg.voiced),
            audioTime: typeof msg.audioTime === "number" ? msg.audioTime : ctx.currentTime,
            lastVoicedAudioTime:
              typeof msg.lastVoicedAudioTime === "number" ? msg.lastVoicedAudioTime : null,
          });
        } else if (msg.type === "vad") {
          this.callbacks.onVad?.({
            speaking: Boolean(msg.speaking),
            audioTime: typeof msg.audioTime === "number" ? msg.audioTime : ctx.currentTime,
            lastVoicedAudioTime:
              typeof msg.lastVoicedAudioTime === "number" ? msg.lastVoicedAudioTime : null,
          });
        }
      };

      captureNode.onprocessorerror = (ev) => {
        this.callbacks.onError?.(
          new Error(`Capture AudioWorklet error: ${String(ev)}`),
        );
      };

      source.connect(captureNode);
      captureNode.connect(zeroGain);
      zeroGain.connect(ctx.destination);

      // Playback chain: playbackNode -> destination (same AudioContext!)
      const playbackNode = new AudioWorkletNode(ctx, "gyan-playback-processor", {
        numberOfInputs: 0,
        numberOfOutputs: 1,
        outputChannelCount: [1],
      });

      playbackNode.port.onmessage = (event: MessageEvent) => {
        const msg = event.data as Record<string, unknown> | null;
        if (!msg || typeof msg.type !== "string") return;
        switch (msg.type) {
          case "started":
            this.callbacks.onPlaybackStarted?.({
              gen: Number(msg.gen ?? 0),
              played_ms: Number(msg.played_ms ?? 0),
              audioTime:
                typeof msg.audioTime === "number" ? msg.audioTime : ctx.currentTime,
            });
            break;
          case "progress":
            this.callbacks.onPlaybackProgress?.({
              gen: Number(msg.gen ?? 0),
              played_ms: Number(msg.played_ms ?? 0),
              level: Number(msg.level ?? 0),
            });
            break;
          case "done":
            this.callbacks.onPlaybackDone?.({
              gen: Number(msg.gen ?? 0),
              played_ms: Number(msg.played_ms ?? 0),
            });
            break;
          case "level":
            this.callbacks.onPlaybackLevel?.(Number(msg.level ?? 0));
            break;
          default:
            break;
        }
      };

      playbackNode.onprocessorerror = (ev) => {
        this.callbacks.onError?.(
          new Error(`Playback AudioWorklet error: ${String(ev)}`),
        );
      };

      playbackNode.connect(ctx.destination);

      this.sourceNode = source;
      this.captureNode = captureNode;
      this.zeroGainNode = zeroGain;
      this.playbackNode = playbackNode;

      if (typeof options.gated === "boolean") {
        this.setGated(options.gated);
      }
      if (typeof options.vadBoost === "number") {
        this.setVadBoost(options.vadBoost);
      }

      return {
        sampleRate: ctx.sampleRate,
        trackSettings: acquired.settings,
        ecSetting: acquired.ecSetting,
      };
    } catch (err) {
      await this.close();
      throw err;
    }
  }

  /** Gate mic capture (speakers mode during AI playback: sends zero-filled frames). */
  setGated(gated: boolean): void {
    this.captureNode?.port.postMessage({ type: "setGated", gated });
  }

  /** Adjust local VAD threshold boost multiplier (>= 1). */
  setVadBoost(boost: number): void {
    this.captureNode?.port.postMessage({ type: "setVadBoost", boost });
  }

  /** Enqueue a 24 kHz PCM16 LE mono chunk (transferred zero-copy to worklet). */
  enqueueAudio(gen: number, seq: number, pcmBuffer: ArrayBuffer): void {
    if (!this.playbackNode || this.closed) return;
    this.playbackNode.port.postMessage(
      { type: "chunk", gen, seq, buffer: pcmBuffer },
      [pcmBuffer],
    );
  }

  /** Drop all queued & active playback audio for generations <= gen. */
  flushPlayback(gen: number): void {
    this.playbackNode?.port.postMessage({ type: "flush", gen });
  }

  /** Reset playback queue and generation counters (e.g. on WebSocket reconnect). */
  resetPlayback(): void {
    this.playbackNode?.port.postMessage({ type: "reset" });
  }

  /** Smoothly ramp playback output gain (e.g. 0.25 for -12 dB duck, 1.0 to restore). */
  duckPlayback(gain: number, rampMs = 20): void {
    this.playbackNode?.port.postMessage({ type: "duck", gain, rampMs });
  }

  /** Output device latency in seconds from the single AudioContext (0 if unsupported). */
  getOutputLatencySec(): number {
    if (!this.ctx) return 0;
    const out = this.ctx.outputLatency;
    if (typeof out === "number" && Number.isFinite(out) && out >= 0) {
      return out;
    }
    return 0;
  }

  getCurrentTime(): number {
    return this.ctx ? this.ctx.currentTime : 0;
  }

  getSampleRate(): number {
    return this.ctx ? this.ctx.sampleRate : 0;
  }

  getTrackSettings(): MediaTrackSettings | null {
    return this.trackSettings;
  }

  getEcSetting(): string | boolean | null {
    return this.ecSetting;
  }

  /** Stop mic tracks, disconnect nodes, and close the AudioContext. Idempotent. */
  async close(): Promise<void> {
    this.closed = true;

    const capture = this.captureNode;
    const playback = this.playbackNode;
    const source = this.sourceNode;
    const zeroGain = this.zeroGainNode;
    const stream = this.stream;
    const ctx = this.ctx;

    this.captureNode = null;
    this.playbackNode = null;
    this.sourceNode = null;
    this.zeroGainNode = null;
    this.stream = null;
    this.ctx = null;

    if (capture) {
      capture.port.onmessage = null;
      try {
        capture.disconnect();
      } catch {}
    }
    if (playback) {
      playback.port.onmessage = null;
      try {
        playback.disconnect();
      } catch {}
    }
    if (source) {
      try {
        source.disconnect();
      } catch {}
    }
    if (zeroGain) {
      try {
        zeroGain.disconnect();
      } catch {}
    }
    if (stream) {
      for (const track of stream.getTracks()) {
        try {
          track.stop();
        } catch {}
      }
    }
    if (ctx && ctx.state !== "closed") {
      try {
        await ctx.close();
      } catch {}
    }
  }
}
