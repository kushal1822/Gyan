import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { PlaybackQueue } from "../../public/worklets/playback-queue.js";
import { floatToInt16 } from "../../public/worklets/dsp.js";

function makePcm24kTone(durationMs: number, freqHz = 440, amplitude = 0.5): Int16Array {
  const n = Math.round((durationMs / 1000) * 24_000);
  const f = new Float32Array(n);
  for (let i = 0; i < n; i++) {
    f[i] = amplitude * Math.sin((2 * Math.PI * freqHz * i) / 24_000);
  }
  return floatToInt16(f);
}

function makePcm24kSilence(durationMs: number): Int16Array {
  return new Int16Array(Math.round((durationMs / 1000) * 24_000));
}

interface PlaybackEvent {
  type: string;
  gen?: number;
  played_ms?: number;
  audioTime?: number;
  level?: number;
}

function renderDuration(
  queue: PlaybackQueue,
  sampleRate: number,
  durationMs: number,
  startTimeSec: number,
): { samples: Float32Array; events: PlaybackEvent[]; endTimeSec: number } {
  const quantum = 128;
  const totalSamples = Math.round((durationMs / 1000) * sampleRate);
  const blocks = Math.ceil(totalSamples / quantum);
  const samples = new Float32Array(blocks * quantum);
  const events: PlaybackEvent[] = [];
  let t = startTimeSec;
  for (let b = 0; b < blocks; b++) {
    const out = samples.subarray(b * quantum, (b + 1) * quantum);
    const ev = queue.render(out, t);
    for (const e of ev) events.push(e);
    t += quantum / sampleRate;
  }
  return { samples, events, endTimeSec: t };
}

