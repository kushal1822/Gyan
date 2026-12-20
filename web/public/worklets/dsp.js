// Pure DSP utilities shared by AudioWorklets (browser) and Node unit tests.
// Plain ES module with zero DOM or Node dependencies.

const PHASE_BINS = 128;

/**
 * Greatest common divisor for exact rational sample-rate stepping.
 * @param {number} a
 * @param {number} b
 * @returns {number}
 */
function gcd(a, b) {
  let x = Math.abs(Math.round(a));
  let y = Math.abs(Math.round(b));
  while (y !== 0) {
    const t = x % y;
    x = y;
    y = t;
  }
  return x || 1;
}

/**
 * Downmix an array of channel Float32Arrays to mono by averaging.
 * @param {readonly Float32Array[]} channels
 * @param {Float32Array} [out]
 * @returns {Float32Array}
 */
export function downmixToMono(channels, out) {
  if (!channels || channels.length === 0) {
    return out && out.length === 0 ? out : new Float32Array(0);
  }
  const len = channels[0].length;
  const target = out && out.length === len ? out : new Float32Array(len);
  if (channels.length === 1) {
    target.set(channels[0]);
    return target;
  }
  const inv = 1 / channels.length;
  for (let i = 0; i < len; i++) {
    let sum = 0;
    for (let c = 0; c < channels.length; c++) {
      sum += channels[c][i];
    }
    target[i] = sum * inv;
  }
  return target;
}

/**
 * Precompute a Blackman-windowed sinc polyphase FIR table.
 * @param {number} radius Half-width in source samples
 * @param {number} cutoff Normalized cutoff frequency in cycles per source sample (0..0.5)
 * @returns {Float32Array[]} Array of (PHASE_BINS + 1) normalized kernels of length (2*radius + 1)
 */
function buildPolyphaseTable(radius, cutoff) {
  const taps = 2 * radius + 1;
  /** @type {Float32Array[]} */
  const table = new Array(PHASE_BINS + 1);
  const twoPiCutoff = 2 * Math.PI * cutoff;
  const span = 2 * radius;

  for (let b = 0; b <= PHASE_BINS; b++) {
    const frac = b / PHASE_BINS;
    const kernel = new Float32Array(taps);
    let sum = 0;
    for (let k = -radius; k <= radius; k++) {
      const x = k - frac;
      const u = (x + radius) / span;
      if (u <= 0 || u >= 1) {
        kernel[k + radius] = 0;
        continue;
      }
      const sinc = Math.abs(x) < 1e-12 ? 1 : Math.sin(twoPiCutoff * x) / (twoPiCutoff * x);
      const win =
        0.42 - 0.5 * Math.cos(2 * Math.PI * u) + 0.08 * Math.cos(4 * Math.PI * u);
      const val = sinc * win;
      kernel[k + radius] = val;
      sum += val;
    }
    if (sum !== 0) {
      const inv = 1 / sum;
      for (let i = 0; i < taps; i++) {
        kernel[i] *= inv;
      }
    }
    table[b] = kernel;
  }
  return table;
}

/**
 * Anti-aliased Blackman-windowed sinc streaming resampler with exact rational
 * phase stepping (zero long-session drift).
 */
export class StreamingResampler {
  /**
   * @param {number} srcRate Source sample rate in Hz
   * @param {number} dstRate Destination sample rate in Hz
   */
  constructor(srcRate, dstRate) {
    if (!(srcRate > 0) || !(dstRate > 0)) {
      throw new Error(`Invalid sample rates: ${srcRate} -> ${dstRate}`);
    }
    this.srcRate = Math.round(srcRate);
    this.dstRate = Math.round(dstRate);
    this.identity = this.srcRate === this.dstRate;
    this.ratio = this.srcRate / this.dstRate;

    const g = gcd(this.srcRate, this.dstRate);
    this.stepNum = this.srcRate / g;
    this.stepDen = this.dstRate / g;

    if (this.identity) {
      this.radius = 0;
      this.taps = 1;
      /** @type {Float32Array[]} */
      this.table = [];
      this.delaySeconds = 0;
      this.history = new Float32Array(0);
      this.histLen = 0;
      this.posInt = 0;
      this.posRem = 0;
    } else {
      const isDown = this.ratio > 1;
      this.radius = isDown ? Math.min(48, Math.max(12, Math.ceil(8 * this.ratio))) : 8;
      this.taps = 2 * this.radius + 1;
      const cutoff = isDown ? 0.43 / this.ratio : 0.45;
      this.table = buildPolyphaseTable(this.radius, cutoff);
      this.delaySeconds = this.radius / this.srcRate;

      this.history = new Float32Array(Math.max(2048, this.taps * 4));
      this.histLen = this.radius; // causal zero prefix
      this.posInt = this.radius;
      this.posRem = 0;
    }

    this.totalIn = 0;
    this.totalOut = 0;
  }

