import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { registerTsHook } from "./audio-ts-loader.mjs";

registerTsHook();

const proto = await import("../../src/lib/protocol");
const connMod = await import("../../src/lib/interview/connection");

function buildDownlinkBinary(gen: number, seq: number, samples: Int16Array): ArrayBuffer {
  const buf = new ArrayBuffer(proto.DOWNLINK_HEADER_BYTES + samples.byteLength);
  const view = new DataView(buf);
  view.setUint32(0, gen, true);
  view.setUint32(4, seq, true);
  new Int16Array(buf, proto.DOWNLINK_HEADER_BYTES).set(samples);
  return buf;
}

function makeUplinkFrame(marker: number): ArrayBuffer {
  const pcm = new Int16Array(proto.UPLINK_FRAME_SAMPLES);
  pcm[0] = marker;
  return pcm.buffer;
}

class FakeWebSocket {
  static OPEN = 1;
  url: string;
  binaryType = "blob";
  readyState = 0; // CONNECTING
  bufferedAmount = 0;
  sent: Array<string | ArrayBuffer> = [];
  closedWith: { code?: number; reason?: string } | null = null;
  onopen: ((ev: unknown) => void) | null = null;
  onmessage: ((ev: { data: unknown }) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  onclose: ((ev: { code: number; reason?: string }) => void) | null = null;

  constructor(url: string) {
    this.url = url;
  }

  send(data: string | ArrayBuffer): void {
    this.sent.push(data);
  }

  close(code?: number, reason?: string): void {
    this.closedWith = { code, reason };
    this.readyState = 3;
  }

  simulateOpen(): void {
    this.readyState = 1;
    this.onopen?.({});
  }

  simulateJson(msg: unknown): void {
    this.onmessage?.({ data: JSON.stringify(msg) });
  }

  simulateBinary(buf: ArrayBuffer): void {
    this.onmessage?.({ data: buf });
  }

  simulateClose(code: number, reason = ""): void {
    this.readyState = 3;
    this.onclose?.({ code, reason });
  }
}

class FakeTimers {
  nowMs = 1000;
  private nextId = 1;
  tasks = new Map<number, { fn: () => void; atMs: number; delayMs: number }>();

  setTimer = (fn: () => void, ms: number): ReturnType<typeof setTimeout> => {
    const id = this.nextId++;
    this.tasks.set(id, { fn, atMs: this.nowMs + ms, delayMs: ms });
    return id as unknown as ReturnType<typeof setTimeout>;
  };

  clearTimer = (id: ReturnType<typeof setTimeout>): void => {
    this.tasks.delete(id as unknown as number);
  };