describe("PlaybackQueue: pre-buffer, started/progress/done, underrun, flush, duck", () => {
  it("pre-buffers 60 ms before playing, stamps first non-silent sample, reports ~50 ms progress and done", () => {
    const sr = 48_000;
    const queue = new PlaybackQueue(sr, {
      initialPreBufferMs: 60,
      underrunGrowthMs: 30,
      drainTimeoutMs: 120,
      progressIntervalMs: 50,
    });

    // Enqueue only 40 ms (< 60 ms pre-buffer): should stay silent during immediate render
    queue.enqueue(1, 0, makePcm24kTone(40));
    const r1 = renderDuration(queue, sr, 20, 1.0);
    assert.equal(r1.events.filter((e) => e.type === "started").length, 0);
    const max1 = r1.samples.reduce((m, v) => Math.max(m, Math.abs(v)), 0);
    assert.equal(max1, 0, "Should remain silent while below 60 ms pre-buffer");

    // Enqueue another 160 ms (total 200 ms >= 60 ms): playback starts now!
    queue.enqueue(1, 1, makePcm24kTone(160));
    const r2 = renderDuration(queue, sr, 400, r1.endTimeSec);

    const started = r2.events.filter((e) => e.type === "started");
    assert.equal(started.length, 1);
    assert.equal(started[0].gen, 1);
    assert.ok(
      typeof started[0].audioTime === "number" &&
        started[0].audioTime >= r1.endTimeSec &&
        started[0].audioTime < r1.endTimeSec + 0.02,
      `Unexpected started audioTime: ${started[0].audioTime}`,
    );

    const progress = r2.events.filter((e) => e.type === "progress");
    assert.ok(progress.length >= 3, `Expected >=3 progress ticks for 200 ms audio, got ${progress.length}`);

    const done = r2.events.filter((e) => e.type === "done");
    assert.equal(done.length, 1);
    assert.equal(done[0].gen, 1);
    assert.ok(
      typeof done[0].played_ms === "number" && done[0].played_ms >= 190 && done[0].played_ms <= 215,
      `Expected played_ms ~200, got ${done[0].played_ms}`,
    );
  });

  it("stamps started audioTime on the first NON-SILENT sample, skipping leading silence", () => {
    const sr = 48_000;
    const queue = new PlaybackQueue(sr, { initialPreBufferMs: 60 });
    // 50 ms exact digital silence followed by 100 ms tone
    queue.enqueue(1, 0, makePcm24kSilence(50));
    queue.enqueue(1, 1, makePcm24kTone(100));

    const r = renderDuration(queue, sr, 120, 2.0);
    const started = r.events.find((e) => e.type === "started");
    assert.ok(started, "Expected started event");
    // Should occur around t = 2.0 + 0.050 s (within 5 ms for resampler group delay)
    assert.ok(
      started.audioTime! >= 2.045 && started.audioTime! <= 2.058,
      `Expected started around 2.050s, got ${started.audioTime}`,
    );
  });

  it("grows pre-buffer by +30 ms after a mid-generation underrun without premature done", () => {
    const sr = 44_100;
    const queue = new PlaybackQueue(sr, {
      initialPreBufferMs: 60,
      underrunGrowthMs: 30,
      drainTimeoutMs: 180,
    });
    assert.equal(queue.preBufferMs, 60);

    // Feed 80 ms -> plays out and runs dry for 50 ms (< 180 ms drainTimeout)
    queue.enqueue(1, 0, makePcm24kTone(80));
    const r1 = renderDuration(queue, sr, 130, 0);
    assert.equal(r1.events.filter((e) => e.type === "started").length, 1);
    assert.equal(r1.events.filter((e) => e.type === "done").length, 0);

    // Late chunk arrives -> counts as underrun, preBufferMs grows 60 -> 90 ms
    queue.enqueue(1, 1, makePcm24kTone(50));
    assert.equal(queue.underrunCount, 1);
    assert.equal(queue.preBufferMs, 90);

    // Only 50 ms buffered (< 90 ms new pre-buffer) -> holds until another chunk arrives
    const r2 = renderDuration(queue, sr, 20, r1.endTimeSec);
    assert.equal(
      r2.samples.reduce((m, v) => Math.max(m, Math.abs(v)), 0),
      0,
      "Should wait for 90 ms pre-buffer after underrun",
    );

    // Feed another 60 ms -> total 110 ms >= 90 ms -> resumes and finishes cleanly
    queue.enqueue(1, 2, makePcm24kTone(60));
    const r3 = renderDuration(queue, sr, 400, r2.endTimeSec);
    const done = r3.events.filter((e) => e.type === "done");
    assert.equal(done.length, 1);
    assert.ok(done[0].played_ms! >= 180 && done[0].played_ms! <= 205, `played_ms=${done[0].played_ms}`);
  });

  it("flush(gen) drops queued and active audio of gen <= n and keeps gen > n", () => {
    const sr = 48_000;
    const queue = new PlaybackQueue(sr, { initialPreBufferMs: 60, drainTimeoutMs: 120 });

    queue.enqueue(1, 0, makePcm24kTone(200));
    queue.enqueue(2, 0, makePcm24kTone(200));
    queue.enqueue(3, 0, makePcm24kTone(150));

    // Start playing gen 1 briefly
    const r1 = renderDuration(queue, sr, 30, 0);
    assert.equal(r1.events.find((e) => e.type === "started")?.gen, 1);

    // Flush <= 2 -> gen 1 and gen 2 dropped; gen 3 survives!
    queue.flush(2);

    // Late chunk for flushed gen 2 is rejected
    const late = queue.enqueue(2, 1, makePcm24kTone(100));
    assert.equal(late.accepted, false);

    // Render gen 3 to completion
    const r2 = renderDuration(queue, sr, 350, r1.endTimeSec);
    const startedGens = r2.events.filter((e) => e.type === "started").map((e) => e.gen);
    const doneGens = r2.events.filter((e) => e.type === "done").map((e) => e.gen);
    assert.deepEqual(startedGens, [3]);
    assert.deepEqual(doneGens, [3]);
  });

  it("duck(gain) smoothly ramps output amplitude down and back up", () => {
    const sr = 48_000;
    const queue = new PlaybackQueue(sr, { initialPreBufferMs: 60 });
    queue.enqueue(1, 0, makePcm24kTone(300, 1000, 0.8));

    // Play 60 ms at full gain (1.0)
    const full = renderDuration(queue, sr, 60, 0);
    const peakFull = full.samples.reduce((m, v) => Math.max(m, Math.abs(v)), 0);
    assert.ok(peakFull > 0.7 && peakFull < 0.9, `peakFull=${peakFull}`);

    // Duck to 0.25 (-12 dB) over 20 ms
    queue.duck(0.25, 20);
    const ramp = renderDuration(queue, sr, 20, full.endTimeSec);
    const ducked = renderDuration(queue, sr, 60, ramp.endTimeSec);
    const peakDucked = ducked.samples.reduce((m, v) => Math.max(m, Math.abs(v)), 0);
    assert.ok(peakDucked > 0.16 && peakDucked < 0.24, `peakDucked=${peakDucked}`);

    // Restore to 1.0 over 20 ms
    queue.duck(1.0, 20);
    const rampUp = renderDuration(queue, sr, 20, ducked.endTimeSec);
    const restored = renderDuration(queue, sr, 60, rampUp.endTimeSec);
    const peakRestored = restored.samples.reduce((m, v) => Math.max(m, Math.abs(v)), 0);
    assert.ok(peakRestored > 0.7 && peakRestored < 0.9, `peakRestored=${peakRestored}`);
  });

  it("plays a late clause of a drained gen (started/done again, played time carried over) and survives 300ms inter-clause pauses by default", () => {
    const sr = 48_000;
    const queue = new PlaybackQueue(sr); // default drainTimeoutMs >= 450 ms

    // Clause 1 (200 ms) -> 300 ms inter-clause TTS gap -> Clause 2 (200 ms) of SAME gen 1
    queue.enqueue(1, 0, makePcm24kTone(200));
    const r1 = renderDuration(queue, sr, 500, 0); // 200 ms audio + 300 ms gap
    assert.equal(r1.events.filter((e) => e.type === "started").length, 1);
    assert.equal(r1.events.filter((e) => e.type === "done").length, 0, "300 ms inter-clause gap must not prematurely emit done");

    const enq2 = queue.enqueue(1, 1, makePcm24kTone(200));
    assert.equal(enq2.accepted, true);
    assert.equal(queue.underrunCount, 1);
    assert.equal(queue.preBufferMs, 90);

    // Let Clause 2 play and drain past timeout
    const r2 = renderDuration(queue, sr, 800, r1.endTimeSec);
    assert.equal(r2.events.filter((e) => e.type === "started").length, 0, "Must not re-emit started for same gen");
    assert.equal(r2.events.filter((e) => e.type === "done").length, 1);

    // A clause arriving after gen 1 drained is still Gyan's current reply: no newer gen or flush covers it.
    const late = queue.enqueue(1, 2, makePcm24kTone(100));
    assert.equal(late.accepted, true);
    const r3 = renderDuration(queue, sr, 800, r2.endTimeSec);
    const started = r3.events.filter((e) => e.type === "started");
    assert.equal(started.length, 1, "playback of the late clause must be announced again");
    assert.equal(started[0].gen, 1);
    assert.ok((started[0].played_ms ?? 0) >= 390, `played time must carry over, got ${started[0].played_ms}`);
    const done = r3.events.filter((e) => e.type === "done");
    assert.equal(done.length, 1);
    assert.ok((done[0].played_ms ?? 0) >= 490, `done must count all three clauses, got ${done[0].played_ms}`);
    const progress = r3.events.filter((e) => e.type === "progress");
    assert.ok(progress.length > 0 && (progress[0].played_ms ?? 0) >= 390);
    assert.ok(r3.samples.some((s) => Math.abs(s) > 0.1), "the late clause must be audible");
  });

  it("drops late chunks for a drained gen once a higher gen arrives or a flush covers it", () => {
    const sr = 48_000;

    const superseded = new PlaybackQueue(sr, { drainTimeoutMs: 120 });
    superseded.enqueue(1, 0, makePcm24kTone(100));
    const r1 = renderDuration(superseded, sr, 400, 0);
    assert.equal(r1.events.filter((e) => e.type === "done").length, 1);
    assert.equal(superseded.enqueue(2, 0, makePcm24kTone(100)).accepted, true);
    const afterHigher = superseded.enqueue(1, 1, makePcm24kTone(100));
    assert.equal(afterHigher.accepted, false);
    assert.equal(afterHigher.reason, "completed");

    const flushed = new PlaybackQueue(sr, { drainTimeoutMs: 120 });
    flushed.enqueue(1, 0, makePcm24kTone(100));
    renderDuration(flushed, sr, 400, 0);
    flushed.flush(1);
    const afterFlush = flushed.enqueue(1, 1, makePcm24kTone(100));
    assert.equal(afterFlush.accepted, false);
    assert.equal(afterFlush.reason, "flushed");

    const reopened = new PlaybackQueue(sr, { drainTimeoutMs: 120 });
    reopened.enqueue(1, 0, makePcm24kTone(100));
    renderDuration(reopened, sr, 400, 0);
    const replay = reopened.enqueue(1, 0, makePcm24kTone(100));
    assert.equal(replay.accepted, false, "a drained gen keeps its sequence numbers");
    assert.equal(replay.reason, "duplicate_seq");
  });
});
