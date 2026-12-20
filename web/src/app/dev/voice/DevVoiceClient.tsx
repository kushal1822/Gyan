"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import {
  DOWNLINK_HEADER_BYTES,
  UPLINK_FRAME_BYTES,
  parseDownlinkHeader,
  wsBaseFromApi,
  type EchoMode,
} from "@/lib/protocol";
import { AudioEngine, formatMicError } from "@/lib/audio/engine";
import { runEchoTest, type EchoTestResult } from "@/lib/preflight";

interface DuplexCaption {
  seq: number;
  role: string;
  text: string;
  final: boolean;
  latencyMs?: number | null;
}

interface SayStats {
  gen: number;
  clientFirstAudioMs: number | null;
  serverFirstAudioMs: number | null;
  serverAudioMs: number | null;
  serverTotalMs: number | null;
}

type DuplexStatus = "idle" | "connecting" | "connected" | "closed" | "error";

const DEFAULT_API_URL =
  process.env.NEXT_PUBLIC_API_URL || "http://127.0.0.1:8000";

export function DevVoiceClient() {
  const [apiUrl, setApiUrl] = useState(DEFAULT_API_URL);
  const [echoMode, setEchoMode] = useState<EchoMode>("headset");
  const [status, setStatus] = useState<DuplexStatus>("idle");
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);

  const [micLevel, setMicLevel] = useState(0);
  const [aiLevel, setAiLevel] = useState(0);
  const [userSpeaking, setUserSpeaking] = useState(false);
  const [aiSpeaking, setAiSpeaking] = useState(false);

  const [framesSent, setFramesSent] = useState(0);
  const [chunksReceived, setChunksReceived] = useState(0);
  const [playedMs, setPlayedMs] = useState(0);
  const [lastGen, setLastGen] = useState(0);
  const [earToEarMs, setEarToEarMs] = useState<number | null>(null);
  const [sayStats, setSayStats] = useState<SayStats | null>(null);
  const [trackSettings, setTrackSettings] = useState<string>("");
  const [sampleRate, setSampleRate] = useState<number>(0);

  const [captions, setCaptions] = useState<DuplexCaption[]>([]);
  const [sayText, setSayText] = useState(
    "Hello from Gyan. Please tell me about a system you built.",
  );
  const [echoResult, setEchoResult] = useState<EchoTestResult | null>(null);
  const [echoBusy, setEchoBusy] = useState(false);

  const engineRef = useRef<AudioEngine | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const echoModeRef = useRef<EchoMode>(echoMode);
  const lastVoicedTimeRef = useRef<number | null>(null);
  const saySentAtRef = useRef<number | null>(null);
  const sayFirstAudibleRecordedRef = useRef(false);
  const activeGenRef = useRef(0);

  useEffect(() => {
    echoModeRef.current = echoMode;
  }, [echoMode]);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    const paramApi = params.get("api");
    if (paramApi) {
      setTimeout(() => setApiUrl(paramApi), 0);
    }
  }, []);

  const stop = useCallback(() => {
    const ws = wsRef.current;
    wsRef.current = null;
    if (ws) {
      ws.onopen = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      try {
        ws.close(1000, "dev stop");
      } catch {}
    }

    const engine = engineRef.current;
    engineRef.current = null;
    if (engine) {
      void engine.close();
    }

    setStatus("closed");
    setMicLevel(0);
    setAiLevel(0);
    setUserSpeaking(false);
    setAiSpeaking(false);
  }, []);

  useEffect(() => {
    return () => {
      stop();
    };
  }, [stop]);

  const start = useCallback(async () => {
    stop();
    setError(null);
    setNotice(null);
    setStatus("connecting");
    setFramesSent(0);
    setChunksReceived(0);
    setPlayedMs(0);
    setLastGen(0);
    setCaptions([]);
    setSayStats(null);
    setEarToEarMs(null);
    lastVoicedTimeRef.current = null;
    activeGenRef.current = 0;

    const engine = new AudioEngine({
      onFrame: (frame) => {
        setMicLevel(frame.level);
        if (frame.voiced && frame.lastVoicedAudioTime !== null) {
          lastVoicedTimeRef.current = frame.lastVoicedAudioTime;
        }
        const ws = wsRef.current;
        if (
          ws &&
          ws.readyState === WebSocket.OPEN &&
          frame.buffer.byteLength === UPLINK_FRAME_BYTES &&
          ws.bufferedAmount < 32_768
        ) {
          ws.send(frame.buffer);
          setFramesSent((n) => n + 1);
        }
      },
      onVad: (vad) => {
        setUserSpeaking(vad.speaking);
        if (vad.lastVoicedAudioTime !== null) {
          lastVoicedTimeRef.current = vad.lastVoicedAudioTime;
        }
      },
      onPlaybackStarted: (ev) => {
        setAiSpeaking(true);
        setLastGen(ev.gen);
        activeGenRef.current = ev.gen;
        if (echoModeRef.current === "speakers") {
          engine.setGated(true);
        }

        if (saySentAtRef.current !== null && !sayFirstAudibleRecordedRef.current) {
          sayFirstAudibleRecordedRef.current = true;
          const clientRtt = Math.round(performance.now() - saySentAtRef.current);
          setSayStats((prev) => ({
            gen: ev.gen,
            clientFirstAudioMs: clientRtt,
            serverFirstAudioMs: prev?.gen === ev.gen ? prev.serverFirstAudioMs : null,
            serverAudioMs: prev?.gen === ev.gen ? prev.serverAudioMs : null,
            serverTotalMs: prev?.gen === ev.gen ? prev.serverTotalMs : null,
          }));
        }

        const t0 = lastVoicedTimeRef.current;
        if (t0 !== null && ev.audioTime > t0) {
          const ms = Math.round(
            (ev.audioTime + engine.getOutputLatencySec() - t0) * 1000,
          );
          if (ms >= 0 && ms < 60_000) {
            setEarToEarMs(ms);
          }
          lastVoicedTimeRef.current = null;
        }
      },
      onPlaybackProgress: (ev) => {
        setAiLevel(ev.level);
        setPlayedMs((prev) => Math.max(prev, ev.played_ms));
      },
      onPlaybackDone: (ev) => {
        setPlayedMs((prev) => Math.max(prev, ev.played_ms));
        setAiLevel(0);
        if (ev.gen === activeGenRef.current) {
          setAiSpeaking(false);
          if (echoModeRef.current === "speakers") {
            engine.setGated(false);
          }
        }
      },
      onPlaybackLevel: (level) => {
        setAiLevel(level);
      },
      onError: (err) => {
        setError(err.message);
      },
    });

    engineRef.current = engine;

    try {
      const started = await engine.start({ gated: false });
      setSampleRate(started.sampleRate);
      setTrackSettings(JSON.stringify(started.trackSettings));
    } catch (err) {
      setError(formatMicError(err));
      setStatus("error");
      void engine.close();
      engineRef.current = null;
      return;
    }

    const wsUrl = `${wsBaseFromApi(apiUrl)}/ws/dev/duplex`;
    const ws = new WebSocket(wsUrl);
    ws.binaryType = "arraybuffer";
    wsRef.current = ws;

    ws.onopen = () => {
      if (wsRef.current !== ws) return;
      setStatus("connected");
    };

    ws.onmessage = (event) => {
      if (wsRef.current !== ws) return;
      if (event.data instanceof ArrayBuffer) {
        if (event.data.byteLength < DOWNLINK_HEADER_BYTES) return;
        const { gen, seq, pcm } = parseDownlinkHeader(event.data);
        if (pcm.byteLength === 0) return;
        setChunksReceived((n) => n + 1);
        setLastGen(gen);
        if (echoModeRef.current === "speakers") {
          engine.setGated(true);
        }
        const pcmBuf =
          pcm.buffer instanceof ArrayBuffer
            ? pcm.buffer
            : new Uint8Array(pcm.buffer, pcm.byteOffset, pcm.byteLength).slice().buffer;
        engine.enqueueAudio(gen, seq, pcmBuf);
        return;
      }

      if (typeof event.data === "string") {
        try {
          const msg = JSON.parse(event.data) as Record<string, unknown>;
          const kind = msg.t;
          if (kind === "caption" && typeof msg.text === "string") {
            const seq = typeof msg.seq === "number" ? msg.seq : Date.now();
            const role = typeof msg.role === "string" ? msg.role : "candidate";
            const isFinal = Boolean(msg.final ?? true);
            const latencyMs =
              typeof msg.latency_ms === "number" ? msg.latency_ms : null;
            setCaptions((prev) => {
              const idx = prev.findIndex((c) => c.seq === seq && c.role === role);
              const nextItem: DuplexCaption = {
                seq,
                role,
                text: msg.text as string,
                final: isFinal,
                latencyMs,
              };
              if (idx === -1) return [...prev, nextItem];
              const copy = prev.slice();
              copy[idx] = nextItem;
              return copy;
            });
          } else if (kind === "flush" && typeof msg.gen === "number") {
            engine.flushPlayback(msg.gen);
            setAiSpeaking(false);
            setAiLevel(0);
            if (echoModeRef.current === "speakers") {
              engine.setGated(false);
            }
          } else if (kind === "say_done") {
            const doneGen = Number(msg.gen ?? 0);
            setSayStats((prev) => ({
              gen: doneGen,
              clientFirstAudioMs:
                prev?.gen === doneGen ? prev.clientFirstAudioMs : null,
              serverFirstAudioMs:
                typeof msg.first_audio_ms === "number" ? msg.first_audio_ms : null,
              serverAudioMs: typeof msg.audio_ms === "number" ? msg.audio_ms : null,
              serverTotalMs: typeof msg.total_ms === "number" ? msg.total_ms : null,
            }));
          } else if (kind === "notice" && typeof msg.message === "string") {
            setNotice(`${String(msg.code ?? "notice")}: ${msg.message}`);
          }
        } catch {}
      }
    };

    ws.onerror = () => {
      if (wsRef.current !== ws) return;
      setError(`WebSocket connection failed (${wsUrl}).`);
    };

    ws.onclose = (ev) => {
      if (wsRef.current !== ws) return;
      wsRef.current = null;
      setStatus(ev.code === 1000 ? "closed" : "error");
      if (ev.code !== 1000) {
        setError(`WebSocket closed (code ${ev.code}${ev.reason ? `: ${ev.reason}` : ""})`);
      }
    };
  }, [apiUrl, stop]);

  const sendSay = useCallback(() => {
    const ws = wsRef.current;
    const text = sayText.trim();
    if (!ws || ws.readyState !== WebSocket.OPEN || !text) return;
    saySentAtRef.current = performance.now();
    sayFirstAudibleRecordedRef.current = false;
    ws.send(JSON.stringify({ t: "say", text }));
  }, [sayText]);

  const sendCommit = useCallback(() => {
    const ws = wsRef.current;
    if (!ws || ws.readyState !== WebSocket.OPEN) return;
    ws.send(JSON.stringify({ t: "commit" }));
  }, []);

  const handleRunEchoTest = useCallback(async () => {
    setEchoBusy(true);
    setError(null);
    try {
      const res = await runEchoTest();
      setEchoResult(res);
      setEchoMode(res.mode);
    } catch (err) {
      setError(formatMicError(err));
    } finally {
      setEchoBusy(false);
    }
  }, []);

  return (
    <main className="mx-auto flex w-full max-w-3xl flex-col gap-6 p-6 font-sans text-zinc-900 dark:text-zinc-100">
      <header className="flex items-center justify-between border-b border-zinc-200 pb-4 dark:border-zinc-800">
        <div>
          <h1 className="text-xl font-semibold">Gyan G0 Voice Duplex Harness (dev-only)</h1>
          <p className="text-sm text-zinc-500">
            Raw mic → 16 kHz PCM16 → /ws/dev/duplex → Gnani STT captions + say → 24 kHz TTS playback
          </p>
        </div>
        <span
          data-testid="status"
          className="rounded-full bg-zinc-200 px-3 py-1 font-mono text-xs uppercase dark:bg-zinc-800"
        >
          {status}
        </span>
      </header>

      <section className="flex flex-wrap items-end gap-3 rounded-lg border border-zinc-200 p-4 dark:border-zinc-800">
        <label className="flex flex-1 flex-col gap-1 text-xs font-medium">
          API URL
          <input
            data-testid="api-url-input"
            className="rounded border border-zinc-300 bg-transparent px-3 py-2 font-mono text-sm dark:border-zinc-700"
            value={apiUrl}
            onChange={(e) => setApiUrl(e.target.value)}
            disabled={status === "connected" || status === "connecting"}
          />
        </label>

        <label className="flex flex-col gap-1 text-xs font-medium">
          Echo mode
          <select
            data-testid="echo-mode-select"
            className="rounded border border-zinc-300 bg-transparent px-3 py-2 text-sm dark:border-zinc-700"
            value={echoMode}
            onChange={(e) => setEchoMode(e.target.value as EchoMode)}
          >
            <option value="headset">headset</option>
            <option value="speakers">speakers</option>
          </select>
        </label>

        <button
          data-testid="start-btn"
          type="button"
          onClick={() => void start()}
          disabled={status === "connecting" || status === "connected"}
          className="rounded bg-zinc-900 px-4 py-2 text-sm font-medium text-white disabled:opacity-40 dark:bg-zinc-100 dark:text-zinc-900"
        >
          Start Duplex
        </button>

        <button
          data-testid="stop-btn"
          type="button"
          onClick={stop}
          disabled={status !== "connected" && status !== "connecting"}
          className="rounded border border-zinc-300 px-4 py-2 text-sm font-medium disabled:opacity-40 dark:border-zinc-700"
        >
          Stop
        </button>

        <button
          data-testid="commit-btn"
          type="button"
          onClick={sendCommit}
          disabled={status !== "connected"}
          className="rounded border border-zinc-300 px-3 py-2 text-sm disabled:opacity-40 dark:border-zinc-700"
        >
          Commit STT
        </button>

        <button
          data-testid="echo-test-btn"
          type="button"
          onClick={() => void handleRunEchoTest()}
          disabled={echoBusy || status === "connected"}
          className="rounded border border-zinc-300 px-3 py-2 text-sm disabled:opacity-40 dark:border-zinc-700"
        >
          {echoBusy ? "Testing…" : "Run Echo Test"}
        </button>
      </section>

      {error && (
        <div
          data-testid="error"
          className="rounded border border-red-400 bg-red-50 p-3 text-sm text-red-800 dark:bg-red-950 dark:text-red-200"
        >
          {error}
        </div>
      )}

      {notice && (
        <div
          data-testid="notice"
          className="rounded border border-amber-400 bg-amber-50 p-3 text-sm text-amber-900 dark:bg-amber-950 dark:text-amber-200"
        >
          {notice}
        </div>
      )}

      {echoResult && (
        <div
          data-testid="echo-result"
          className="rounded border border-zinc-200 p-3 font-mono text-xs dark:border-zinc-800"
        >
          Echo test: mode={echoResult.mode}, echoDb={echoResult.echoDb} dB, ecSetting=
          {String(echoResult.ecSetting)}, ambient={echoResult.ambientRms.toFixed(4)}, playback=
          {echoResult.playbackRms.toFixed(4)}
        </div>
      )}

      <section className="grid grid-cols-2 gap-4 rounded-lg border border-zinc-200 p-4 dark:border-zinc-800">
        <div>
          <div className="mb-1 flex justify-between text-xs">
            <span>Mic Level {userSpeaking ? "(speaking)" : ""}</span>
            <span data-testid="mic-level" className="font-mono">
              {micLevel.toFixed(2)}
            </span>
          </div>
          <div className="h-2 w-full overflow-hidden rounded bg-zinc-200 dark:bg-zinc-800">
            <div
              className="h-full bg-emerald-500 transition-[width] duration-75"
              style={{ width: `${Math.round(micLevel * 100)}%` }}
            />
          </div>
        </div>

        <div>
          <div className="mb-1 flex justify-between text-xs">
            <span>AI Playback {aiSpeaking ? "(playing)" : ""}</span>
            <span data-testid="ai-level" className="font-mono">
              {aiLevel.toFixed(2)}
            </span>
          </div>
          <div className="h-2 w-full overflow-hidden rounded bg-zinc-200 dark:bg-zinc-800">
            <div
              className="h-full bg-blue-500 transition-[width] duration-75"
              style={{ width: `${Math.round(aiLevel * 100)}%` }}
            />
          </div>
        </div>

        <div className="col-span-2 grid grid-cols-3 gap-2 font-mono text-xs sm:grid-cols-6">
          <div>
            Frames sent: <strong data-testid="frames-sent">{framesSent}</strong>
          </div>
          <div>
            Chunks in: <strong data-testid="chunks-received">{chunksReceived}</strong>
          </div>
          <div>
            Played ms: <strong data-testid="played-ms">{playedMs}</strong>
          </div>
          <div>
            Gen: <strong data-testid="last-gen">{lastGen}</strong>
          </div>
          <div>
            Say RTT:{" "}
            <strong data-testid="say-rtt-ms">
              {sayStats?.clientFirstAudioMs ?? "—"}
            </strong>
          </div>
          <div>
            Ear-to-ear:{" "}
            <strong data-testid="ear-to-ear-ms">{earToEarMs ?? "—"}</strong>
          </div>
        </div>

        {sayStats && (
          <div className="col-span-2 font-mono text-xs text-zinc-500">
            Server say_done (gen {sayStats.gen}): first_audio={sayStats.serverFirstAudioMs ?? "—"} ms,
            audio={sayStats.serverAudioMs ?? "—"} ms, total={sayStats.serverTotalMs ?? "—"} ms
          </div>
        )}

        {trackSettings && (
          <div
            data-testid="track-settings"
            className="col-span-2 break-all font-mono text-[11px] text-zinc-500"
          >
            Context {sampleRate} Hz · Track settings: {trackSettings}
          </div>
        )}
      </section>

      <section className="flex flex-col gap-2 rounded-lg border border-zinc-200 p-4 dark:border-zinc-800">
        <h2 className="text-sm font-semibold">TTS Say Round-Trip</h2>
        <div className="flex gap-2">
          <input
            data-testid="say-input"
            className="flex-1 rounded border border-zinc-300 bg-transparent px-3 py-2 text-sm dark:border-zinc-700"
            value={sayText}
            onChange={(e) => setSayText(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === "Enter") sendSay();
            }}
            placeholder="Type text for Gnani TTS to speak…"
          />
          <button
            data-testid="say-btn"
            type="button"
            onClick={sendSay}
            disabled={status !== "connected"}
            className="rounded bg-blue-600 px-4 py-2 text-sm font-medium text-white disabled:opacity-40"
          >
            Speak
          </button>
        </div>
      </section>

      <section className="flex flex-col gap-2 rounded-lg border border-zinc-200 p-4 dark:border-zinc-800">
        <h2 className="text-sm font-semibold">Live Mic Captions ({captions.length})</h2>
        <ul data-testid="captions" className="flex flex-col gap-2 text-sm">
          {captions.length === 0 ? (
            <li className="text-zinc-500">Waiting for mic speech…</li>
          ) : (
            captions.map((c) => (
              <li
                key={`${c.role}-${c.seq}`}
                data-testid="caption-item"
                className="rounded bg-zinc-100 p-2 dark:bg-zinc-900"
              >
                <span className="mr-2 font-mono text-xs text-zinc-500">
                  [{c.role} #{c.seq}
                  {c.latencyMs != null ? ` · ${Math.round(c.latencyMs)}ms` : ""}]
                </span>
                <span>{c.text}</span>
              </li>
            ))
          )}
        </ul>
      </section>
    </main>
  );
}
