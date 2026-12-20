import fs from "node:fs";
import http from "node:http";
import path from "node:path";
import { expect, test } from "@playwright/test";

const WORKLETS_DIR = path.resolve(__dirname, "..", "..", "public", "worklets");

function startWorkletStaticServer(): Promise<{ url: string; close: () => Promise<void> }> {
  return new Promise((resolve) => {
    const server = http.createServer((req, res) => {
      const reqUrl = (req.url || "/").split("?")[0];
      if (reqUrl === "/") {
        res.writeHead(200, { "Content-Type": "text/html; charset=utf-8" });
        res.end("<!doctype html><html><body><button id='go'>Go</button></body></html>");
        return;
      }
      if (reqUrl.startsWith("/worklets/")) {
        const name = path.basename(reqUrl);
        const filePath = path.join(WORKLETS_DIR, name);
        if (fs.existsSync(filePath)) {
          res.writeHead(200, {
            "Content-Type": "application/javascript; charset=utf-8",
            "Cache-Control": "no-store",
          });
          res.end(fs.readFileSync(filePath));
          return;
        }
      }
      res.writeHead(404);
      res.end("Not found");
    });

    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      const port = typeof addr === "object" && addr ? addr.port : 0;
      resolve({
        url: `http://127.0.0.1:${port}`,
        close: () => new Promise((done) => server.close(() => done())),
      });
    });
  });
}

