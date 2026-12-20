import type { EchoMode } from "@/lib/protocol";
import { DOWNLINK_SAMPLE_RATE } from "@/lib/protocol";

export interface ChirpOptions {
  startHz?: number;
  endHz?: number;
  amplitude?: number;
  fadeMs?: number;
}

export interface EchoClassification {
  mode: EchoMode;
  echoDb: number;
}

/**
 * Generate a smooth logarithmic voice-band sine chirp (300 Hz -> 3,400 Hz)
 * as 24 kHz PCM16 mono for the preflight echo self-test.
 */
export function generateChirpPcm24k(
  durationSec = 2.0,
  sampleRate = DOWNLINK_SAMPLE_RATE,
  options: ChirpOptions = {},
): Int16Array {
  const startHz = options.startHz ?? 300;
  const endHz = options.endHz ?? 3_400;
  const amplitude = options.amplitude ?? 0.28;
  const fadeMs = options.fadeMs ?? 30;

  const totalSamples = Math.max(1, Math.round(durationSec * sampleRate));
  const fadeSamples = Math.min(
    Math.floor(totalSamples / 4),
    Math.round((fadeMs / 1000) * sampleRate),
  );
  const out = new Int16Array(totalSamples);

  const ratio = endHz / startHz;
  const lnRatio = Math.log(ratio);
  const k = (2 * Math.PI * startHz * durationSec) / lnRatio;

  for (let i = 0; i < totalSamples; i++) {
    const t = i / sampleRate;
    const phase = k * (Math.pow(ratio, t / durationSec) - 1);
    let env = 1;
    if (fadeSamples > 0 && i < fadeSamples) {
      env = 0.5 * (1 - Math.cos((Math.PI * i) / fadeSamples));
    } else if (fadeSamples > 0 && i >= totalSamples - fadeSamples) {
      const rem = totalSamples - 1 - i;
      env = 0.5 * (1 - Math.cos((Math.PI * rem) / fadeSamples));
    }
    const sample = amplitude * env * Math.sin(phase);
    const scaled = sample < 0 ? Math.round(sample * 32768) : Math.round(sample * 32767);
    out[i] = scaled < -32768 ? -32768 : scaled > 32767 ? 32767 : scaled;
  }

  return out;
}

/**
 * Compare mic RMS during playback against ambient mic RMS.
 * A rise of >= thresholdDb (default 6 dB) with audible mic energy (>= -54 dBFS)
 * indicates speaker echo -> "speakers" mode; otherwise "headset".
 */
export function classifyEcho(
  ambientRms: number,
  playbackRms: number,
  thresholdDb = 6,
): EchoClassification {
  const floor = 1e-4; // -80 dBFS floor avoids division by zero on digital silence
  const safeAmbient = Math.max(Number.isFinite(ambientRms) ? ambientRms : 0, floor);
  const safePlayback = Math.max(Number.isFinite(playbackRms) ? playbackRms : 0, floor);
  const rawDb = 20 * Math.log10(safePlayback / safeAmbient);
  const echoDb = Math.round(rawDb * 10) / 10;

  const hasAudibleSignal = playbackRms >= 0.002; // >= -54 dBFS
  const mode: EchoMode = echoDb >= thresholdDb && hasAudibleSignal ? "speakers" : "headset";
  return { mode, echoDb };
}
