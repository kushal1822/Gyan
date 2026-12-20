import crypto from "node:crypto";
import http from "node:http";
import type { Duplex } from "node:stream";
import { expect, test } from "@playwright/test";

const WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";

interface MockWsClient {
  path: string;
  sendJson: (obj: unknown) => void;
  sendBinary: (buf: Buffer) => void;
  close: (code?: number, reason?: string) => void;
}

function encodeWsFrame(opcode: number, payload: Buffer): Buffer {
  let header: Buffer;
  if (payload.length < 126) {
    header = Buffer.alloc(2);
    header[0] = 0x80 | opcode;
    header[1] = payload.length;
  } else if (payload.length < 65536) {
    header = Buffer.alloc(4);
    header[0] = 0x80 | opcode;
    header[1] = 126;
    header.writeUInt16BE(payload.length, 2);
  } else {
    header = Buffer.alloc(10);
    header[0] = 0x80 | opcode;
    header[1] = 127;
    header.writeBigUInt64BE(BigInt(payload.length), 2);
  }
  return Buffer.concat([header, payload]);
}

function makeDownlinkToneChunk(gen: number, seq: number, durationMs = 250): Buffer {
  const nSamples = Math.round((durationMs / 1000) * 24_000);
  const out = Buffer.alloc(8 + nSamples * 2);
  out.writeUInt32LE(gen, 0);
  out.writeUInt32LE(seq, 4);
  for (let i = 0; i < nSamples; i++) {
    const v = Math.round(0.35 * Math.sin((2 * Math.PI * 440 * i) / 24_000) * 32767);
    out.writeInt16LE(v, 8 + i * 2);
  }
  return out;
}

function startMockWsServer(
  onConnection: (
    client: MockWsClient,
    handlers: {
      onJson: (fn: (msg: Record<string, unknown>) => void) => void;
      onBinary: (fn: (buf: Buffer) => void) => void;
    },
  ) => void,
): Promise<{ port: number; close: () => Promise<void> }> {
  return new Promise((resolve) => {
    const sockets = new Set<Duplex>();
    const server = http.createServer((_req, res) => {
      res.writeHead(200, { "Content-Type": "application/json" });
      res.end(JSON.stringify({ status: "ok" }));
    });

    server.on("upgrade", (req, socket: Duplex, head: Buffer) => {
      sockets.add(socket);
      socket.on("close", () => sockets.delete(socket));

      const key = req.headers["sec-websocket-key"];
      if (typeof key !== "string") {
        socket.destroy();
        return;
      }
      const accept = crypto.createHash("sha1").update(key + WS_GUID).digest("base64");
      socket.write(
        "HTTP/1.1 101 Switching Protocols\r\n" +
          "Upgrade: websocket\r\n" +
          "Connection: Upgrade\r\n" +
          `Sec-WebSocket-Accept: ${accept}\r\n\r\n`,
      );

      let jsonCb: ((msg: Record<string, unknown>) => void) | null = null;
      let binCb: ((buf: Buffer) => void) | null = null;

      const client: MockWsClient = {
        path: req.url || "/",
        sendJson(obj) {
          if (!socket.destroyed) {
            socket.write(encodeWsFrame(0x1, Buffer.from(JSON.stringify(obj), "utf8")));
          }
        },
        sendBinary(buf) {
          if (!socket.destroyed) {
            socket.write(encodeWsFrame(0x2, buf));
          }
        },
        close(code = 1000, reason = "") {
          if (!socket.destroyed) {
            const reasonBuf = Buffer.from(reason, "utf8");
            const payload = Buffer.alloc(2 + reasonBuf.length);
            payload.writeUInt16BE(code, 0);
            reasonBuf.copy(payload, 2);
            socket.write(encodeWsFrame(0x8, payload));
            socket.end();
          }
        },
      };

      onConnection(client, {
        onJson: (fn) => {
          jsonCb = fn;
        },
        onBinary: (fn) => {
          binCb = fn;
        },
      });

      let recvBuf: Buffer = head.length > 0 ? Buffer.from(head) : Buffer.alloc(0);

      const processBuffer = () => {
        while (recvBuf.length >= 2) {
          const b0 = recvBuf[0];
          const b1 = recvBuf[1];
          const opcode = b0 & 0x0f;
          const masked = (b1 & 0x80) !== 0;
          let payloadLen = b1 & 0x7f;
          let offset = 2;

          if (payloadLen === 126) {
            if (recvBuf.length < 4) return;
            payloadLen = recvBuf.readUInt16BE(2);
            offset = 4;
          } else if (payloadLen === 127) {
            if (recvBuf.length < 10) return;
            payloadLen = Number(recvBuf.readBigUInt64BE(2));
            offset = 10;
          }

          const maskLen = masked ? 4 : 0;
          const totalLen = offset + maskLen + payloadLen;
          if (recvBuf.length < totalLen) return;

          const payload = Buffer.alloc(payloadLen);
          if (masked) {
            const mask = recvBuf.subarray(offset, offset + 4);
            const raw = recvBuf.subarray(offset + 4, totalLen);
            for (let i = 0; i < payloadLen; i++) {
              payload[i] = raw[i] ^ mask[i & 3];
            }
          } else {
            recvBuf.copy(payload, 0, offset, totalLen);
          }

          recvBuf = Buffer.from(recvBuf.subarray(totalLen));

          if (opcode === 0x1) {
            try {
              const parsed = JSON.parse(payload.toString("utf8")) as Record<string, unknown>;
              jsonCb?.(parsed);
            } catch {}
          } else if (opcode === 0x2) {
            binCb?.(payload);
          } else if (opcode === 0x8) {
            socket.end();
            return;
          } else if (opcode === 0x9) {
            socket.write(encodeWsFrame(0xa, payload));
          }
        }
      };

      socket.on("data", (chunk: Buffer) => {
        recvBuf = Buffer.concat([recvBuf, chunk]);
        processBuffer();
      });
      processBuffer();
    });

    server.listen(0, "127.0.0.1", () => {
      const addr = server.address();
      const port = typeof addr === "object" && addr ? addr.port : 0;
      resolve({
        port,
        close: () =>
          new Promise((done) => {
            for (const s of sockets) s.destroy();
            server.close(() => done());
          }),
      });
    });
  });
}

