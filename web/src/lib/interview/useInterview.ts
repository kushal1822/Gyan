"use client";

import { useCallback, useEffect, useRef, useState } from "react";
import type { UseInterviewOptions, UseInterviewResult } from "@/lib/protocol";
import {
  AudioEngine,
  buildEngineStartOptions,
  formatMicError,
} from "@/lib/audio/engine";
import {
  InterviewConnection,
  initialInterviewSnapshot,
  type InterviewSnapshot,
} from "@/lib/interview/connection";

function isEditableOrInteractiveTarget(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (target.isContentEditable) return true;
  const tag = target.tagName;
  return (
    tag === "INPUT" ||
    tag === "TEXTAREA" ||
    tag === "SELECT" ||
    tag === "BUTTON" ||
    tag === "A"
  );
}

/**
 * Live-room interview hook implementing `UseInterviewResult` from `@/lib/protocol`.
 * Coordinates the single-clock AudioEngine and InterviewConnection WebSocket,
 * handles Spacebar Done/Interrupt shortcuts, and releases all audio/network
 * resources cleanly on unmount.
 */
export function useInterview(options: UseInterviewOptions): UseInterviewResult {
  const [snapshot, setSnapshot] = useState<InterviewSnapshot>(initialInterviewSnapshot);
  const [micLevel, setMicLevel] = useState(0);
  const [aiLevel, setAiLevel] = useState(0);
  const [localError, setLocalError] = useState<string | null>(null);

  const optionsRef = useRef(options);
  const engineRef = useRef<AudioEngine | null>(null);
  const connRef = useRef<InterviewConnection | null>(null);
  const snapshotRef = useRef<InterviewSnapshot>(snapshot);
  const teardownTimerRef = useRef<ReturnType<typeof setTimeout> | null>(null);
  const teardownSessionIdRef = useRef<string | null>(null);

  useEffect(() => {
    optionsRef.current = options;
    connRef.current?.updateOptions(options);
  }, [options]);

  useEffect(() => {
    snapshotRef.current = snapshot;
  }, [snapshot]);

  const teardownAll = useCallback(() => {
    const conn = connRef.current;
    connRef.current = null;
    if (conn) {
      conn.close();
    }
    const engine = engineRef.current;
    engineRef.current = null;
    if (engine) {
      void engine.close();
    }
  }, []);

  // Strict-Mode-safe cleanup on unmount or sessionId switch:
  // React dev Strict Mode runs cleanup + remount synchronously for the same sessionId,
  // so deferring teardown by 1 tick cancels cleanly on Strict Mode remount while still
  // stopping tracks, AudioContext, and WebSocket immediately on real unmount / route hide.
  useEffect(() => {
    const currentSessionId = options.sessionId;
    if (teardownTimerRef.current !== null) {
      clearTimeout(teardownTimerRef.current);
      teardownTimerRef.current = null;
      if (teardownSessionIdRef.current !== currentSessionId) {
        teardownAll();
      }
      teardownSessionIdRef.current = null;
    }

    return () => {
      teardownSessionIdRef.current = currentSessionId;
      teardownTimerRef.current = setTimeout(() => {
        teardownTimerRef.current = null;
        teardownSessionIdRef.current = null;
        teardownAll();
      }, 0);
    };
  }, [options.sessionId, teardownAll]);

  const ensureWired = useCallback((): {
    engine: AudioEngine;
    conn: InterviewConnection;
  } => {
    if (engineRef.current && connRef.current) {
      connRef.current.updateOptions(optionsRef.current);
      return { engine: engineRef.current, conn: connRef.current };
    }

    const engine = new AudioEngine({
      onFrame: (frame) => {
        setMicLevel(frame.level);
        connRef.current?.sendAudioFrame(
          frame.buffer,
          frame.voiced,
          frame.lastVoicedAudioTime,
        );
      },
      onVad: (vad) => {
        connRef.current?.handleVad(vad.speaking, vad.lastVoicedAudioTime);
      },
      onPlaybackStarted: (ev) => {
        connRef.current?.handlePlaybackStarted(ev.gen, ev.played_ms, ev.audioTime);
      },
      onPlaybackProgress: (ev) => {
        setAiLevel(ev.level);
        connRef.current?.handlePlaybackProgress(ev.gen, ev.played_ms);
      },
      onPlaybackDone: (ev) => {
        setAiLevel(0);
        connRef.current?.handlePlaybackDone(ev.gen, ev.played_ms);
      },
      onPlaybackLevel: (level) => {
        setAiLevel(level);
      },
      onError: (err) => {
        setLocalError(err.message);
      },
    });

    const conn = new InterviewConnection(optionsRef.current, {
      onStateChange: (next) => {
        snapshotRef.current = next;
        setSnapshot(next);
        if (!next.aiSpeaking) {
          setAiLevel(0);
        }
        if (next.status === "ended" || next.status === "idle") {
          setMicLevel(0);
        }
      },
      onAudioChunk: (gen, seq, pcm) => {
        engine.enqueueAudio(gen, seq, pcm);
      },
      onFlush: (gen) => {
        engine.flushPlayback(gen);
        setAiLevel(0);
      },
      onResetPlayback: () => {
        engine.resetPlayback();
        setAiLevel(0);
      },
      onSetMicGated: (gated) => {
        engine.setGated(gated);
      },
      onDuck: (gain, rampMs) => {
        engine.duckPlayback(gain, rampMs);
      },
      onEnded: () => {
        setMicLevel(0);
        setAiLevel(0);
        void engine.close();
        if (engineRef.current === engine) {
          engineRef.current = null;
        }
      },
      getOutputLatencySec: () => engine.getOutputLatencySec(),
    });

    engineRef.current = engine;
    connRef.current = conn;
    return { engine, conn };
  }, []);

  const begin = useCallback(
    async (mode: "start" | "resume") => {
      // An End over REST is settling, or the interview is over (the engine is released
      // then, so ensureWired would build a fresh connection that knows nothing of it).
      if (connRef.current?.isEnding || connRef.current?.hasEnded) return;
      setLocalError(null);
      const { engine, conn } = ensureWired();
      try {
        await engine.start(buildEngineStartOptions(optionsRef.current.deviceId, false));
      } catch (err) {
        // Never throw on expired user activation / suspended AudioContext / blocked getUserMedia:
        // clean up the engine and remain in "idle" (when not already connected/errored) with a
        // clear user-facing error so the UI's one-click Start fallback can retry from a fresh gesture.
        void engine.close();
        if (engineRef.current === engine) {
          engineRef.current = null;
        }
        if (connRef.current === conn) {
          conn.close();
          connRef.current = null;
        }
        const message = formatMicError(err);
        setLocalError(message);
        setSnapshot((prev) => ({
          ...prev,
          status: prev.status === "idle" || prev.status === "connecting" ? "idle" : prev.status,
          error: message,
        }));
        return;
      }
      // End may have been pressed, or even finished, while the mic prompt was open.
      if (conn.isEnding || conn.hasEnded || connRef.current !== conn) {
        void engine.close();
        if (engineRef.current === engine) {
          engineRef.current = null;
        }
        return;
      }
      conn.connect(mode);
    },
    [ensureWired],
  );

  const start = useCallback(async () => {
    await begin("start");
  }, [begin]);

  const resume = useCallback(async () => {
    await begin("resume");
  }, [begin]);

  const doneSpeaking = useCallback(() => {
    connRef.current?.doneSpeaking();
  }, []);

  const interrupt = useCallback(() => {
    connRef.current?.interrupt();
  }, []);

  const sendText = useCallback((text: string) => {
    connRef.current?.sendText(text);
  }, []);

  const end = useCallback(() => {
    setLocalError(null);
    (connRef.current ?? ensureWired().conn).end();
  }, [ensureWired]);

  // Space shortcut while live: Interrupt while AI speaks, Done while listening.
  useEffect(() => {
    if (snapshot.status !== "live") return;

    const handleKeyDown = (event: KeyboardEvent) => {
      if (event.code !== "Space" && event.key !== " ") return;
      if (event.repeat || event.ctrlKey || event.metaKey || event.altKey || event.defaultPrevented) {
        return;
      }
      if (isEditableOrInteractiveTarget(event.target)) return;

      const cur = snapshotRef.current;
      if (
        cur.aiSpeaking ||
        cur.serverState === "speaking" ||
        cur.serverState === "greeting"
      ) {
        event.preventDefault();
        connRef.current?.interrupt();
      } else if (
        cur.serverState === "listening" ||
        cur.serverState === "user_speaking"
      ) {
        event.preventDefault();
        connRef.current?.doneSpeaking();
      }
    };

    window.addEventListener("keydown", handleKeyDown);
    return () => {
      window.removeEventListener("keydown", handleKeyDown);
    };
  }, [snapshot.status]);

  return {
    status: snapshot.status,
    serverState: snapshot.serverState,
    topic: snapshot.topic,
    clock: snapshot.clock,
    captions: snapshot.captions,
    notice: snapshot.notice,
    micLevel,
    aiLevel,
    userSpeaking: snapshot.userSpeaking,
    aiSpeaking: snapshot.aiSpeaking,
    metrics: snapshot.metrics,
    endedReportPath: snapshot.endedReportPath,
    error: localError ?? snapshot.error,
    start,
    resume,
    doneSpeaking,
    interrupt,
    sendText,
    end,
  };
}