  /** Reset internal filter history and counters. */
  reset() {
    this.totalIn = 0;
    this.totalOut = 0;
    if (this.identity) {
      this.histLen = 0;
      this.posInt = 0;
      this.posRem = 0;
      return;
    }
    this.history.fill(0, 0, this.radius);
    this.histLen = this.radius;
    this.posInt = this.radius;
    this.posRem = 0;
  }

  /**
   * Ensure history buffer has capacity for `needed` samples.
   * @param {number} needed
   */
  _ensureCapacity(needed) {
    if (needed <= this.history.length) return;
    let cap = this.history.length || 2048;
    while (cap < needed) cap *= 2;
    const next = new Float32Array(cap);
    next.set(this.history.subarray(0, this.histLen), 0);
    this.history = next;
  }

  /**
   * Push a chunk of mono Float32 samples at `srcRate` and return resampled
   * Float32 samples at `dstRate`.
   * @param {Float32Array} input
   * @returns {Float32Array}
   */
  push(input) {
    const n = input.length;
    if (n === 0) return new Float32Array(0);
    this.totalIn += n;

    if (this.identity) {
      this.totalOut += n;
      return new Float32Array(input);
    }

    this._ensureCapacity(this.histLen + n);
    this.history.set(input, this.histLen);
    this.histLen += n;

    return this._drain(Number.POSITIVE_INFINITY);
  }

  /**
   * Flush trailing samples for finite-buffer resampling so total emitted
   * length matches `Math.round(totalIn * dstRate / srcRate)`.
   * @returns {Float32Array}
   */
  flush() {
    if (this.identity) return new Float32Array(0);
    const targetOut = Math.round((this.totalIn * this.dstRate) / this.srcRate);
    const remaining = targetOut - this.totalOut;
    if (remaining <= 0) return new Float32Array(0);

    const pad = this.radius + Math.ceil(this.ratio) + 4;
    this._ensureCapacity(this.histLen + pad);
    this.history.fill(0, this.histLen, this.histLen + pad);
    this.histLen += pad;

    return this._drain(remaining);
  }

  /**
   * @param {number} maxSamples
   * @returns {Float32Array}
   */
  _drain(maxSamples) {
    const radius = this.radius;
    const taps = this.taps;
    const limit = this.histLen - radius;
    if (this.posInt >= limit || maxSamples <= 0) {
      return new Float32Array(0);
    }

    // Upper bound on samples that can be produced from current history
    const availIn = limit - this.posInt;
    const estOut = Math.min(
      maxSamples,
      Math.ceil((availIn * this.stepDen) / this.stepNum) + 2,
    );
    const out = new Float32Array(estOut);
    let outIdx = 0;

    const history = this.history;
    const table = this.table;
    const stepNum = this.stepNum;
    const stepDen = this.stepDen;
    let posInt = this.posInt;
    let posRem = this.posRem;

    while (posInt < limit && outIdx < maxSamples) {
      const frac = posRem / stepDen;
      const exactBin = frac * PHASE_BINS;
      const bin0 = Math.floor(exactBin);
      const alpha = exactBin - bin0;
      const k0 = table[bin0];
      const k1 = bin0 < PHASE_BINS ? table[bin0 + 1] : k0;
      const base = posInt - radius;

      let acc = 0;
      if (alpha < 1e-6) {
        for (let t = 0; t < taps; t++) {
          acc += history[base + t] * k0[t];
        }
      } else {
        const oneMinusAlpha = 1 - alpha;
        for (let t = 0; t < taps; t++) {
          acc += history[base + t] * (k0[t] * oneMinusAlpha + k1[t] * alpha);
        }
      }

      out[outIdx++] = acc;
      posRem += stepNum;
      const adv = Math.floor(posRem / stepDen);
      posInt += adv;
      posRem -= adv * stepDen;
    }

    this.posInt = posInt;
    this.posRem = posRem;
    this.totalOut += outIdx;

    // Compact history by discarding consumed samples before (posInt - radius)
    const drop = Math.max(0, this.posInt - radius);
    if (drop > 0) {
      const keep = this.histLen - drop;
      history.copyWithin(0, drop, this.histLen);
      this.histLen = keep;
      this.posInt -= drop;
    }

    return outIdx === out.length ? out : out.subarray(0, outIdx);
  }
}

/**
 * Convenience batch resampler for finite buffers.
 * @param {Float32Array} input
 * @param {number} srcRate
 * @param {number} dstRate
 * @returns {Float32Array}
 */
export function resampleBuffer(input, srcRate, dstRate) {
  if (input.length === 0) return new Float32Array(0);
  const r = new StreamingResampler(srcRate, dstRate);
  const main = r.push(input);
  const tail = r.flush();
  if (tail.length === 0) return main;
  const out = new Float32Array(main.length + tail.length);
  out.set(main, 0);
  out.set(tail, main.length);
  return out;
}

