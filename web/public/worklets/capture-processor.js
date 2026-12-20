/* global registerProcessor, sampleRate, currentTime */
// Capture AudioWorkletProcessor: native AudioContext rate -> 16 kHz mono ->
// exact 512-sample (1,024-byte) Int16 frames transferred to main thread,
// adaptive energy VAD edges + RMS level, speakers-mode gating (zero-filled
// cadence preserved), and exact AudioContext last-voiced-sample stamping.

import {
  downmixToMono,
  StreamingResampler,
  FrameFramer,
  floatToInt16,
  computeRms,
  rmsToLevel,
  EnergyVad,
} from "./dsp.js";

const UPLINK_SAMPLE_RATE = 16_000;
const UPLINK_FRAME_SAMPLES = 512;

class GyanCaptureProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this._resampler = new StreamingResampler(sampleRate, UPLINK_SAMPLE_RATE);
    this._framer = new FrameFramer(UPLINK_FRAME_SAMPLES);
    this._vad = new EnergyVad();
    this._gated = false;
    /** @type {number | null} */
    this._lastVoicedAudioTime = null;
    this._monoScratch = new Float32Array(128);
    this._silenceBlock = new Float32Array(128);

    this.port.onmessage = (event) => {
      const msg = event.data;
      if (!msg || typeof msg.type !== "string") return;
      switch (msg.type) {
        case "setGated": {
          const nextGated = Boolean(msg.gated);
          if (nextGated && !this._gated) {
            if (this._vad.forceSilence()) {
              this.port.postMessage({
                type: "vad",
                speaking: false,
                audioTime: currentTime,
                lastVoicedAudioTime: this._lastVoicedAudioTime,
              });
            }
          }
          this._gated = nextGated;
          break;
        }
        case "setVadBoost": {
          if (typeof msg.boost === "number") {
            this._vad.setThresholdBoost(msg.boost);
          }
          break;
        }
        case "reset": {
          this._resampler.reset();
          this._framer.reset();
          this._vad.reset();
          this._lastVoicedAudioTime = null;
          break;
        }
        default:
          break;
      }
    };
  }

  /**
   * @param {Float32Array[][]} inputs
   * @param {Float32Array[][]} outputs
   * @returns {boolean}
   */
  process(inputs, outputs) {
    // Keep any connected dummy output silent to guarantee zero mic loopback.
    const outChannels = outputs[0];
    if (outChannels) {
      for (let c = 0; c < outChannels.length; c++) {
        outChannels[c].fill(0);
      }
    }

    const inChannels = inputs[0];
    let mono;
    let blockLen;
    if (!inChannels || inChannels.length === 0 || inChannels[0].length === 0) {
      mono = this._silenceBlock;
      blockLen = this._silenceBlock.length;
    } else {
      blockLen = inChannels[0].length;
      if (this._monoScratch.length !== blockLen) {
        this._monoScratch = new Float32Array(blockLen);
      }
      mono = downmixToMono(inChannels, this._monoScratch);
    }

    const resampled = this._resampler.push(mono);
    const frames = this._framer.push(resampled);
    if (frames.length === 0) {
      return true;
    }

    const quantumEndTime = currentTime + blockLen / sampleRate;
    const remainderSec = this._framer.bufferedSamples / UPLINK_SAMPLE_RATE;

    for (let i = 0; i < frames.length; i++) {
      const floatFrame = frames[i];
      // Exact AudioContext timestamp of the last sample in this 512-sample frame
      const framesAfter = frames.length - 1 - i;
      const frameEndAudioTime = Math.max(
        0,
        quantumEndTime -
          this._resampler.delaySeconds -
          remainderSec -
          (framesAfter * UPLINK_FRAME_SAMPLES) / UPLINK_SAMPLE_RATE,
      );

      let pcm;
      let rms = 0;
      let level = 0;
      let voiced = false;

      if (this._gated) {
        // Speakers mode while AI speaks: send exact 1,024-byte zero-filled frame
        pcm = new Int16Array(UPLINK_FRAME_SAMPLES);
      } else {
        rms = computeRms(floatFrame);
        level = rmsToLevel(rms);
        const vadRes = this._vad.processFrame(rms, frameEndAudioTime);
        voiced = vadRes.isVoiced;
        if (vadRes.lastVoicedTimeSec !== null) {
          this._lastVoicedAudioTime = vadRes.lastVoicedTimeSec;
        }
        if (vadRes.changed) {
          this.port.postMessage({
            type: "vad",
            speaking: vadRes.speaking,
            audioTime: frameEndAudioTime,
            lastVoicedAudioTime: this._lastVoicedAudioTime,
          });
        }
        pcm = floatToInt16(floatFrame);
      }

      this.port.postMessage(
        {
          type: "frame",
          buffer: pcm.buffer,
          level,
          rms,
          voiced,
          audioTime: frameEndAudioTime,
          lastVoicedAudioTime: this._lastVoicedAudioTime,
        },
        [pcm.buffer],
      );
    }

    return true;
  }
}

registerProcessor("gyan-capture-processor", GyanCaptureProcessor);
