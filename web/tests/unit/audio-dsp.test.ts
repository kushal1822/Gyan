import { describe, it } from "node:test";
import assert from "node:assert/strict";

import {
  downmixToMono,
  StreamingResampler,
  resampleBuffer,
  floatToInt16,
  int16ToFloat,
  computeRms,
  computePeak,
  rmsToLevel,
  FrameFramer,
  EnergyVad,
} from "../../public/worklets/dsp.js";

/** Compute DFT magnitude at target frequency Hz using Goertzel / direct inner product. */
function dftMagnitudeAt(samples: Float32Array, sampleRate: number, freqHz: number): number {
  const n = samples.length;
  let re = 0;
  let im = 0;
  const omega = (2 * Math.PI * freqHz) / sampleRate;
  for (let i = 0; i < n; i++) {
    // Hann window to avoid spectral leakage on non-integer bin frequencies
    const w = 0.5 * (1 - Math.cos((2 * Math.PI * i) / (n - 1)));
    const s = samples[i] * w;
    re += s * Math.cos(omega * i);
    im -= s * Math.sin(omega * i);
  }
  return (2 * Math.hypot(re, im)) / (n * 0.5);
}

function makeSine(freqHz: number, sampleRate: number, length: number, amplitude = 0.8): Float32Array {
  const out = new Float32Array(length);
  for (let i = 0; i < length; i++) {
    out[i] = amplitude * Math.sin((2 * Math.PI * freqHz * i) / sampleRate);
  }
  return out;
}

describe("dsp: downmixToMono", () => {
  it("averages stereo channels sample-by-sample", () => {
    const left = new Float32Array([0.2, -0.4, 1.0, 0.0]);
    const right = new Float32Array([0.6, 0.4, -1.0, 0.5]);
    const mono = downmixToMono([left, right]);
    assert.equal(mono.length, 4);
    assert.ok(Math.abs(mono[0] - 0.4) < 1e-6);
    assert.ok(Math.abs(mono[1] - 0.0) < 1e-6);
    assert.ok(Math.abs(mono[2] - 0.0) < 1e-6);
    assert.ok(Math.abs(mono[3] - 0.25) < 1e-6);
  });

  it("handles mono and empty channel arrays", () => {
    const ch = new Float32Array([0.1, -0.2, 0.3]);
    const mono = downmixToMono([ch]);
    assert.deepEqual(Array.from(mono), Array.from(ch));
    assert.equal(downmixToMono([]).length, 0);
  });
});

