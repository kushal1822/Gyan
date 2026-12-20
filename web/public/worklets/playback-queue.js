// Multi-generation 24 kHz -> native-rate playback ring buffer and state machine.
// Shared by playback-processor.js (AudioWorklet) and Node unit tests.

import {
  StreamingResampler,
  int16ToFloat,
  computeRms,
  rmsToLevel,
} from "./dsp.js";

const DEFAULT_INPUT_SAMPLE_RATE = 24_000;

/**
 * Growable circular Float32 ring buffer with zero per-sample allocations.
 */
class FloatRingBuffer {
  /**
   * @param {number} initialCapacity
   */
  constructor(initialCapacity = 16_384) {
    let cap = 1024;
    while (cap < initialCapacity) cap *= 2;
    this._buf = new Float32Array(cap);
    this._mask = cap - 1;
    this._read = 0;
    this._write = 0;
    this._size = 0;
  }

  /** @returns {number} */
  get available() {
    return this._size;
  }

  clear() {
    this._read = 0;
    this._write = 0;
    this._size = 0;
  }

  /**
   * @param {number} extra
   */
  _ensureSpace(extra) {
    const needed = this._size + extra;
    if (needed <= this._buf.length) return;
    let cap = this._buf.length;
    while (cap < needed) cap *= 2;
    const next = new Float32Array(cap);
    const firstPart = Math.min(this._size, this._buf.length - this._read);
    next.set(this._buf.subarray(this._read, this._read + firstPart), 0);
    const secondPart = this._size - firstPart;
    if (secondPart > 0) {
      next.set(this._buf.subarray(0, secondPart), firstPart);
    }
    this._buf = next;
    this._mask = cap - 1;
    this._read = 0;
    this._write = this._size;
  }

  /**
   * @param {Float32Array} samples
   */
  push(samples) {
    const n = samples.length;
    if (n === 0) return;
    this._ensureSpace(n);
    const cap = this._buf.length;
    const firstPart = Math.min(n, cap - this._write);
    this._buf.set(samples.subarray(0, firstPart), this._write);
    const secondPart = n - firstPart;
    if (secondPart > 0) {
      this._buf.set(samples.subarray(firstPart), 0);
    }
    this._write = (this._write + n) & this._mask;
    this._size += n;
  }

  /**
   * Pop a single sample (caller must ensure available > 0).
   * @returns {number}
   */
  popOne() {
    const s = this._buf[this._read];
    this._read = (this._read + 1) & this._mask;
    this._size--;
    return s;
  }
}

/**
 * @typedef {object} PlaybackQueueOptions
 * @property {number} [inputSampleRate]
 * @property {number} [initialPreBufferMs]
 * @property {number} [underrunGrowthMs]
 * @property {number} [maxPreBufferMs]
 * @property {number} [drainTimeoutMs]
 * @property {number} [preBufferTimeoutMs]
 * @property {number} [progressIntervalMs]
 * @property {number} [nonSilentThreshold]
 */

/**
 * @typedef {object} PlaybackEvent
 * @property {string} type
 * @property {number} [gen]
 * @property {number} [played_ms]
 * @property {number} [audioTime]
 * @property {number} [level]
 */

/**
 * @typedef {object} GenEntry
 * @property {number} gen
 * @property {number} lastSeq
 * @property {StreamingResampler} resampler
 * @property {FloatRingBuffer} ring
 * @property {boolean} preBuffering
 * @property {boolean} started
 * @property {boolean} wasDraining
 * @property {boolean} tailFlushed
 * @property {number} playedSamples
 * @property {number} emptySamples
 * @property {number} waitSamples
 */

export class PlaybackQueue {
  /**
   * @param {number} outputSampleRate
   * @param {PlaybackQueueOptions} [options]
   */
  constructor(outputSampleRate, options = {}) {
    if (!(outputSampleRate > 0)) {
      throw new Error(`Invalid outputSampleRate: ${outputSampleRate}`);
    }
    this.outputSampleRate = Math.round(outputSampleRate);
    this.inputSampleRate = options.inputSampleRate ?? DEFAULT_INPUT_SAMPLE_RATE;
    this.initialPreBufferMs = options.initialPreBufferMs ?? 60;
    this.underrunGrowthMs = options.underrunGrowthMs ?? 30;
    this.maxPreBufferMs = options.maxPreBufferMs ?? 240;
    this.drainTimeoutMs = options.drainTimeoutMs ?? 450;
    this.preBufferTimeoutMs = options.preBufferTimeoutMs ?? 120;
    this.progressIntervalMs = options.progressIntervalMs ?? 50;
    this.nonSilentThreshold = options.nonSilentThreshold ?? 1e-4;

    this.preBufferMs = this.initialPreBufferMs;
    this.underrunCount = 0;
    this.flushedUpToGen = 0;
    /**
     * Drained gens -> their last seq and played samples. A late chunk reopens a drained gen until a
     * higher gen or a flush covers it (the server may pause longer than the drain timeout between
     * clauses); played time carries on from where it stopped so interrupts report the whole reply.
     * @type {Map<number, { lastSeq: number; playedSamples: number }>}
     */
    this._completedGens = new Map();
    this._highestGen = 0;

    /** @type {GenEntry[]} */
    this._entries = [];

    // Smooth gain ramp for ducking
    this._gain = 1.0;
    this._targetGain = 1.0;
    this._gainStep = 0;
    this._gainRampRemaining = 0;

    // Micro de-click decay on hard flush (~2 ms)
    this._lastOutSample = 0;
    this._declickRemaining = 0;
    this._declickTotal = Math.max(1, Math.round(0.002 * this.outputSampleRate));
    this._declickStart = 0;

    // Progress & idle level tracking
    this._progressSamples = 0;
    this._wasActive = false;
  }