test.describe("Real Edge AudioWorklets (capture-processor.js + playback-processor.js)", () => {
  test("runs real capture/playback worklets with long_answer.wav, exact 1024-byte frames, gating, flush, and single-clock timing", async ({
    page,
  }) => {
    const srv = await startWorkletStaticServer();
    try {
      const pageErrors: string[] = [];
      page.on("pageerror", (e) => pageErrors.push(e.message));

      await page.goto(srv.url);
      await page.click("#go"); // genuine user gesture

      const result = await page.evaluate(async () => {
        const ctx = new AudioContext();
        await Promise.all([
          ctx.audioWorklet.addModule("/worklets/capture-processor.js"),
          ctx.audioWorklet.addModule("/worklets/playback-processor.js"),
        ]);
        if (ctx.state === "suspended") await ctx.resume();

        const stream = await navigator.mediaDevices.getUserMedia({
          audio: {
            echoCancellation: true,
            noiseSuppression: true,
            autoGainControl: true,
            channelCount: 1,
          },
          video: false,
        });
        const track = stream.getAudioTracks()[0];
        const caps = typeof track.getCapabilities === "function" ? track.getCapabilities() : null;
        const ecCaps = caps ? (caps as Record<string, unknown>).echoCancellation : null;
        if (Array.isArray(ecCaps) && ecCaps.includes("all")) {
          await track
            .applyConstraints({
              echoCancellation: "all" as unknown as boolean,
              noiseSuppression: true,
              autoGainControl: true,
              channelCount: 1,
            })
            .catch(() => {});
        }
        const settings = track.getSettings();

        const source = ctx.createMediaStreamSource(stream);
        const captureNode = new AudioWorkletNode(ctx, "gyan-capture-processor", {
          numberOfInputs: 1,
          numberOfOutputs: 1,
          outputChannelCount: [1],
        });
        const zeroGain = ctx.createGain();
        zeroGain.gain.value = 0;
        source.connect(captureNode);
        captureNode.connect(zeroGain);
        zeroGain.connect(ctx.destination);

        const playbackNode = new AudioWorkletNode(ctx, "gyan-playback-processor", {
          numberOfInputs: 0,
          numberOfOutputs: 1,
          outputChannelCount: [1],
        });
        playbackNode.connect(ctx.destination);

        const frameSizes: number[] = [];
        const vadEvents: Array<{ speaking: boolean; lastVoicedAudioTime: number | null }> = [];
        let maxUngatedSample = 0;
        let maxGatedSample = 0;
        let gatedFrames = 0;
        let isCheckingGated = false;
        let lastVoicedT0: number | null = null;

        captureNode.port.onmessage = (ev: MessageEvent) => {
          const m = ev.data as Record<string, unknown>;
          if (m.type === "frame" && m.buffer instanceof ArrayBuffer) {
            frameSizes.push(m.buffer.byteLength);
            const pcm = new Int16Array(m.buffer);
            let peak = 0;
            for (let i = 0; i < pcm.length; i++) {
              const a = Math.abs(pcm[i]);
              if (a > peak) peak = a;
            }
            if (isCheckingGated) {
              gatedFrames++;
              if (peak > maxGatedSample) maxGatedSample = peak;
            } else {
              if (peak > maxUngatedSample) maxUngatedSample = peak;
              if (typeof m.lastVoicedAudioTime === "number") {
                lastVoicedT0 = m.lastVoicedAudioTime;
              }
            }
          } else if (m.type === "vad") {
            vadEvents.push({
              speaking: Boolean(m.speaking),
              lastVoicedAudioTime:
                typeof m.lastVoicedAudioTime === "number" ? m.lastVoicedAudioTime : null,
            });
          }
        };

        const playbackEvents: Array<Record<string, unknown>> = [];
        playbackNode.port.onmessage = (ev: MessageEvent) => {
          playbackEvents.push(ev.data as Record<string, unknown>);
        };

        const wait = (ms: number) => new Promise((r) => setTimeout(r, ms));

        // 1. Capture ~1.2 s of real speech from long_answer.wav (0.5 s lead silence + 0.7 s speech)
        await wait(1_300);

        // 2. Test speakers-mode gating: zero-filled 1024-byte frames while keeping cadence
        captureNode.port.postMessage({ type: "setGated", gated: true });
        await wait(80); // let any in-flight ungated frame drain
        isCheckingGated = true;
        await wait(350);
        isCheckingGated = false;
        captureNode.port.postMessage({ type: "setGated", gated: false });

        // 3. Test playback-processor:
        //    - gen 1 (400 ms) flushed immediately -> dropped (never reaches done)
        //    - gen 2 pre-flushed before arrival -> never starts
        //    - gen 3 (600 ms 24 kHz tone) -> plays cleanly to done
        const makeTone = (ms: number) => {
          const n = Math.round((ms / 1000) * 24_000);
          const out = new Int16Array(n);
          for (let i = 0; i < n; i++) {
            out[i] = Math.round(0.35 * Math.sin((2 * Math.PI * 660 * i) / 24_000) * 32767);
          }
          return out.buffer;
        };
        const gen1Buf = makeTone(400);
        playbackNode.port.postMessage({ type: "chunk", gen: 1, seq: 0, buffer: gen1Buf }, [gen1Buf]);
        playbackNode.port.postMessage({ type: "flush", gen: 2 });

        // Late chunk for flushed gen 2 must never start
        const gen2Late = makeTone(200);
        playbackNode.port.postMessage({ type: "chunk", gen: 2, seq: 0, buffer: gen2Late }, [gen2Late]);

        const g3a = makeTone(300);
        const g3b = makeTone(300);
        playbackNode.port.postMessage({ type: "chunk", gen: 3, seq: 0, buffer: g3a }, [g3a]);
        playbackNode.port.postMessage({ type: "chunk", gen: 3, seq: 1, buffer: g3b }, [g3b]);

        // Wait for 600 ms playback + 450 ms drain timeout
        await wait(1_350);

        const doneGen1 = playbackEvents.find((e) => e.type === "done" && e.gen === 1);
        const startedGen2 = playbackEvents.find((e) => e.type === "started" && e.gen === 2);
        const startedGen3 = playbackEvents.find((e) => e.type === "started" && e.gen === 3);
        const doneGen3 = playbackEvents.find((e) => e.type === "done" && e.gen === 3);
        const progressCount = playbackEvents.filter((e) => e.type === "progress" && e.gen === 3).length;

        const earToEarMs =
          lastVoicedT0 !== null && typeof startedGen3?.audioTime === "number"
            ? Math.round((startedGen3.audioTime + (ctx.outputLatency || 0) - lastVoicedT0) * 1000)
            : null;

        // Clean teardown
        for (const t of stream.getTracks()) t.stop();
        captureNode.disconnect();
        playbackNode.disconnect();
        source.disconnect();
        zeroGain.disconnect();
        await ctx.close();

        return {
          sampleRate: ctx.sampleRate,
          ecSetting: (settings as Record<string, unknown>).echoCancellation ?? null,
          frameCount: frameSizes.length,
          allFrames1024: frameSizes.length > 0 && frameSizes.every((s) => s === 1024),
          maxUngatedSample,
          gatedFrames,
          maxGatedSample,
          vadSawSpeaking: vadEvents.some((v) => v.speaking),
          lastVoicedT0,
          doneGen1: Boolean(doneGen1),
          startedGen2: Boolean(startedGen2),
          startedGen3AudioTime: startedGen3?.audioTime ?? null,
          doneGen3PlayedMs: doneGen3?.played_ms ?? null,
          progressCount,
          earToEarMs,
        };
      });

      expect(pageErrors).toEqual([]);
      expect(result.sampleRate).toBeGreaterThanOrEqual(16_000);
      expect(result.frameCount).toBeGreaterThan(40);
      expect(result.allFrames1024).toBe(true);
      expect(result.maxUngatedSample).toBeGreaterThan(2_000);
      expect(result.gatedFrames).toBeGreaterThanOrEqual(8);
      expect(result.maxGatedSample).toBe(0);
      expect(result.vadSawSpeaking).toBe(true);
      expect(result.lastVoicedT0).not.toBeNull();
      expect(result.doneGen1).toBe(false);
      expect(result.startedGen2).toBe(false);
      expect(result.startedGen3AudioTime).not.toBeNull();
      expect(Number(result.doneGen3PlayedMs)).toBeGreaterThan(550);
      expect(result.progressCount).toBeGreaterThanOrEqual(8);
      expect(result.earToEarMs).not.toBeNull();
    } finally {
      await srv.close();
    }
  });
});
