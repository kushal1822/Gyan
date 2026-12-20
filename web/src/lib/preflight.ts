"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { EchoMode } from "@/lib/protocol";
import { AudioEngine, acquireMicTrack, formatMicError } from "@/lib/audio/engine";
import { classifyEcho, generateChirpPcm24k } from "@/lib/audio/echo";

export { classifyEcho, generateChirpPcm24k };

export interface MicDevice {
  deviceId: string;
  label: string;
  groupId: string;
}

export interface UseMicLevelResult {
  level: number; // 0..1
  active: boolean;
  error: string | null;
  start: () => Promise<void>;
  stop: () => void;
}

export interface EchoTestOptions {
  deviceId?: string;
  thresholdDb?: number;
}

export interface EchoTestResult {
  mode: EchoMode;
  echoDb: number;
  ecSetting: string | boolean | null;
  ambientRms: number;
  playbackRms: number;
}

/**
 * List available audio input devices. Labels may be empty until microphone
 * permission has been granted once in the origin.
 */
export async function listMics(): Promise<MicDevice[]> {
  if (
    typeof navigator === "undefined" ||
    !navigator.mediaDevices ||
    typeof navigator.mediaDevices.enumerateDevices !== "function"
  ) {
    return [];
  }
  const devices = await navigator.mediaDevices.enumerateDevices();
  let index = 0;
  return devices
    .filter((d) => d.kind === "audioinput")
    .map((d) => {
      index++;
      return {
        deviceId: d.deviceId,
        label: d.label || `Microphone ${index}`,
        groupId: d.groupId,
      };
    });
}

function computeFloatRms(buf: Float32Array): number {
  if (buf.length === 0) return 0;
  let sumSq = 0;
  for (let i = 0; i < buf.length; i++) {
    const v = buf[i];
    sumSq += v * v;
  }
  return Math.sqrt(sumSq / buf.length);
}

function rmsToMeterLevel(rms: number): number {
  if (!(rms > 1e-5)) return 0;
  const db = 20 * Math.log10(Math.max(rms, 1e-9));
  const norm = (db - -55) / (-6 - -55);
  return norm <= 0 ? 0 : norm >= 1 ? 1 : norm;
}

/**
 * Live microphone level hook (0..1) for preflight mic check.
 * Pass `deviceId = null` or `enabled = false` to keep the mic closed until ready.
 */