  /** @returns {number} */
  get activeGen() {
    return this._entries.length > 0 ? this._entries[0].gen : 0;
  }

  reset() {
    this._entries = [];
    this._completedGens.clear();
    this._highestGen = 0;
    this.preBufferMs = this.initialPreBufferMs;
    this.underrunCount = 0;
    this.flushedUpToGen = 0;
    this._gain = 1.0;
    this._targetGain = 1.0;
    this._gainStep = 0;
    this._gainRampRemaining = 0;
    this._lastOutSample = 0;
    this._declickRemaining = 0;
    this._progressSamples = 0;
    this._wasActive = false;
  }

  /**
   * Enqueue a 24 kHz PCM16 chunk for generation `gen` and sequence `seq`.
   * @param {number} gen
   * @param {number} seq
   * @param {Int16Array} pcm
   * @returns {{ accepted: boolean; reason?: string }}
   */
  enqueue(gen, seq, pcm) {
    if (gen <= this.flushedUpToGen) {
      return { accepted: false, reason: "flushed" };
    }
    const drained = this._completedGens.get(gen);
    if (drained !== undefined && gen < this._highestGen) {
      return { accepted: false, reason: "completed" };
    }
    if (!pcm || pcm.length === 0) {
      return { accepted: false, reason: "empty" };
    }

    // Find existing entry for gen, or reject if older than active gen
    let entry = this._entries.find((e) => e.gen === gen);
    if (!entry && this._entries.length > 0 && gen < this._entries[0].gen) {
      return { accepted: false, reason: "stale_gen" };
    }
    const lastSeq = entry ? entry.lastSeq : (drained?.lastSeq ?? -1);
    if (seq <= lastSeq) {
      return { accepted: false, reason: "duplicate_seq" };
    }
    if (!entry) {
      this._completedGens.delete(gen);
      entry = {
        gen,
        lastSeq,
        resampler: new StreamingResampler(this.inputSampleRate, this.outputSampleRate),
        ring: new FloatRingBuffer(Math.round(this.outputSampleRate * 2)),
        preBuffering: true,
        started: false,
        wasDraining: false,
        tailFlushed: false,
        playedSamples: drained?.playedSamples ?? 0,
        emptySamples: 0,
        waitSamples: 0,
      };
      this._entries.push(entry);
      this._entries.sort((a, b) => a.gen - b.gen);
    }
    if (gen > this._highestGen) {
      this._highestGen = gen;
    }
    entry.lastSeq = seq;

    const floatSamples = int16ToFloat(pcm);
    const resampled = entry.resampler.push(floatSamples);
    entry.ring.push(resampled);
    entry.emptySamples = 0;
    entry.waitSamples = 0;

    // A chunk arriving while an active generation was empty/draining is an underrun.
    if (entry.wasDraining) {
      this.underrunCount++;
      this.preBufferMs = Math.min(
        this.maxPreBufferMs,
        this.preBufferMs + this.underrunGrowthMs,
      );
      entry.preBuffering = true;
      entry.wasDraining = false;
    }

    return { accepted: true };
  }

  /**
   * Drop all queued and active audio with generation <= `gen`.
   * @param {number} gen
   */
  flush(gen) {
    if (gen > this.flushedUpToGen) {
      this.flushedUpToGen = gen;
    }
    const activeDropped =
      this._entries.length > 0 && this._entries[0].gen <= this.flushedUpToGen;
    this._entries = this._entries.filter((e) => e.gen > this.flushedUpToGen);

    if (activeDropped) {
      this._progressSamples = 0;
      if (Math.abs(this._lastOutSample) > 1e-5) {
        this._declickStart = this._lastOutSample;
        this._declickRemaining = this._declickTotal;
      }
    }
  }

  /**
   * Smoothly ramp playback output gain to `targetGain` (0..1) over `rampMs`.
   * @param {number} targetGain
   * @param {number} [rampMs=20]
   */
  duck(targetGain, rampMs = 20) {
    const clamped =
      !Number.isFinite(targetGain) ? 1.0 : targetGain < 0 ? 0 : targetGain > 1 ? 1 : targetGain;
    this._targetGain = clamped;
    const steps = Math.max(1, Math.round((Math.max(0, rampMs) / 1000) * this.outputSampleRate));
    if (steps <= 1) {
      this._gain = clamped;
      this._gainStep = 0;
      this._gainRampRemaining = 0;
    } else {
      this._gainStep = (clamped - this._gain) / steps;
      this._gainRampRemaining = steps;
    }
  }

