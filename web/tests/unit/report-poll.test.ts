import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { registerTsHook } from "./audio-ts-loader.mjs";

registerTsHook();

const poll = await import("../../src/lib/report-poll");

const REPORT = { headline: { demonstrated: 1, partial: 0, not_demonstrated: 0, not_assessed: 0, total: 1 } };

describe("report polling", () => {
  it("keeps polling while the report is being built", () => {
    assert.equal(poll.reportPollState({ status: "pending", report: null, error: null }, 0), "building");
    assert.equal(poll.reportPollState({ status: "running", report: null, error: null }, 60_000), "building");
  });

  it("stops and offers Retry when a pending or running report carries an error (quota-parked)", () => {
    assert.equal(poll.reportPollState({ status: "pending", report: null, error: "quota" }, 5_000), "retryable");
    assert.equal(poll.reportPollState({ status: "running", report: null, error: "quota" }, 5_000), "retryable");
  });

  it("stops and offers Retry after about 3 minutes of building", () => {
    assert.equal(poll.reportPollState({ status: "pending", report: null, error: null }, 179_000), "building");
    assert.equal(poll.reportPollState({ status: "running", report: null, error: null }, 181_000), "retryable");
  });

  it("shows the report when it is ready and the failure screen when it failed", () => {
    assert.equal(
      poll.reportPollState({ status: "ready", report: REPORT as never, error: null }, 1_000),
      "ready"
    );
    assert.equal(poll.reportPollState({ status: "failed", report: null, error: "quota" }, 1_000), "failed");
  });

  it("turns stored report error codes into plain sentences, never the raw code", () => {
    for (const code of ["assessment_failed", "error", "timeout", "content_filter", "something_new", null]) {
      const text = poll.reportFailureMessage(code);
      assert.ok(text.length > 20, `no sentence for ${code}`);
      if (code) assert.ok(!text.includes(code), `raw code leaked: ${code}`);
      assert.match(text, /transcript/i);
    }
    assert.notEqual(poll.reportFailureMessage("timeout"), poll.reportFailureMessage("assessment_failed"));
  });

  const settle = () => new Promise<void>((resolve) => setImmediate(resolve));

  it("startReportPoll polls while building and stops once the report is ready", async () => {
    const timers: Array<() => void> = [];
    const envelopes = [
      { status: "pending" as const, report: null, error: null },
      { status: "ready" as const, report: REPORT as never, error: null },
    ];
    const seen: string[] = [];
    const stop = poll.startReportPoll({
      fetchReport: async () => envelopes.shift()!,
      onResult: (_envelope, state) => seen.push(state),
      onError: () => seen.push("error"),
      now: () => 0,
      setTimer: (fn) => timers.push(fn),
      clearTimer: () => {},
    });
    await settle();
    assert.deepEqual(seen, ["building"]);
    assert.equal(timers.length, 1);
    timers.shift()!();
    await settle();
    assert.deepEqual(seen, ["building", "ready"]);
    assert.equal(timers.length, 0);
    stop();
  });

  it("a poll stopped before its first answer never reports and aborts the request", async () => {
    const timers: Array<() => void> = [];
    const seen: string[] = [];
    let aborted = false;
    let answer: () => void = () => {};
    const stop = poll.startReportPoll({
      fetchReport: (signal) =>
        new Promise((resolve) => {
          signal.addEventListener("abort", () => {
            aborted = true;
          });
          answer = () => resolve({ status: "pending", report: null, error: null });
        }),
      onResult: (_envelope, state) => seen.push(state),
      onError: () => seen.push("error"),
      now: () => 0,
      setTimer: (fn) => timers.push(fn),
      clearTimer: () => {},
    });
    stop();
    answer();
    await settle();
    assert.equal(aborted, true);
    assert.deepEqual(seen, []);
    assert.equal(timers.length, 0);
  });

  it("requestReportRetry reports failures inline without queueing a poll and skips updates after unmount", async () => {
    const events: string[] = [];
    await poll.requestReportRetry({
      retry: async () => {},
      isMounted: () => true,
      onQueued: () => events.push("queued"),
      onError: () => events.push("error"),
    });
    assert.deepEqual(events, ["queued"]);

    const errs: unknown[] = [];
    let queued = false;
    await poll.requestReportRetry({
      retry: async () => {
        throw new Error("rate_limited");
      },
      isMounted: () => true,
      onQueued: () => {
        queued = true;
      },
      onError: (err) => errs.push(err),
    });
    assert.equal(queued, false);
    assert.equal(errs.length, 1);

    let afterUnmount = false;
    await poll.requestReportRetry({
      retry: async () => {},
      isMounted: () => false,
      onQueued: () => {
        afterUnmount = true;
      },
      onError: () => {
        afterUnmount = true;
      },
    });
    assert.equal(afterUnmount, false);
  });
});
