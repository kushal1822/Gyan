// Converts raw 16 kHz PCM16 LE mono (.pcm) into a standard RIFF/WAVE (.wav)
// suitable for Edge/Chromium `--use-file-for-fake-audio-capture=<wav>`.
// Adds short leading/trailing silence so looping playback triggers crisp VAD/STT edges.

import { readFileSync, writeFileSync } from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const SAMPLE_RATE = 16_000;
const NUM_CHANNELS = 1;
const BITS_PER_SAMPLE = 16;
const BYTES_PER_SAMPLE = BITS_PER_SAMPLE / 8;

/**
 * Build a 44-byte WAV header + PCM payload with optional silence padding.
 * @param {Buffer} pcmData Raw PCM16 LE mono bytes
 * @param {{ leadSilenceSec?: number; trailSilenceSec?: number }} [opts]
 * @returns {Buffer}
 */
export function pcmToWav(pcmData, opts = {}) {
  const leadBytes =
    Math.round((opts.leadSilenceSec ?? 0.5) * SAMPLE_RATE) * BYTES_PER_SAMPLE;
  const trailBytes =
    Math.round((opts.trailSilenceSec ?? 1.8) * SAMPLE_RATE) * BYTES_PER_SAMPLE;

  const dataByteLength = leadBytes + pcmData.length + trailBytes;
  const header = Buffer.alloc(44);
  header.write("RIFF", 0, "ascii");
  header.writeUInt32LE(36 + dataByteLength, 4);
  header.write("WAVE", 8, "ascii");
  header.write("fmt ", 12, "ascii");
  header.writeUInt32LE(16, 16); // PCM fmt chunk size
  header.writeUInt16LE(1, 20); // PCM format
  header.writeUInt16LE(NUM_CHANNELS, 22);
  header.writeUInt32LE(SAMPLE_RATE, 24);
  header.writeUInt32LE(SAMPLE_RATE * NUM_CHANNELS * BYTES_PER_SAMPLE, 28);
  header.writeUInt16LE(NUM_CHANNELS * BYTES_PER_SAMPLE, 32);
  header.writeUInt16LE(BITS_PER_SAMPLE, 34);
  header.write("data", 36, "ascii");
  header.writeUInt32LE(dataByteLength, 40);

  return Buffer.concat([
    header,
    Buffer.alloc(leadBytes),
    pcmData,
    Buffer.alloc(trailBytes),
  ]);
}

const isMain =
  process.argv[1] &&
  path.resolve(process.argv[1]) === path.resolve(fileURLToPath(import.meta.url));

if (isMain) {
  const scriptDir = path.dirname(fileURLToPath(import.meta.url));
  const defaultInput = path.resolve(
    scriptDir,
    "../../../api/scripts/spike/audio/long_answer.pcm",
  );
  const defaultOutput = path.join(scriptDir, "long_answer.wav");
  const inputPath = process.argv[2] ? path.resolve(process.argv[2]) : defaultInput;
  const outputPath = process.argv[3] ? path.resolve(process.argv[3]) : defaultOutput;

  const raw = readFileSync(inputPath);
  const wav = pcmToWav(raw, { leadSilenceSec: 0.5, trailSilenceSec: 1.8 });
  writeFileSync(outputPath, wav);
  const totalSec = (wav.length - 44) / BYTES_PER_SAMPLE / SAMPLE_RATE;
  console.log(
    `Wrote ${outputPath} (${wav.length} bytes, ${totalSec.toFixed(2)} s @ ${SAMPLE_RATE} Hz mono PCM16)`,
  );
}