/**
 * Convert Float32 samples in [-1, 1] to Int16 PCM16 samples with clamping.
 * @param {Float32Array} input
 * @param {Int16Array} [out]
 * @returns {Int16Array}
 */
export function floatToInt16(input, out) {
  const len = input.length;
  const target = out && out.length === len ? out : new Int16Array(len);
  for (let i = 0; i < len; i++) {
    const s = input[i];
    if (Number.isNaN(s)) {
      target[i] = 0;
    } else if (s <= -1) {
      target[i] = -32768;
    } else if (s >= 1) {
      target[i] = 32767;
    } else {
      const scaled = s < 0 ? Math.round(s * 32768) : Math.round(s * 32767);
      target[i] = scaled < -32768 ? -32768 : scaled > 32767 ? 32767 : scaled;
    }
  }
  return target;
}

/**
 * Convert Int16 PCM16 samples to Float32 in [-1, 1).
 * @param {Int16Array} input
 * @param {Float32Array} [out]
 * @returns {Float32Array}
 */
export function int16ToFloat(input, out) {
  const len = input.length;
  const target = out && out.length === len ? out : new Float32Array(len);
  for (let i = 0; i < len; i++) {
    target[i] = input[i] / 32768;
  }
  return target;
}

/**
 * Root-mean-square amplitude of a Float32 buffer.
 * @param {Float32Array} samples
 * @returns {number}
 */
export function computeRms(samples) {
  const len = samples.length;
  if (len === 0) return 0;
  let sumSq = 0;
  for (let i = 0; i < len; i++) {
    const v = samples[i];
    sumSq += v * v;
  }
  return Math.sqrt(sumSq / len);
}

/**
 * Peak absolute amplitude of a Float32 buffer.
 * @param {Float32Array} samples
 * @returns {number}
 */
export function computePeak(samples) {
  let peak = 0;
  for (let i = 0; i < samples.length; i++) {
    const a = Math.abs(samples[i]);
    if (a > peak) peak = a;
  }
  return peak;
}

/**
 * Convert linear RMS to decibels full-scale (dBFS).
 * @param {number} rms
 * @returns {number}
 */
export function rmsToDb(rms) {
  return 20 * Math.log10(Math.max(rms, 1e-9));
}

/**
 * Map linear RMS to a perceptually scaled UI meter level in [0, 1].
 * @param {number} rms
 * @returns {number}
 */
export function rmsToLevel(rms) {
  if (!(rms > 1e-5)) return 0;
  const db = rmsToDb(rms);
  const minDb = -55;
  const maxDb = -6;
  const norm = (db - minDb) / (maxDb - minDb);
  return norm <= 0 ? 0 : norm >= 1 ? 1 : norm;
}

/**
 * Accumulates arbitrary-sized Float32 input blocks and emits fixed-size
 * Float32 frames (e.g. 512 samples = 32 ms at 16 kHz = 1,024 PCM16 bytes).
 */
export class FrameFramer {
  /**
   * @param {number} [frameSize=512]
   */
  constructor(frameSize = 512) {
    this.frameSize = frameSize;
    this._buf = new Float32Array(frameSize * 4);
    this._len = 0;
  }

  /** @returns {number} */
  get bufferedSamples() {
    return this._len;
  }

  reset() {
    this._len = 0;
  }

  /**
   * Push samples and return an array of exact `frameSize` Float32Arrays.
   * @param {Float32Array} samples
   * @returns {Float32Array[]}
   */
  push(samples) {
    const n = samples.length;
    if (n === 0) return [];
    const needed = this._len + n;
    if (needed > this._buf.length) {
      let cap = this._buf.length;
      while (cap < needed) cap *= 2;
      const next = new Float32Array(cap);
      next.set(this._buf.subarray(0, this._len), 0);
      this._buf = next;
    }
    this._buf.set(samples, this._len);
    this._len += n;

    /** @type {Float32Array[]} */
    const frames = [];
    let offset = 0;
    while (this._len - offset >= this.frameSize) {
      const frame = new Float32Array(this.frameSize);
      frame.set(this._buf.subarray(offset, offset + this.frameSize));
      frames.push(frame);
      offset += this.frameSize;
    }
    if (offset > 0) {
      const remaining = this._len - offset;
      if (remaining > 0) {
        this._buf.copyWithin(0, offset, this._len);
      }
      this._len = remaining;
    }
    return frames;
  }
}