  advance(ms: number): void {
    const target = this.nowMs + ms;
    while (true) {
      let earliestId: number | null = null;
      let earliestAt = Infinity;
      for (const [id, task] of this.tasks) {
        if (task.atMs <= target && task.atMs < earliestAt) {
          earliestAt = task.atMs;
          earliestId = id;
        }
      }
      if (earliestId === null) break;
      const task = this.tasks.get(earliestId)!;
      this.tasks.delete(earliestId);
      this.nowMs = task.atMs;
      task.fn();
    }
    this.nowMs = target;
  }
}

describe("protocol codec: downlink header, wsBaseFromApi, JSON decoder", () => {
  it("parses little-endian u32 [gen][seq] header and Int16 PCM payload", () => {
    const payload = new Int16Array([100, -200, 32767, -32768]);
    const buf = buildDownlinkBinary(7, 42, payload);
    const parsed = proto.parseDownlinkHeader(buf);
    assert.equal(parsed.gen, 7);
    assert.equal(parsed.seq, 42);
    assert.deepEqual(Array.from(parsed.pcm), [100, -200, 32767, -32768]);
  });

  it("converts http/https API base to ws/wss without trailing slash", () => {
    assert.equal(proto.wsBaseFromApi("http://127.0.0.1:8000/"), "ws://127.0.0.1:8000");
    assert.equal(proto.wsBaseFromApi("https://gyan.onrender.com/"), "wss://gyan.onrender.com");
  });

  it("validates and decodes server JSON frames safely", () => {
    assert.deepEqual(connMod.decodeServerMessage('{"t":"flush","gen":3}'), { t: "flush", gen: 3 });
    assert.equal(connMod.decodeServerMessage("not-json"), null);
    assert.equal(connMod.decodeServerMessage("{}"), null);
  });
});

describe("InterviewConnection: auth, buffering, backpressure, downlink, gating, metrics, reconnect", () => {
  it("connects to /ws/interview/{id}, sends auth as first frame, buffers pre-socket frames and drains on ready", () => {
    const sockets: FakeWebSocket[] = [];
    const timers = new FakeTimers();
    const conn = new connMod.InterviewConnection(
      {
        sessionId: "sess-123",
        apiUrl: "https://api.example.com/",
        ownerKey: "owner-abc",
        echoMode: "headset",
      },
      {},
      {
        createWebSocket: (url) => {
          const ws = new FakeWebSocket(url);
          sockets.push(ws);
          return ws;
        },
        now: () => timers.nowMs,
        setTimer: timers.setTimer,
        clearTimer: timers.clearTimer,
        maxPreSocketFrames: 4,
      },
    );

    conn.connect("start");
    assert.equal(sockets.length, 1);
    const ws = sockets[0];
    assert.equal(ws.url, "wss://api.example.com/ws/interview/sess-123");
    assert.equal(ws.binaryType, "arraybuffer");

    // Push 5 frames before socket is ready (cap = 4): frame 1 (silence), 2 (speech), 3 (silence), 4 (speech), 5 (speech)
    // Oldest silence (frame 1) must be dropped while keeping FIFO order [2, 3, 4, 5]!
    conn.sendAudioFrame(makeUplinkFrame(1), false, null);
    conn.sendAudioFrame(makeUplinkFrame(2), true, 0.1);
    conn.sendAudioFrame(makeUplinkFrame(3), false, null);
    conn.sendAudioFrame(makeUplinkFrame(4), true, 0.2);
    conn.sendAudioFrame(makeUplinkFrame(5), true, 0.3);

    ws.simulateOpen();
    // First sent frame MUST be auth JSON
    assert.equal(ws.sent.length, 1);
    assert.deepEqual(JSON.parse(ws.sent[0] as string), {
      t: "auth",
      owner_key: "owner-abc",
      mode: "start",
      echo_mode: "headset",
    });

    ws.simulateJson({ t: "ready", session_id: "sess-123", epoch: 1, resumed: false });
    assert.equal(conn.getSnapshot().status, "live");

    // Next 4 sent frames are the buffered 1024-byte frames in strict order [2, 3, 4, 5]
    assert.equal(ws.sent.length, 5);
    const markers = ws.sent.slice(1).map((b) => {
      assert.ok(b instanceof ArrayBuffer);
      assert.equal(b.byteLength, 1024);
      return new Int16Array(b)[0];
    });
    assert.deepEqual(markers, [2, 3, 4, 5]);
    conn.close();
  });

  it("enforces bufferedAmount cap by dropping oldest silence without reordering", () => {
    const sockets: FakeWebSocket[] = [];
    const conn = new connMod.InterviewConnection(
      {
        sessionId: "s1",
        apiUrl: "http://127.0.0.1:8000",
        ownerKey: "k1",
        echoMode: "headset",
      },
      {},
      {
        createWebSocket: (url) => {
          const ws = new FakeWebSocket(url);
          sockets.push(ws);
          return ws;
        },
        maxPreSocketFrames: 4,
        maxBufferedAmount: 4_096,
      },
    );

    conn.connect("start");
    const ws = sockets[0];
    ws.simulateOpen();
    ws.simulateJson({ t: "ready", session_id: "s1", epoch: 1, resumed: false });
    ws.sent = [];

    // Simulate TCP backpressure above cap
    ws.bufferedAmount = 8_192;
    conn.sendAudioFrame(makeUplinkFrame(10), true, 1.0);
    conn.sendAudioFrame(makeUplinkFrame(11), false, null);
    conn.sendAudioFrame(makeUplinkFrame(12), true, 1.1);
    conn.sendAudioFrame(makeUplinkFrame(13), false, null);
    conn.sendAudioFrame(makeUplinkFrame(14), true, 1.2);
    assert.equal(ws.sent.length, 0, "Should not send while bufferedAmount >= cap");

    // Backpressure clears: next frame triggers drain in strict ascending order, oldest silence (11) dropped
    ws.bufferedAmount = 0;
    conn.sendAudioFrame(makeUplinkFrame(15), true, 1.3);
    const markers = ws.sent
      .filter((x): x is ArrayBuffer => x instanceof ArrayBuffer)
      .map((b) => new Int16Array(b)[0]);
    assert.deepEqual(markers, [10, 12, 14, 15]);
    conn.close();
  });

  it("routes downlink audio, drops flushed gens, gates mic in speakers mode, and reports single-clock ear_to_ear_ms", () => {
    const sockets: FakeWebSocket[] = [];
    const receivedAudio: Array<{ gen: number; seq: number; len: number }> = [];
    const flushed: number[] = [];
    const gatedEvents: boolean[] = [];

    const conn = new connMod.InterviewConnection(
      {
        sessionId: "s2",
        apiUrl: "http://127.0.0.1:8000",
        ownerKey: "k2",
        echoMode: "speakers",
      },
      {
        onAudioChunk: (gen, seq, pcm) =>
          receivedAudio.push({ gen, seq, len: pcm.byteLength / 2 }),
        onFlush: (gen) => flushed.push(gen),
        onSetMicGated: (gated) => gatedEvents.push(gated),
        getOutputLatencySec: () => 0.04, // 40 ms DAC output latency
      },
      {
        createWebSocket: (url) => {
          const ws = new FakeWebSocket(url);
          sockets.push(ws);
          return ws;
        },
      },
    );

    conn.connect("start");
    const ws = sockets[0];
    ws.simulateOpen();
    ws.simulateJson({ t: "ready", session_id: "s2", epoch: 1, resumed: false });

    // Candidate spoke; last voiced sample stamped at AudioContext t0 = 5.000 s
    conn.sendAudioFrame(makeUplinkFrame(1), true, 5.0);

    // Server sends interviewer caption (seq 2) + binary audio for gen 2
    ws.simulateJson({
      t: "caption",
      role: "interviewer",
      seq: 2,
      text: "Tell me more.",
      final: false,
    });
    ws.simulateBinary(buildDownlinkBinary(2, 0, new Int16Array([1000, 2000, 3000])));

    assert.equal(receivedAudio.length, 1);
    assert.deepEqual(receivedAudio[0], { gen: 2, seq: 0, len: 3 });
    assert.equal(gatedEvents[gatedEvents.length - 1], true, "Speakers mode must gate mic during playback");

    // Worklet reports playback started at t1 = 6.100 s -> ear_to_ear = (6.100 + 0.040 - 5.000) * 1000 = 1140 ms
    conn.handlePlaybackStarted(2, 10, 6.1);

    const jsonSent = ws.sent
      .filter((m): m is string => typeof m === "string")
      .map((s) => JSON.parse(s) as Record<string, unknown>);

    const playbackStartMsg = jsonSent.find((m) => m.t === "playback" && m.event === "started");
    assert.deepEqual(playbackStartMsg, { t: "playback", gen: 2, event: "started", played_ms: 10 });

    const clientMetricMsg = jsonSent.find((m) => m.t === "client_metrics");
    assert.deepEqual(clientMetricMsg, {
      t: "client_metrics",
      seq: 2,
      ear_to_ear_ms: 1140,
      stop_ms: null,
    });

    // Server sends flush(2) -> playback flushed, mic ungated, late gen-2 chunks dropped
    ws.simulateJson({ t: "flush", gen: 2 });
    assert.deepEqual(flushed, [2]);
    assert.equal(gatedEvents[gatedEvents.length - 1], false, "Mic ungates after flush");

    ws.simulateBinary(buildDownlinkBinary(2, 1, new Int16Array([4000, 5000])));
    assert.equal(receivedAudio.length, 1, "Flushed gen 2 chunk must be dropped");

    // Server sends turn_metrics for seq 2 -> merges with recorded ear_to_ear_ms
    ws.simulateJson({
      t: "turn_metrics",
      seq: 2,
      spans: { server_total_ms: 820, provider: "evon" },
    });
    const snap = conn.getSnapshot();
    assert.equal(snap.metrics.length, 1);
    assert.equal(snap.metrics[0].seq, 2);
    assert.equal(snap.metrics[0].ear_to_ear_ms, 1140);
    assert.equal(snap.metrics[0].spans.server_total_ms, 820);
    conn.close();
  });

  it("reconnects on abnormal close with backoff 0.5/1/2/4 s then enters error until manual resume", () => {
    const sockets: FakeWebSocket[] = [];
    const timers = new FakeTimers();
    const conn = new connMod.InterviewConnection(
      {
        sessionId: "s3",
        apiUrl: "http://127.0.0.1:8000",
        ownerKey: "k3",
        echoMode: "headset",
      },
      {},
      {
        createWebSocket: (url) => {
          const ws = new FakeWebSocket(url);
          sockets.push(ws);
          return ws;
        },
        now: () => timers.nowMs,
        setTimer: timers.setTimer,
        clearTimer: timers.clearTimer,
      },
    );

    conn.connect("start");
    sockets[0].simulateOpen();
    sockets[0].simulateJson({ t: "ready", session_id: "s3", epoch: 1, resumed: false });

    const expectedBackoffs = [500, 1000, 2000, 4000];
    for (let i = 0; i < expectedBackoffs.length; i++) {
      const currentWs = sockets[sockets.length - 1];
      currentWs.simulateClose(1006, "network drop");
      assert.equal(conn.getSnapshot().status, "reconnecting");

      // Not yet opened before backoff expires
      timers.advance(expectedBackoffs[i] - 1);
      assert.equal(sockets.length, i + 1);

      // Opens right when backoff expires, and sends mode: "resume"
      timers.advance(1);
      assert.equal(sockets.length, i + 2);
      const nextWs = sockets[sockets.length - 1];
      nextWs.simulateOpen();
      assert.equal(JSON.parse(nextWs.sent[0] as string).mode, "resume");
    }

    // 5th abnormal close exhausts retries -> status "error"
    sockets[sockets.length - 1].simulateClose(1006, "still down");
    assert.equal(conn.getSnapshot().status, "error");
    assert.ok(conn.getSnapshot().error);

    timers.advance(10_000);
    assert.equal(sockets.length, 5, "Must stop retrying after 4s attempt");

    // Manual resume opens a fresh socket with mode "resume"
    conn.connect("resume");
    assert.equal(sockets.length, 6);
    sockets[5].simulateOpen();
    sockets[5].simulateJson({ t: "ready", session_id: "s3", epoch: 2, resumed: true });
    assert.equal(conn.getSnapshot().status, "live");
    assert.equal(conn.getSnapshot().error, null);
    conn.close();
  });

  it("maps terminal close codes 4001/4401/4404/4409/4429 to clear user messages without reconnecting", () => {
    const codes = [4001, 4401, 4404, 4409, 4429];
    const messages = new Set<string>();

    for (const code of codes) {
      const sockets: FakeWebSocket[] = [];
      const timers = new FakeTimers();
      const conn = new connMod.InterviewConnection(
        {
          sessionId: "s4",
          apiUrl: "http://127.0.0.1:8000",
          ownerKey: "k4",
          echoMode: "headset",
        },
        {},
        {
          createWebSocket: (url) => {
            const ws = new FakeWebSocket(url);
            sockets.push(ws);
            return ws;
          },
          now: () => timers.nowMs,
          setTimer: timers.setTimer,
          clearTimer: timers.clearTimer,
          fetchSessionStatus: async () => "paused",
        },
      );

      conn.connect("start");
      sockets[0].simulateOpen();
      sockets[0].simulateClose(code);

      const snap = conn.getSnapshot();
      assert.equal(snap.status, "error", `Code ${code} must enter error status`);
      assert.ok(snap.error && snap.error.length > 10, `Code ${code} must have clear user message`);
      messages.add(snap.error);

      timers.advance(10_000);
      assert.equal(sockets.length, 1, `Code ${code} must NOT auto-reconnect`);
      conn.close();
    }

    assert.equal(messages.size, codes.length, "Each terminal close code should have a distinct message");
  });

  it("handles doneSpeaking, interrupt, sendText (clamped to 2000 chars), end, and ended report path", () => {
    const sockets: FakeWebSocket[] = [];
    const flushed: number[] = [];
    const conn = new connMod.InterviewConnection(
      {
        sessionId: "s5",
        apiUrl: "http://127.0.0.1:8000",
        ownerKey: "k5",
        echoMode: "headset",
      },
      { onFlush: (gen) => flushed.push(gen) },
      {
        createWebSocket: (url) => {
          const ws = new FakeWebSocket(url);
          sockets.push(ws);
          return ws;
        },
      },
    );

    conn.connect("start");
    const ws = sockets[0];
    ws.simulateOpen();
    ws.simulateJson({ t: "ready", session_id: "s5", epoch: 1, resumed: false });
    ws.sent = [];

    conn.doneSpeaking();
    conn.sendText("a".repeat(2500));
    conn.handlePlaybackStarted(3, 50, 1.0);
    conn.handlePlaybackProgress(3, 420);
    conn.interrupt();
    conn.end();

    const sent = ws.sent.map((s) => JSON.parse(s as string) as Record<string, unknown>);
    assert.deepEqual(sent[0], { t: "done_speaking" });
    assert.equal(sent[1].t, "text_answer");
    assert.equal((sent[1].text as string).length, 2000);
    assert.ok(sent.some((m) => m.t === "interrupt" && m.gen === 3 && m.played_ms === 420));
    assert.deepEqual(flushed, [3]);
    assert.ok(sent.some((m) => m.t === "end"));

    ws.simulateJson({ t: "ended", reason: "candidate_ended", report_path: "/s/s5/report" });
    assert.equal(conn.getSnapshot().status, "ended");
    assert.equal(conn.getSnapshot().endedReportPath, "/s/s5/report");
    conn.close();
  });

  it("defers ear_to_ear_ms until interviewer caption seq arrives and ducks only after 300ms grace in headset mode", () => {
    const sockets: FakeWebSocket[] = [];
    const timers = new FakeTimers();
    const ducks: number[] = [];

    const conn = new connMod.InterviewConnection(
      {
        sessionId: "s6",
        apiUrl: "http://127.0.0.1:8000",
        ownerKey: "k6",
        echoMode: "headset",
      },
      {
        onDuck: (gain) => ducks.push(gain),
        getOutputLatencySec: () => 0.02,
      },
      {
        createWebSocket: (url) => {
          const ws = new FakeWebSocket(url);
          sockets.push(ws);
          return ws;
        },
        now: () => timers.nowMs,
        setTimer: timers.setTimer,
        clearTimer: timers.clearTimer,
      },
    );

    conn.connect("start");
    const ws = sockets[0];
    ws.simulateOpen();
    ws.simulateJson({ t: "ready", session_id: "s6", epoch: 1, resumed: false });
    ws.sent = [];

    // User finishes speaking at t0 = 2.000 s
    conn.sendAudioFrame(makeUplinkFrame(1), true, 2.0);

    // Audio starts at t1 = 2.900 s BEFORE caption arrives -> ear_to_ear = 920 ms held pending
    conn.handlePlaybackStarted(2, 0, 2.9);
    assert.equal(
      ws.sent.filter((m) => typeof m === "string" && m.includes("client_metrics")).length,
      0,
    );

    // Caption seq 4 arrives shortly after -> client_metrics flushed with seq 4!
    ws.simulateJson({ t: "caption", role: "interviewer", seq: 4, text: "Nice work.", final: false });
    const metricsMsg = ws.sent
      .filter((m): m is string => typeof m === "string")
      .map((s) => JSON.parse(s) as Record<string, unknown>)
      .find((m) => m.t === "client_metrics");
    assert.deepEqual(metricsMsg, {
      t: "client_metrics",
      seq: 4,
      ear_to_ear_ms: 920,
      stop_ms: null,
    });

    // VAD within first 300 ms grace does NOT duck
    timers.advance(150);
    conn.handleVad(true, 3.05);
    timers.advance(120);
    assert.equal(ducks.filter((g) => g < 1).length, 0, "Should not duck during first 300 ms grace");
    conn.handleVad(false, 3.05);

    // VAD after 300 ms grace ducks after 100 ms sustained speech, restores on silence
    timers.advance(100); // now 370 ms since playback started
    conn.handleVad(true, 3.4);
    timers.advance(100);
    assert.ok(ducks.includes(0.25), "Expected duck to 0.25 after 100 ms post-grace speech");
    conn.handleVad(false, 3.5);
    assert.equal(ducks[ducks.length - 1], 1.0, "Expected gain restore on silence");

    conn.close();
  });

  it("keeps a late clause of an announced gen local: no second started or ear_to_ear sent to the server", () => {
    const sockets: FakeWebSocket[] = [];
    const timers = new FakeTimers();
    const conn = new connMod.InterviewConnection(
      {
        sessionId: "s6b",
        apiUrl: "http://127.0.0.1:8000",
        ownerKey: "k6b",
        echoMode: "headset",
      },
      { getOutputLatencySec: () => 0 },
      {
        createWebSocket: (url) => {
          const ws = new FakeWebSocket(url);
          sockets.push(ws);
          return ws;
        },
        now: () => timers.nowMs,
        setTimer: timers.setTimer,
        clearTimer: timers.clearTimer,
      },
    );

    conn.connect("start");
    const ws = sockets[0];
    ws.simulateOpen();
    ws.simulateJson({ t: "ready", session_id: "s6b", epoch: 1, resumed: false });
    ws.simulateJson({ t: "caption", role: "interviewer", seq: 4, text: "Nice work.", final: false });
    ws.sent = [];

    conn.sendAudioFrame(makeUplinkFrame(1), true, 2.0);
    conn.handlePlaybackStarted(2, 0, 2.9);
    conn.handlePlaybackDone(2, 400);
    assert.equal(conn.getSnapshot().aiSpeaking, false);

    // The worklet reopens gen 2 for a late clause after the candidate made a sound.
    conn.sendAudioFrame(makeUplinkFrame(2), true, 3.5);
    conn.handlePlaybackStarted(2, 400, 4.0);
    assert.equal(conn.getSnapshot().aiSpeaking, true);
    conn.handlePlaybackDone(2, 500);
    // The next reply's caption must not pick up a stale metric from the late clause.
    ws.simulateJson({ t: "caption", role: "interviewer", seq: 6, text: "Next one.", final: false });

    const sent = ws.sent
      .filter((m): m is string => typeof m === "string")
      .map((s) => JSON.parse(s) as Record<string, unknown>);
    assert.equal(sent.filter((m) => m.t === "playback" && m.event === "started").length, 1);
    assert.deepEqual(
      sent.filter((m) => m.t === "client_metrics").map((m) => m.seq),
      [4],
    );
    assert.deepEqual(
      sent.filter((m) => m.t === "playback" && m.event === "done").map((m) => m.played_ms),
      [400, 500],
    );
    conn.close();
  });

  it("resets gen tracking and playback worklet on reconnect ready so new server gen=1 plays and speakers mic unmutes", () => {
    const sockets: FakeWebSocket[] = [];
    const timers = new FakeTimers();
    const receivedAudio: Array<{ gen: number; seq: number }> = [];
    const gatedEvents: boolean[] = [];
    let resetCount = 0;

    const conn = new connMod.InterviewConnection(
      {
        sessionId: "s7",
        apiUrl: "http://127.0.0.1:8000",
        ownerKey: "k7",
        echoMode: "speakers",
      },
      {
        onAudioChunk: (gen, seq) => receivedAudio.push({ gen, seq }),
        onSetMicGated: (gated) => gatedEvents.push(gated),
        onResetPlayback: () => {
          resetCount++;
        },
      },
      {
        createWebSocket: (url) => {
          const ws = new FakeWebSocket(url);
          sockets.push(ws);
          return ws;
        },
        now: () => timers.nowMs,
        setTimer: timers.setTimer,
        clearTimer: timers.clearTimer,
      },
    );

    conn.connect("start");
    sockets[0].simulateOpen();
    sockets[0].simulateJson({ t: "ready", session_id: "s7", epoch: 1, resumed: false });

    // Play gen 3 before network drop
    sockets[0].simulateBinary(buildDownlinkBinary(3, 0, new Int16Array([1000, 2000])));
    conn.handlePlaybackStarted(3, 0, 1.0);
    // Interrupt/flush gen 3 then drop socket
    sockets[0].simulateJson({ t: "flush", gen: 3 });
    sockets[0].simulateClose(1006, "drop");

    // Auto-reconnect after 500 ms -> new server SessionRuntime starts at gen = 1
    timers.advance(500);
    sockets[1].simulateOpen();
    sockets[1].simulateJson({ t: "ready", session_id: "s7", epoch: 2, resumed: true });
    assert.ok(resetCount >= 2, `Expected playback reset on each ready, got ${resetCount}`);

    // New server sends resume line as gen = 1 -> MUST NOT be dropped!
    sockets[1].simulateBinary(buildDownlinkBinary(1, 0, new Int16Array([3000, 4000])));
    assert.deepEqual(receivedAudio[receivedAudio.length - 1], { gen: 1, seq: 0 });
    assert.equal(gatedEvents[gatedEvents.length - 1], true);

    conn.handlePlaybackStarted(1, 0, 2.0);
    conn.handlePlaybackDone(1, 300);
    assert.equal(gatedEvents[gatedEvents.length - 1], false, "Speakers mic must unmute after resume gen 1 done");

    conn.close();
  });

  it("retries initial failed start connection with mode 'start' until ready is received", () => {
    const sockets: FakeWebSocket[] = [];
    const timers = new FakeTimers();
    const conn = new connMod.InterviewConnection(
      {
        sessionId: "s8",
        apiUrl: "http://127.0.0.1:8000",
        ownerKey: "k8",
        echoMode: "headset",
      },
      {},
      {
        createWebSocket: (url) => {
          const ws = new FakeWebSocket(url);
          sockets.push(ws);
          return ws;
        },
        now: () => timers.nowMs,
        setTimer: timers.setTimer,
        clearTimer: timers.clearTimer,
      },
    );

    conn.connect("start");
    // Drop BEFORE ready arrives (e.g. cold start)
    sockets[0].simulateClose(1006, "cold start");
    timers.advance(500);
    sockets[1].simulateOpen();
    assert.equal(
      JSON.parse(sockets[1].sent[0] as string).mode,
      "start",
      "Retry before first ready must preserve mode 'start' so greeting is not skipped",
    );

    // Once ready arrives, subsequent drop retries with mode 'resume'
    sockets[1].simulateJson({ t: "ready", session_id: "s8", epoch: 1, resumed: false });
    sockets[1].simulateClose(1006, "mid-call drop");
    timers.advance(500);
    sockets[2].simulateOpen();
    assert.equal(JSON.parse(sockets[2].sent[0] as string).mode, "resume");
    conn.close();
  });
});

describe("InterviewConnection: End without an open socket, and 4409 for a session that already ended", () => {
  const settle = () => new Promise<void>((resolve) => setImmediate(resolve));

  function setup(
    sessionId: string,
    deps: {
      endSessionRest?: (sessionId: string) => Promise<void>;
      fetchSessionStatus?: (sessionId: string) => Promise<string>;
    },
  ) {
    const sockets: FakeWebSocket[] = [];
    const timers = new FakeTimers();
    let endedCalls = 0;
    const conn = new connMod.InterviewConnection(
      { sessionId, apiUrl: "http://127.0.0.1:8000", ownerKey: "k9", echoMode: "headset" },
      { onEnded: () => endedCalls++ },
      {
        createWebSocket: (url) => {
          const ws = new FakeWebSocket(url);
          sockets.push(ws);
          return ws;
        },
        now: () => timers.nowMs,
        setTimer: timers.setTimer,
        clearTimer: timers.clearTimer,
        ...(deps as object),
      },
    );
    return { conn, sockets, timers, endedCalls: () => endedCalls };
  }

  it("End while reconnecting ends the session over REST, stops reconnecting and opens the report", async () => {
    const restEnded: string[] = [];
    const { conn, sockets, timers, endedCalls } = setup("s9", {
      endSessionRest: async (id) => {
        restEnded.push(id);
      },
    });
    conn.connect("start");
    sockets[0].simulateOpen();
    sockets[0].simulateJson({ t: "ready", session_id: "s9", epoch: 1, resumed: false });
    sockets[0].simulateClose(1006, "network drop");
    assert.equal(conn.getSnapshot().status, "reconnecting");

    conn.end();
    await settle();

    assert.deepEqual(restEnded, ["s9"]);
    assert.equal(conn.getSnapshot().status, "ended");
    assert.equal(conn.getSnapshot().endedReportPath, "/s/s9/report");
    assert.equal(endedCalls(), 1);
    timers.advance(10_000);
    assert.equal(sockets.length, 1, "no reconnect after ending over REST");
  });

  it("End before any socket was opened (e.g. the mic failed) also ends over REST", async () => {
    const restEnded: string[] = [];
    const { conn, sockets } = setup("s10", {
      endSessionRest: async (id) => {
        restEnded.push(id);
      },
    });

    conn.end();
    await settle();

    assert.deepEqual(restEnded, ["s10"]);
    assert.equal(sockets.length, 0);
    assert.equal(conn.getSnapshot().status, "ended");
    assert.equal(conn.getSnapshot().endedReportPath, "/s/s10/report");
  });

  it("End over an open socket still goes over the socket, not REST", async () => {
    const restEnded: string[] = [];
    const { conn, sockets } = setup("s11", {
      endSessionRest: async (id) => {
        restEnded.push(id);
      },
    });
    conn.connect("start");
    sockets[0].simulateOpen();
    sockets[0].simulateJson({ t: "ready", session_id: "s11", epoch: 1, resumed: false });

    conn.end();
    await settle();

    assert.deepEqual(restEnded, []);
    assert.ok(sockets[0].sent.some((s) => typeof s === "string" && JSON.parse(s).t === "end"));
    conn.close();
  });

  it("Resume while a REST end is in flight does nothing, and the error is cleared meanwhile", async () => {
    let finishEnd: () => void = () => {};
    const { conn, sockets, timers } = setup("s9b", {
      endSessionRest: () =>
        new Promise<void>((resolve) => {
          finishEnd = resolve;
        }),
    });
    conn.connect("start");
    for (let i = 0; i < 5; i++) {
      sockets[sockets.length - 1].simulateClose(1006, "network drop");
      timers.advance(10_000);
    }
    assert.equal(conn.getSnapshot().status, "error");
    const socketsBefore = sockets.length;

    conn.end();
    assert.equal(conn.isEnding, true);
    assert.equal(conn.getSnapshot().error, null, "the reconnect banner goes away while ending");
    conn.connect("resume");
    assert.equal(sockets.length, socketsBefore, "no socket opens while the end is in flight");

    finishEnd();
    await settle();
    assert.equal(conn.isEnding, false);
    assert.equal(conn.getSnapshot().status, "ended");
    timers.advance(10_000);
    assert.equal(sockets.length, socketsBefore);
  });

  it("Start or Resume after an End has finished opens no socket and keeps the report open", async () => {
    const { conn, sockets, timers } = setup("s9c", { endSessionRest: async () => {} });
    conn.end();
    await settle();
    assert.equal(conn.getSnapshot().status, "ended");
    assert.equal(conn.hasEnded, true);

    // A Resume whose mic prompt resolved only after the End finished.
    conn.connect("resume");
    timers.advance(10_000);
    assert.equal(sockets.length, 0);
    assert.equal(conn.getSnapshot().status, "ended");
    assert.equal(conn.getSnapshot().endedReportPath, "/s/s9c/report");
  });

  it("a failed REST end shows an error and does not claim the interview ended", async () => {
    const { conn } = setup("s12", {
      endSessionRest: async () => {
        throw new Error("offline");
      },
    });

    conn.end();
    await settle();

    assert.equal(conn.getSnapshot().status, "error");
    assert.ok(conn.getSnapshot().error);
    assert.equal(conn.getSnapshot().endedReportPath, null);
  });

  it("4409 for a session that is already analyzing opens the report instead of an error", async () => {
    const { conn, sockets, endedCalls } = setup("s13", {
      fetchSessionStatus: async () => "analyzing",
    });
    conn.connect("resume");
    sockets[0].simulateOpen();
    sockets[0].simulateClose(4409);
    await settle();

    assert.equal(conn.getSnapshot().status, "ended");
    assert.equal(conn.getSnapshot().endedReportPath, "/s/s13/report");
    assert.equal(conn.getSnapshot().error, null);
    assert.equal(endedCalls(), 1);
  });

  it("4409 for a session that has not ended keeps the not-active error", async () => {
    const { conn, sockets } = setup("s14", {
      fetchSessionStatus: async () => "draft",
    });
    conn.connect("resume");
    sockets[0].simulateOpen();
    sockets[0].simulateClose(4409);
    await settle();

    assert.equal(conn.getSnapshot().status, "error");
    assert.equal(conn.getSnapshot().endedReportPath, null);
  });

  it("keeps client-only deviceId off the WebSocket auth frame", () => {
    const sockets: FakeWebSocket[] = [];
    const conn = new connMod.InterviewConnection(
      {
        sessionId: "s15",
        apiUrl: "http://127.0.0.1:8000",
        ownerKey: "owner-secret",
        echoMode: "headset",
        deviceId: "usb-headset-mic-1",
      },
      {},
      {
        createWebSocket: (url) => {
          const ws = new FakeWebSocket(url);
          sockets.push(ws);
          return ws;
        },
      }
    );
    conn.connect("start");
    sockets[0].simulateOpen();
    assert.equal(sockets[0].sent.length, 1);
    const auth = JSON.parse(String(sockets[0].sent[0])) as Record<string, unknown>;
    assert.deepEqual(auth, {
      t: "auth",
      owner_key: "owner-secret",
      mode: "start",
      echo_mode: "headset",
    });
    assert.equal("deviceId" in auth, false);
    assert.equal("device_id" in auth, false);
    conn.close();
  });
});