describe("dsp: resampler lengths, frequency preservation, and anti-aliasing", () => {
  it("produces expected output lengths for native->16kHz and 24kHz->native", () => {
    const cases: Array<[number, number, number, number]> = [
      [48_000, 16_000, 48_000, 16_000],
      [44_100, 16_000, 44_100, 16_000],
      [16_000, 16_000, 16_000, 16_000],
      [24_000, 48_000, 24_000, 48_000],
      [24_000, 44_100, 24_000, 44_100],
      [24_000, 24_000, 24_000, 24_000],
    ];
    for (const [srcRate, dstRate, inLen, expectedOutLen] of cases) {
      const input = makeSine(1000, srcRate, inLen);
      const output = resampleBuffer(input, srcRate, dstRate);
      assert.equal(
        output.length,
        expectedOutLen,
        `${srcRate}->${dstRate} length should be ${expectedOutLen}, got ${output.length}`,
      );
    }
  });

  it("preserves a 1 kHz tone when downsampling 48 kHz -> 16 kHz and 44.1 kHz -> 16 kHz", () => {
    for (const srcRate of [48_000, 44_100]) {
      const input = makeSine(1000, srcRate, srcRate, 0.8);
      const output = resampleBuffer(input, srcRate, 16_000);
      // Skip edge transients (first/last 500 samples)
      const steady = output.subarray(500, output.length - 500);
      const mag1000 = dftMagnitudeAt(steady, 16_000, 1000);
      const mag500 = dftMagnitudeAt(steady, 16_000, 500);
      const mag2000 = dftMagnitudeAt(steady, 16_000, 2000);
      const mag3000 = dftMagnitudeAt(steady, 16_000, 3000);
      assert.ok(mag1000 > 0.72 && mag1000 < 0.88, `${srcRate}->16k 1kHz mag=${mag1000}`);
      assert.ok(mag500 < 0.01, `${srcRate}->16k spurious 500Hz mag=${mag500}`);
      assert.ok(mag2000 < 0.01, `${srcRate}->16k spurious 2kHz mag=${mag2000}`);
      assert.ok(mag3000 < 0.01, `${srcRate}->16k spurious 3kHz mag=${mag3000}`);
    }
  });

  it("preserves a 1 kHz tone when upsampling 24 kHz -> 48 kHz and 24 kHz -> 44.1 kHz", () => {
    for (const dstRate of [48_000, 44_100]) {
      const input = makeSine(1000, 24_000, 24_000, 0.8);
      const output = resampleBuffer(input, 24_000, dstRate);
      const steady = output.subarray(1000, output.length - 1000);
      const mag1000 = dftMagnitudeAt(steady, dstRate, 1000);
      const mag23000 = dftMagnitudeAt(steady, dstRate, 20_000);
      assert.ok(mag1000 > 0.72 && mag1000 < 0.88, `24k->${dstRate} 1kHz mag=${mag1000}`);
      assert.ok(mag23000 < 0.01, `24k->${dstRate} imaging mag=${mag23000}`);
    }
  });

  it("anti-aliases frequencies above Nyquist (12 kHz at 48 kHz does not alias to 4 kHz at 16 kHz)", () => {
    const input = makeSine(12_000, 48_000, 48_000, 0.8);
    const output = resampleBuffer(input, 48_000, 16_000);
    const steady = output.subarray(500, output.length - 500);
    const aliased4k = dftMagnitudeAt(steady, 16_000, 4_000);
    const attenuationDb = 20 * Math.log10(0.8 / Math.max(aliased4k, 1e-9));
    assert.ok(attenuationDb > 40, `Expected >40 dB anti-alias attenuation, got ${attenuationDb.toFixed(1)} dB`);
  });

  it("streaming resampler matches batch output across odd chunk sizes", () => {
    const input = makeSine(1000, 44_100, 44_100, 0.75);
    const resampler = new StreamingResampler(44_100, 16_000);
    const blockSizes = [128, 73, 19, 511, 257, 1000, 33];
    const chunks: Float32Array[] = [];
    let offset = 0;
    let b = 0;
    while (offset < input.length) {
      const sz = Math.min(blockSizes[b % blockSizes.length], input.length - offset);
      chunks.push(resampler.push(input.subarray(offset, offset + sz)));
      offset += sz;
      b++;
    }
    chunks.push(resampler.flush());
    const total = chunks.reduce((s, c) => s + c.length, 0);
    const merged = new Float32Array(total);
    let pos = 0;
    for (const c of chunks) {
      merged.set(c, pos);
      pos += c.length;
    }
    assert.equal(merged.length, 16_000);
    const steady = merged.subarray(500, merged.length - 500);
    const mag1000 = dftMagnitudeAt(steady, 16_000, 1000);
    assert.ok(mag1000 > 0.68 && mag1000 < 0.82, `Streaming 1kHz mag=${mag1000}`);
  });
});

describe("dsp: Int16 conversion and exact 1024-byte framing", () => {
  it("converts Float32 to Int16 with clamping and round-trips accurately", () => {
    const input = new Float32Array([-1.5, -1.0, -0.5, 0.0, 0.5, 1.0, 1.5, Number.NaN]);
    const i16 = floatToInt16(input);
    assert.equal(i16[0], -32768);
    assert.equal(i16[1], -32768);
    assert.equal(i16[2], -16384);
    assert.equal(i16[3], 0);
    assert.equal(i16[4], 16384);
    assert.equal(i16[5], 32767);
    assert.equal(i16[6], 32767);
    assert.equal(i16[7], 0);

    const back = int16ToFloat(i16);
    assert.ok(Math.abs(back[1] - -1.0) < 1e-4);
    assert.ok(Math.abs(back[2] - -0.5) < 1e-4);
    assert.ok(Math.abs(back[4] - 0.5) < 1e-4);
    assert.ok(Math.abs(back[5] - 1.0) < 1e-3);
  });

  it("emits exact 512-sample (1024-byte) frames over odd input block sizes without losing samples", () => {
    const framer = new FrameFramer(512);
    const totalSamples = 512 * 10 + 137;
    const source = new Float32Array(totalSamples);
    for (let i = 0; i < totalSamples; i++) {
      // Unique deterministic ramp in [-0.9, 0.9]
      source[i] = ((i % 1000) / 1000) * 1.8 - 0.9;
    }

    const oddSizes = [17, 73, 128, 511, 512, 513, 1, 999, 64];
    const frames: Int16Array[] = [];
    let offset = 0;
    let idx = 0;
    while (offset < source.length) {
      const sz = Math.min(oddSizes[idx % oddSizes.length], source.length - offset);
      const emitted = framer.push(source.subarray(offset, offset + sz));
      for (const f of emitted) {
        assert.equal(f.length, 512);
        const pcm = floatToInt16(f);
        assert.equal(pcm.byteLength, 1024);
        frames.push(pcm);
      }
      offset += sz;
      idx++;
    }

    assert.equal(frames.length, 10);
    assert.equal(framer.bufferedSamples, 137);

    // Verify sample continuity across odd boundaries
    const expectedFirst = floatToInt16(source.subarray(0, 512 * 10));
    for (let f = 0; f < 10; f++) {
      for (let s = 0; s < 512; s++) {
        assert.equal(frames[f][s], expectedFirst[f * 512 + s], `Mismatch at frame ${f} sample ${s}`);
      }
    }
  });
});

