import { describe, it } from "node:test";
import assert from "node:assert/strict";

import { registerTsHook } from "./audio-ts-loader.mjs";

registerTsHook();

const statusMod = await import("../../src/lib/session-status");

describe("history headline", () => {
  it("formats the report headline object the way the report page heading reads", () => {
    const text = statusMod.formatHeadline({
      demonstrated: 3,
      partial: 1,
      not_demonstrated: 1,
      not_assessed: 1,
      total: 6,
    });
    assert.equal(text, "Demonstrated 3 of 6 requirements · 1 not assessed");
  });

  it("has no headline before the report is ready", () => {
    assert.equal(statusMod.formatHeadline(null), null);
  });
});

describe("session page: where each server status lands", () => {
  const cases: Array<[string, boolean, string]> = [
    ["draft", false, "planning"],
    ["planned", false, "plan_preview"],
    ["consented", true, "preflight"],
    ["live", true, "resume_gate"],
    ["paused", true, "resume_gate"],
    ["analyzing", true, "report"],
    ["ready", true, "report"],
    ["failed", false, "failed"],
    ["abandoned", true, "abandoned"],
  ];
  for (const [status, consent, expected] of cases) {
    it(`${status} → ${expected}`, () => {
      assert.equal(
        statusMod.sessionLanding(status as never, consent),
        expected
      );
    });
  }

  it("a consented status without recorded consent goes back to the plan preview", () => {
    assert.equal(statusMod.sessionLanding("consented", false), "plan_preview");
  });
});

describe("plan preview next step", () => {
  it("routes to consent before recording consent and straight to preflight afterwards", () => {
    assert.equal(statusMod.planPreviewNextStep(false), "consent");
    assert.equal(statusMod.planPreviewNextStep(true), "preflight");
  });
});

describe("history row: label, tone, and primary action per server status", () => {
  const cases: Array<[string, string, string, string]> = [
    ["draft", "In setup", "neutral", "continue_setup"],
    ["planned", "Planned", "neutral", "continue_setup"],
    ["consented", "Planned", "neutral", "continue_setup"],
    ["live", "Live", "active", "resume"],
    ["paused", "Paused", "active", "resume"],
    ["analyzing", "Analyzing", "active", "report"],
    ["ready", "Completed", "done", "report"],
    ["abandoned", "Ended", "neutral", "report"],
    ["failed", "Failed", "failed", "details"],
  ];
  for (const [status, label, tone, action] of cases) {
    it(`${status} → "${label}", ${tone}, ${action}`, () => {
      const entry = statusMod.historyEntry(status as never);
      assert.equal(entry.label, label);
      assert.equal(entry.tone, tone);
      assert.equal(entry.action, action);
    });
  }
});