export function useMicLevel(
  deviceId?: string | null,
  enabled = true,
): UseMicLevelResult {
  const [level, setLevel] = useState(0);
  const [active, setActive] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const cleanupRef = useRef<(() => void) | null>(null);
  const runIdRef = useRef(0);

  const stop = useCallback(() => {
    runIdRef.current++;
    if (cleanupRef.current) {
      cleanupRef.current();
      cleanupRef.current = null;
    }
    setActive(false);
    setLevel(0);
  }, []);

  const start = useCallback(async () => {
    if (cleanupRef.current) {
      cleanupRef.current();
      cleanupRef.current = null;
    }
    const runId = ++runIdRef.current;
    setError(null);

    if (typeof window === "undefined" || typeof AudioContext === "undefined") {
      setError("Web Audio API is unavailable in this browser.");
      return;
    }

    let ctx: AudioContext | null = null;
    let stream: MediaStream | null = null;
    let rafId = 0;
    let cancelled = false;

    const teardown = () => {
      cancelled = true;
      if (rafId) {
        cancelAnimationFrame(rafId);
        rafId = 0;
      }
      if (stream) {
        for (const t of stream.getTracks()) {
          try {
            t.stop();
          } catch {}
        }
        stream = null;
      }
      if (ctx && ctx.state !== "closed") {
        ctx.close().catch(() => {});
      }
      ctx = null;
    };

    cleanupRef.current = teardown;

    try {
      ctx = new AudioContext();
      const acquired = await acquireMicTrack(deviceId || undefined);
      if (cancelled || runId !== runIdRef.current) {
        for (const t of acquired.stream.getTracks()) t.stop();
        if (ctx.state !== "closed") await ctx.close().catch(() => {});
        return;
      }
      stream = acquired.stream;
      if (ctx.state === "suspended") {
        await ctx.resume();
      }
      if (cancelled || runId !== runIdRef.current) {
        teardown();
        return;
      }

      const source = ctx.createMediaStreamSource(stream);
      const analyser = ctx.createAnalyser();
      analyser.fftSize = 1024;
      source.connect(analyser);

      const timeDomain = new Float32Array(analyser.fftSize);
      setActive(true);

      const tick = () => {
        if (cancelled || runId !== runIdRef.current) return;
        analyser.getFloatTimeDomainData(timeDomain);
        const nextLevel = rmsToMeterLevel(computeFloatRms(timeDomain));
        setLevel(nextLevel);
        rafId = requestAnimationFrame(tick);
      };
      rafId = requestAnimationFrame(tick);
    } catch (err) {
      teardown();
      if (runId === runIdRef.current) {
        setActive(false);
        setLevel(0);
        setError(formatMicError(err));
      }
    }
  }, [deviceId]);

  useEffect(() => {
    const runRef = runIdRef;
    if (!enabled || deviceId === null) {
      runRef.current++;
      if (cleanupRef.current) {
        cleanupRef.current();
        cleanupRef.current = null;
      }
      return;
    }
    const timer = setTimeout(() => {
      void start();
    }, 0);
    return () => {
      clearTimeout(timer);
      runRef.current++;
      if (cleanupRef.current) {
        cleanupRef.current();
        cleanupRef.current = null;
      }
    };
  }, [deviceId, enabled, start]);

  return { level, active, error, start, stop };
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

function rmsOfFrameRms(values: number[]): number {
  if (values.length === 0) return 0;
  let sumSq = 0;
  for (let i = 0; i < values.length; i++) {
    sumSq += values[i] * values[i];
  }
  return Math.sqrt(sumSq / values.length);
}

/**
 * Play a 2-second generated voice-band chirp through the AudioEngine playback
 * worklet while sampling mic RMS through the capture worklet.
 * Compares playback-window mic RMS vs ambient mic RMS; >= ~6 dB rise -> "speakers".
 * Must be called from a user gesture.
 */
export async function runEchoTest(
  options: EchoTestOptions = {},
): Promise<EchoTestResult> {
  const thresholdDb = options.thresholdDb ?? 6;
  let phase: "ambient" | "settle" | "playback" | "done" = "ambient";
  const ambientSamples: number[] = [];
  const playbackSamples: number[] = [];

  const engine = new AudioEngine({
    onFrame: (frame) => {
      if (phase === "ambient") {
        ambientSamples.push(frame.rms);
      } else if (phase === "playback") {
        playbackSamples.push(frame.rms);
      }
    },
  });

  try {
    const started = await engine.start({ deviceId: options.deviceId, gated: false });

    // 1. Sample ambient mic noise floor (~450 ms)
    await sleep(450);

    // 2. Push 2.0 s chirp at 24 kHz through the real playback worklet path
    phase = "settle";
    const chirp = generateChirpPcm24k(2.0, 24_000);
    const chunkSamples = 4_800; // 200 ms chunks at 24 kHz
    let seq = 0;
    for (let offset = 0; offset < chirp.length; offset += chunkSamples) {
      const slice = chirp.slice(offset, Math.min(chirp.length, offset + chunkSamples));
      engine.enqueueAudio(1, seq++, slice.buffer);
    }

    // Allow 60 ms pre-buffer + speaker acoustic path (~140 ms) before measuring echo
    await sleep(140);
    phase = "playback";
    await sleep(1_800);
    phase = "done";

    const ambientRms = rmsOfFrameRms(ambientSamples);
    const playbackRms = rmsOfFrameRms(playbackSamples);
    const { mode, echoDb } = classifyEcho(ambientRms, playbackRms, thresholdDb);

    return {
      mode,
      echoDb,
      ecSetting: started.ecSetting,
      ambientRms,
      playbackRms,
    };
  } finally {
    await engine.close();
  }
}