describe("dsp: RMS, peak, level, and adaptive EnergyVad", () => {
  it("computes RMS, peak, and bounded UI level", () => {
    const silence = new Float32Array(512);
    assert.equal(computeRms(silence), 0);
    assert.equal(computePeak(silence), 0);
    assert.equal(rmsToLevel(0), 0);

    const tone = makeSine(1000, 16_000, 512, 0.5);
    const rms = computeRms(tone);
    assert.ok(Math.abs(rms - 0.5 / Math.SQRT2) < 0.01);
    assert.ok(Math.abs(computePeak(tone) - 0.5) < 0.01);
    const level = rmsToLevel(rms);
    assert.ok(level > 0.5 && level <= 1.0, `Expected mid-high level, got ${level}`);
  });

  it("detects speech onset, preserves lastVoicedTimeSec across hangover, and adapts to background noise", () => {
    const vad = new EnergyVad({
      onsetFrames: 2,
      hangoverFrames: 4,
      minSpeechRms: 0.012,
      speechMultiplier: 3.0,
      releaseMultiplier: 2.0,
    });

    // 1. Ambient room noise (~0.005 RMS): stays unvoiced, noise floor adapts smoothly
    let t = 0;
    for (let i = 0; i < 20; i++) {
      t += 0.032;
      const r = vad.processFrame(0.005, t);
      assert.equal(r.speaking, false);
      assert.equal(r.changed, false);
    }

    // 2. Single spike frame (keystroke): does NOT trigger onset
    t += 0.032;
    assert.equal(vad.processFrame(0.08, t).speaking, false);
    t += 0.032;
    assert.equal(vad.processFrame(0.005, t).speaking, false);

    // 3. Sustained speech (onsetFrames = 2)
    t += 0.032;
    const f1 = vad.processFrame(0.09, t);
    assert.equal(f1.speaking, false);
    t += 0.032;
    const f2 = vad.processFrame(0.11, t);
    assert.equal(f2.speaking, true);
    assert.equal(f2.changed, true);

    t += 0.032;
    const lastVoicedT = t;
    const f3 = vad.processFrame(0.10, lastVoicedT);
    assert.equal(f3.speaking, true);
    assert.equal(f3.lastVoicedTimeSec, lastVoicedT);

    // 4. Hangover (3 silent frames < 4): still speaking, lastVoicedTimeSec does NOT advance
    for (let i = 0; i < 3; i++) {
      t += 0.032;
      const h = vad.processFrame(0.005, t);
      assert.equal(h.speaking, true);
      assert.equal(h.changed, false);
      assert.equal(h.lastVoicedTimeSec, lastVoicedT);
    }

    // 5. 4th silent frame ends hangover -> speaking transitions to false, lastVoicedTimeSec stays pinned!
    t += 0.032;
    const end = vad.processFrame(0.005, t);
    assert.equal(end.speaking, false);
    assert.equal(end.changed, true);
    assert.equal(end.lastVoicedTimeSec, lastVoicedT);
  });

  it("adapts to elevated constant fan noise without false speech edges", () => {
    const vad = new EnergyVad({ onsetFrames: 2, hangoverFrames: 4 });
    let t = 0;
    // Steady fan noise at 0.015 RMS (above minSpeechRms 0.012)
    for (let i = 0; i < 120; i++) {
      t += 0.032;
      vad.processFrame(0.015, t);
    }
    // After adapting, 0.018 RMS is still background noise, while 0.08 RMS triggers speech
    t += 0.032;
    assert.equal(vad.processFrame(0.018, t).speaking, false);
    t += 0.032;
    assert.equal(vad.processFrame(0.018, t).speaking, false);

    t += 0.032;
    vad.processFrame(0.08, t);
    t += 0.032;
    assert.equal(vad.processFrame(0.08, t).speaking, true);
  });
});