/**
 * @typedef {object} EnergyVadOptions
 * @property {number} [minSpeechRms]
 * @property {number} [speechMultiplier]
 * @property {number} [releaseMultiplier]
 * @property {number} [onsetFrames]
 * @property {number} [hangoverFrames]
 * @property {number} [initialNoiseFloor]
 * @property {number} [maxNoiseFloor]
 * @property {number} [thresholdBoost]
 */

/**
 * @typedef {object} VadFrameResult
 * @property {boolean} speaking
 * @property {boolean} changed
 * @property {boolean} isVoiced
 * @property {number} noiseFloor
 * @property {number | null} lastVoicedTimeSec
 */

/**
 * Adaptive-noise-floor energy VAD with hysteresis, onset debouncing, and
 * hangover. Stamps `lastVoicedTimeSec` strictly on voiced frames (not hangover).
 */
export class EnergyVad {
  /**
   * @param {EnergyVadOptions} [options]
   */
  constructor(options = {}) {
    this.minSpeechRms = options.minSpeechRms ?? 0.012;
    this.speechMultiplier = options.speechMultiplier ?? 3.0;
    this.releaseMultiplier = options.releaseMultiplier ?? 2.0;
    this.onsetFrames = options.onsetFrames ?? 2;
    this.hangoverFrames = options.hangoverFrames ?? 8;
    this.initialNoiseFloor = options.initialNoiseFloor ?? 0.004;
    this.maxNoiseFloor = options.maxNoiseFloor ?? 0.08;
    this.thresholdBoost = options.thresholdBoost ?? 1.0;

    this.noiseFloor = this.initialNoiseFloor;
    this.speaking = false;
    this._voicedRun = 0;
    this._unvoicedRun = 0;
    this._frameCount = 0;
    /** @type {number | null} */
    this.lastVoicedTimeSec = null;
  }

  /**
   * @param {number} boost
   */
  setThresholdBoost(boost) {
    this.thresholdBoost = Number.isFinite(boost) && boost >= 1 ? boost : 1.0;
  }

  reset() {
    this.noiseFloor = this.initialNoiseFloor;
    this.speaking = false;
    this._voicedRun = 0;
    this._unvoicedRun = 0;
    this._frameCount = 0;
    this.lastVoicedTimeSec = null;
  }

  /**
   * Force speaking off (e.g. when mic becomes gated in speakers mode).
   * @returns {boolean} True if speaking transitioned from true to false
   */
  forceSilence() {
    const wasSpeaking = this.speaking;
    this.speaking = false;
    this._voicedRun = 0;
    this._unvoicedRun = 0;
    return wasSpeaking;
  }

  /**
   * Process one frame's RMS at `frameEndTimeSec` (AudioContext clock).
   * @param {number} rms
   * @param {number} frameEndTimeSec
   * @returns {VadFrameResult}
   */
  processFrame(rms, frameEndTimeSec) {
    this._frameCount++;
    const boost = this.thresholdBoost;
    const enterThreshold =
      Math.max(this.minSpeechRms, this.noiseFloor * this.speechMultiplier) * boost;
    const stayThreshold =
      Math.max(this.minSpeechRms * 0.7, this.noiseFloor * this.releaseMultiplier) * boost;

    const isVoiced = this.speaking ? rms >= stayThreshold : rms >= enterThreshold;
    const prevSpeaking = this.speaking;

    if (isVoiced) {
      this._voicedRun++;
      this._unvoicedRun = 0;
      if (this.speaking || this._voicedRun >= this.onsetFrames) {
        this.speaking = true;
        this.lastVoicedTimeSec = frameEndTimeSec;
      }
      // Slow capped upward tracking so constant elevated fan noise can settle
      // without letting genuine loud speech drag the floor up quickly.
      const cappedTarget = Math.min(rms, Math.max(this.noiseFloor * 2.5, this.minSpeechRms * 2));
      if (cappedTarget > this.noiseFloor) {
        this.noiseFloor = Math.min(
          this.maxNoiseFloor,
          this.noiseFloor + (cappedTarget - this.noiseFloor) * 0.015,
        );
      }
    } else {
      this._voicedRun = 0;
      if (this.speaking) {
        this._unvoicedRun++;
        if (this._unvoicedRun >= this.hangoverFrames) {
          this.speaking = false;
          this._unvoicedRun = 0;
        }
      }
      // Adapt noise floor while unvoiced (faster downward or during startup calibration)
      const alpha =
        rms < this.noiseFloor ? 0.1 : this._frameCount < 15 ? 0.15 : 0.05;
      this.noiseFloor = Math.min(
        this.maxNoiseFloor,
        Math.max(1e-4, this.noiseFloor + (rms - this.noiseFloor) * alpha),
      );
    }

    return {
      speaking: this.speaking,
      changed: this.speaking !== prevSpeaking,
      isVoiced,
      noiseFloor: this.noiseFloor,
      lastVoicedTimeSec: this.lastVoicedTimeSec,
    };
  }
}
