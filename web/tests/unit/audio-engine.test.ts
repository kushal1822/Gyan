import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { registerTsHook } from "./audio-ts-loader.mjs";

registerTsHook();

const echoMod = await import("../../src/lib/audio/echo");
const engineMod = await import("../../src/lib/audio/engine");

describe("audio/echo: chirp generator and echo classification", () => {
  it("generates a 2-second 24 kHz PCM16 chirp with smooth fade edges and bounded amplitude", () => {
    const pcm = echoMod.generateChirpPcm24k(2.0, 24_000);
    assert.equal(pcm.length, 48_000);
    assert.equal(pcm.byteLength, 96_000);

    // Ends should be smoothly faded near zero
    assert.ok(Math.abs(pcm[0]) < 10);
    assert.ok(Math.abs(pcm[pcm.length - 1]) < 10);

    // Middle should carry substantial chirp energy without clipping
    let peak = 0;
    for (let i = 0; i < pcm.length; i++) {
      const a = Math.abs(pcm[i]);
      if (a > peak) peak = a;
    }
    assert.ok(peak > 5_000 && peak < 25_000, `Unexpected chirp peak Int16=${peak}`);
  });

  it("classifies >= 6 dB mic rise during playback as speakers and < 6 dB as headset", () => {
    const headset = echoMod.classifyEcho(0.003, 0.004);
    assert.equal(headset.mode, "headset");
    assert.ok(headset.echoDb < 6);

    const speakers = echoMod.classifyEcho(0.003, 0.015);
    assert.equal(speakers.mode, "speakers");
    assert.ok(speakers.echoDb >= 6);

    const borderline = echoMod.classifyEcho(0.003, 0.0061);
    assert.equal(borderline.mode, "speakers");
    assert.ok(borderline.echoDb >= 6);

    // Pure digital silence must never classify as speakers
    const silent = echoMod.classifyEcho(0, 0);
    assert.equal(silent.mode, "headset");
  });
});

describe("audio/engine: echoCancellation capability selection and mic constraints", () => {
  it("selects echoCancellation 'all' when getCapabilities lists it, else true", () => {
    assert.equal(
      engineMod.selectEchoCancellation({
        echoCancellation: [true, false, "all", "remote-only"],
      } as unknown as MediaTrackCapabilities),
      "all",
    );
    assert.equal(
      engineMod.selectEchoCancellation({
        echoCancellation: [true, false],
      } as unknown as MediaTrackCapabilities),
      true,
    );
    assert.equal(engineMod.selectEchoCancellation(null), true);
  });

  it("builds mono voice constraints with EC, NS, AGC, and optional exact deviceId", () => {
    const def = engineMod.buildMicConstraints();
    assert.equal(def.video, false);
    assert.deepEqual(def.audio, {
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
      channelCount: 1,
    });

    const specific = engineMod.buildMicConstraints("mic-42");
    assert.deepEqual(specific.audio, {
      echoCancellation: true,
      noiseSuppression: true,
      autoGainControl: true,
      channelCount: 1,
      deviceId: { exact: "mic-42" },
    });

    assert.deepEqual(engineMod.buildEngineStartOptions("  mic-42  ", false), {
      deviceId: "mic-42",
      gated: false,
    });
    assert.deepEqual(engineMod.buildEngineStartOptions("   ", false), {
      gated: false,
    });
    assert.deepEqual(engineMod.buildEngineStartOptions(undefined, true), {
      gated: true,
    });
  });

  it("upgrades mic track to echoCancellation 'all' when capabilities include 'all' and reads settings", async () => {
    const applied: Array<Record<string, unknown>> = [];
    const fakeTrack = {
      getCapabilities: () => ({ echoCancellation: [true, false, "all"] }),
      applyConstraints: async (c: Record<string, unknown>) => {
        applied.push(c);
      },
      getSettings: () => ({
        echoCancellation: "all",
        noiseSuppression: true,
        autoGainControl: true,
        channelCount: 1,
        sampleRate: 48_000,
      }),
      stop: () => {},
    } as unknown as MediaStreamTrack;

    const fakeStream = {
      getAudioTracks: () => [fakeTrack],
      getTracks: () => [fakeTrack],
    } as unknown as MediaStream;

    const fakeMediaDevices = {
      getUserMedia: async () => fakeStream,
    } as unknown as MediaDevices;

    const res = await engineMod.acquireMicTrack(undefined, fakeMediaDevices);
    assert.equal(applied.length, 1);
    assert.equal(applied[0].echoCancellation, "all");
    assert.equal(res.ecSetting, "all");
  });

  it("falls back to the default mic once when a saved deviceId is unplugged or stale", async () => {
    const calls: MediaStreamConstraints[] = [];
    const fakeTrack = {
      getSettings: () => ({ channelCount: 1 }),
      stop: () => {},
    } as unknown as MediaStreamTrack;
    const fakeStream = {
      getAudioTracks: () => [fakeTrack],
      getTracks: () => [fakeTrack],
    } as unknown as MediaStream;
    const fakeMediaDevices = {
      getUserMedia: async (c: MediaStreamConstraints) => {
        calls.push(c);
        const audio = c.audio as MediaTrackConstraints;
        if (audio.deviceId) {
          const err = new Error("no such device");
          err.name = "OverconstrainedError";
          throw err;
        }
        return fakeStream;
      },
    } as unknown as MediaDevices;

    const res = await engineMod.acquireMicTrack("unplugged-usb-mic", fakeMediaDevices);
    assert.equal(calls.length, 2);
    assert.deepEqual((calls[0].audio as MediaTrackConstraints).deviceId, { exact: "unplugged-usb-mic" });
    assert.equal((calls[1].audio as MediaTrackConstraints).deviceId, undefined);
    assert.equal(res.track, fakeTrack);
  });

  it("does not retry when the user denied the microphone", async () => {
    let calls = 0;
    const fakeMediaDevices = {
      getUserMedia: async () => {
        calls += 1;
        const err = new Error("denied");
        err.name = "NotAllowedError";
        throw err;
      },
    } as unknown as MediaDevices;
    await assert.rejects(engineMod.acquireMicTrack("usb-mic", fakeMediaDevices), { name: "NotAllowedError" });
    assert.equal(calls, 1);
  });
});
