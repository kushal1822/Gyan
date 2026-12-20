/* global registerProcessor, sampleRate, currentTime */
// Playback AudioWorkletProcessor: 24 kHz PCM16 -> native AudioContext rate
// with 60 ms pre-buffer (+30 ms on underrun), gen-based flush, smooth ducking,
// and started / progress (~50 ms) / done / level reporting.

import { PlaybackQueue } from "./playback-queue.js";

class GyanPlaybackProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._queue = new PlaybackQueue(sampleRate, {
      inputSampleRate: 24_000,
      initialPreBufferMs: 60,
      underrunGrowthMs: 30,
      maxPreBufferMs: 240,
      drainTimeoutMs: 450,
      preBufferTimeoutMs: 120,
      progressIntervalMs: 50,
    });

    this.port.onmessage = (event) => {
      const msg = event.data;
      if (!msg || typeof msg.type !== "string") return;
      switch (msg.type) {
        case "chunk": {
          if (msg.buffer instanceof ArrayBuffer) {
            const pcm = new Int16Array(msg.buffer);
            this._queue.enqueue(msg.gen, msg.seq, pcm);
          }
          break;
        }
        case "flush": {
          if (typeof msg.gen === "number") {
            this._queue.flush(msg.gen);
          }
          break;
        }
        case "duck": {
          if (typeof msg.gain === "number") {
            this._queue.duck(msg.gain, typeof msg.rampMs === "number" ? msg.rampMs : 20);
          }
          break;
        }
        case "reset": {
          this._queue.reset();
          break;
        }
        default:
          break;
      }
    };
  }

  /**
   * @param {Float32Array[][]} _inputs
   * @param {Float32Array[][]} outputs
   * @returns {boolean}
   */
  process(_inputs, outputs) {
    const outChannels = outputs[0];
    if (!outChannels || outChannels.length === 0) {
      return true;
    }
    const primary = outChannels[0];
    const events = this._queue.render(primary, currentTime);

    // Mirror mono output to any additional channels (e.g. stereo destination)
    for (let c = 1; c < outChannels.length; c++) {
      outChannels[c].set(primary);
    }

    for (let i = 0; i < events.length; i++) {
      this.port.postMessage(events[i]);
    }

    return true;
  }
}

registerProcessor("gyan-playback-processor", GyanPlaybackProcessor);