test.describe("Real Edge AudioWorklets + /dev/voice + useInterview (zero-provider local mock WS)", () => {
  test("verifies capture worklet 1024-byte non-zero PCM, playback worklet played_ms > 0, and runEchoTest in real Edge", async ({
    page,
  }) => {
    const frameSizes: number[] = [];
    let maxAbsSample = 0;
    let captionSent = false;

    const mock = await startMockWsServer((client, handlers) => {
      handlers.onBinary((buf) => {
        frameSizes.push(buf.byteLength);
        const samples = new Int16Array(buf.buffer, buf.byteOffset, Math.floor(buf.byteLength / 2));
        for (let i = 0; i < samples.length; i++) {
          const a = Math.abs(samples[i]);
          if (a > maxAbsSample) maxAbsSample = a;
        }
        if (!captionSent && frameSizes.length >= 25) {
          captionSent = true;
          client.sendJson({
            t: "caption",
            role: "candidate",
            seq: 1,
            text: "Mock transcript from real Edge capture worklet",
            final: true,
            latency_ms: 42,
          });
        }
      });

      handlers.onJson((msg) => {
        if (msg.t === "say") {
          // Stream 3 x 250 ms = 750 ms of 24 kHz PCM16 tone
          client.sendBinary(makeDownlinkToneChunk(1, 0, 250));
          client.sendBinary(makeDownlinkToneChunk(1, 1, 250));
          client.sendBinary(makeDownlinkToneChunk(1, 2, 250));
          client.sendJson({
            t: "say_done",
            gen: 1,
            chunks: 3,
            audio_ms: 750,
            first_audio_ms: 5,
            total_ms: 15,
          });
        }
      });
    });

    try {
      const pageErrors: string[] = [];
      page.on("pageerror", (e) => pageErrors.push(e.message));

      await page.goto(`/dev/voice?api=${encodeURIComponent(`http://127.0.0.1:${mock.port}`)}`);

      // Run preflight echo test first in real Edge
      await page.getByTestId("echo-test-btn").click();
      await expect(page.getByTestId("echo-result")).toBeVisible({ timeout: 10_000 });
      await expect(page.getByTestId("echo-result")).toContainText(/mode=(headset|speakers)/);

      // Start duplex capture + playback
      await page.getByTestId("start-btn").click();
      await expect(page.getByTestId("status")).toHaveText("connected");

      // Wait for captions triggered by 25+ real 1024-byte frames
      await expect(page.getByTestId("caption-item").first()).toContainText(
        "Mock transcript from real Edge capture worklet",
      );

      // Every single uplink frame from capture-processor.js must be EXACTLY 1,024 bytes
      expect(frameSizes.length).toBeGreaterThanOrEqual(25);
      for (const sz of frameSizes) {
        expect(sz).toBe(1024);
      }
      // Fake WAV audio file (with spaces in Windows path!) must produce real non-zero speech samples
      expect(maxAbsSample).toBeGreaterThan(500);

      // Trigger say -> 750 ms 24 kHz TTS playback
      await page.getByTestId("say-btn").click();
      await expect
        .poll(async () => Number(await page.getByTestId("played-ms").textContent()), {
          timeout: 10_000,
        })
        .toBeGreaterThan(500);

      // Single-clock ear-to-ear latency should have been measured
      await expect(page.getByTestId("ear-to-ear-ms")).not.toHaveText("—");

      await page.getByTestId("stop-btn").click();
      await expect(page.getByTestId("status")).toHaveText("closed");
      expect(pageErrors).toEqual([]);
    } finally {
      await mock.close();
    }
  });

  test("verifies useInterview hook end-to-end in real Edge (auth, Spacebar Done/Interrupt, client_metrics, ended)", async ({
    page,
  }) => {
    const receivedJson: Array<Record<string, unknown>> = [];
    let binaryCount = 0;

    const mock = await startMockWsServer((client, handlers) => {
      handlers.onBinary((buf) => {
        expect(buf.byteLength).toBe(1024);
        binaryCount++;
      });

      handlers.onJson((msg) => {
        receivedJson.push(msg);
        if (msg.t === "auth") {
          client.sendJson({ t: "ready", session_id: "demo-1", epoch: 1, resumed: false });
          client.sendJson({
            t: "state",
            state: "listening",
            clock_s: 2,
            limit_s: 300,
            topic: { index: 1, total: 3, name: "Kafka pipeline" },
          });
        } else if (msg.t === "done_speaking") {
          client.sendJson({
            t: "state",
            state: "speaking",
            clock_s: 5,
            limit_s: 300,
            topic: { index: 1, total: 3, name: "Kafka pipeline" },
          });
          client.sendJson({
            t: "caption",
            role: "interviewer",
            seq: 2,
            text: "How did you handle consumer lag spikes?",
            final: false,
          });
          // Send 1.2 s of 24 kHz audio so Spacebar can interrupt mid-playback
          for (let s = 0; s < 5; s++) {
            client.sendBinary(makeDownlinkToneChunk(2, s, 250));
          }
        } else if (msg.t === "interrupt") {
          client.sendJson({ t: "flush", gen: Number(msg.gen ?? 2) });
          client.sendJson({
            t: "state",
            state: "listening",
            clock_s: 7,
            limit_s: 300,
            topic: { index: 1, total: 3, name: "Kafka pipeline" },
          });
        } else if (msg.t === "end") {
          client.sendJson({
            t: "ended",
            reason: "candidate_ended",
            report_path: "/s/demo-1/report",
          });
        }
      });
    });

    try {
      const pageErrors: string[] = [];
      page.on("pageerror", (e) => pageErrors.push(e.message));

      const url =
        `/dev/interview?api=${encodeURIComponent(`http://127.0.0.1:${mock.port}`)}` +
        `&sessionId=demo-1&ownerKey=test-owner-key&echoMode=headset`;
      await page.goto(url);
      await page.getByTestId("start-btn").click();
      await expect(page.getByTestId("status")).toHaveText("live");
      await expect(page.getByTestId("server-state")).toHaveText("listening");

      // Wait for real mic speech frames from long_answer.wav (~1 s so VAD stamps t0)
      await expect.poll(() => binaryCount, { timeout: 10_000 }).toBeGreaterThan(30);

      // Blur button focus and press Space while listening -> triggers done_speaking!
      await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
      await page.keyboard.press("Space");

      await expect(page.getByTestId("caption-interviewer").first()).toContainText(
        "consumer lag spikes",
      );
      await expect(page.getByTestId("ai-speaking")).toHaveText("true", { timeout: 10_000 });

      // Press Space while AI is speaking -> triggers interrupt!
      await page.keyboard.press("Space");
      await expect(page.getByTestId("ai-speaking")).toHaveText("false", { timeout: 5_000 });

      // Verify first frame was auth, plus playback started, client_metrics, done_speaking, and interrupt
      expect(receivedJson[0]).toEqual({
        t: "auth",
        owner_key: "test-owner-key",
        mode: "start",
        echo_mode: "headset",
      });
      expect(receivedJson.some((m) => m.t === "done_speaking")).toBe(true);
      expect(receivedJson.some((m) => m.t === "playback" && m.event === "started")).toBe(true);
      expect(
        receivedJson.some(
          (m) => m.t === "client_metrics" && typeof m.ear_to_ear_ms === "number",
        ),
      ).toBe(true);
      expect(receivedJson.some((m) => m.t === "interrupt" && m.gen === 2)).toBe(true);

      // End cleanly
      await page.getByTestId("end-btn").click();
      await expect(page.getByTestId("status")).toHaveText("ended");
      await expect(page.getByTestId("report-path")).toHaveText("/s/demo-1/report");
      expect(pageErrors).toEqual([]);
    } finally {
      await mock.close();
    }
  });
});