  /**
   * Advance the gain ramp by one sample and return the current gain.
   * @returns {number}
   */
  _nextGain() {
    if (this._gainRampRemaining > 0) {
      this._gain += this._gainStep;
      this._gainRampRemaining--;
      if (this._gainRampRemaining === 0) {
        this._gain = this._targetGain;
      }
    }
    return this._gain;
  }

  /**
   * Fill `output` (mono Float32Array) for the render quantum starting at
   * `currentTimeSec`, returning any playback lifecycle events generated.
   * @param {Float32Array} output
   * @param {number} currentTimeSec
   * @returns {PlaybackEvent[]}
   */
  render(output, currentTimeSec) {
    const n = output.length;
    /** @type {PlaybackEvent[]} */
    const events = [];
    const sr = this.outputSampleRate;
    const preBufferSamples = Math.round((this.preBufferMs / 1000) * sr);
    const drainTimeoutSamples = Math.round((this.drainTimeoutMs / 1000) * sr);
    const preBufferTimeoutSamples = Math.round((this.preBufferTimeoutMs / 1000) * sr);
    const progressIntervalSamples = Math.max(
      1,
      Math.round((this.progressIntervalMs / 1000) * sr),
    );

    let activeGenForProgress = 0;
    let activePlayedSamplesForProgress = 0;
    let producedAudioInBlock = false;

    for (let i = 0; i < n; i++) {
      // Apply micro de-click ramp if a generation was just flushed
      if (this._declickRemaining > 0) {
        const frac = this._declickRemaining / this._declickTotal;
        const s = this._declickStart * frac;
        output[i] = s;
        this._lastOutSample = s;
        this._declickRemaining--;
        this._nextGain();
        continue;
      }

      if (this._entries.length === 0) {
        output[i] = 0;
        this._lastOutSample = 0;
        this._nextGain();
        continue;
      }

      const entry = this._entries[0];
      const hasNextGen = this._entries.length > 1;

      if (entry.preBuffering) {
        if (
          entry.ring.available >= preBufferSamples ||
          hasNextGen ||
          entry.waitSamples >= preBufferTimeoutSamples
        ) {
          entry.preBuffering = false;
        } else {
          entry.waitSamples++;
          output[i] = 0;
          this._lastOutSample = 0;
          this._nextGain();
          continue;
        }
      }

      // If a newer gen is queued behind this one and ring is dry, flush resampler tail once
      if (entry.ring.available === 0 && hasNextGen && !entry.tailFlushed) {
        entry.tailFlushed = true;
        const tail = entry.resampler.flush();
        if (tail.length > 0) {
          entry.ring.push(tail);
        }
      }

      if (entry.ring.available > 0) {
        const raw = entry.ring.popOne();
        const g = this._nextGain();
        const sample = raw * g;
        output[i] = sample;
        this._lastOutSample = sample;
        entry.playedSamples++;
        entry.emptySamples = 0;
        producedAudioInBlock = true;
        activeGenForProgress = entry.gen;
        activePlayedSamplesForProgress = entry.playedSamples;

        if (!entry.started && Math.abs(raw) >= this.nonSilentThreshold) {
          entry.started = true;
          events.push({
            type: "started",
            gen: entry.gen,
            played_ms: Math.round((entry.playedSamples / sr) * 1000),
            audioTime: currentTimeSec + i / sr,
          });
        }
      } else {
        // Buffer is empty for the active entry
        output[i] = 0;
        this._lastOutSample = 0;
        this._nextGain();

        if (entry.started) {
          entry.wasDraining = true;
        }
        entry.emptySamples++;

        if (hasNextGen || entry.emptySamples >= drainTimeoutSamples) {
          const playedMs = Math.round((entry.playedSamples / sr) * 1000);
          this._completedGens.set(entry.gen, {
            lastSeq: entry.lastSeq,
            playedSamples: entry.playedSamples,
          });
          events.push({
            type: "done",
            gen: entry.gen,
            played_ms: playedMs,
          });
          this._entries.shift();
          this._progressSamples = 0;
        }
      }
    }

    if (producedAudioInBlock) {
      this._wasActive = true;
      this._progressSamples += n;
      if (this._progressSamples >= progressIntervalSamples) {
        this._progressSamples = 0;
        const level = rmsToLevel(computeRms(output));
        events.push({
          type: "progress",
          gen: activeGenForProgress,
          played_ms: Math.round((activePlayedSamplesForProgress / sr) * 1000),
          level,
        });
      }
    } else if (this._wasActive && this._entries.length === 0) {
      this._wasActive = false;
      this._progressSamples = 0;
      events.push({ type: "level", level: 0 });
    }

    return events;
  }
}
