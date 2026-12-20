import { expect, test } from "@playwright/test";

const API_URL = process.env.E2E_API_URL || "http://127.0.0.1:8000";

test.describe("G0 raw voice duplex (/dev/voice -> /ws/dev/duplex)", () => {
  test("streams fake-mic WAV to live captions and plays back say -> TTS audio (played_ms > 0)", async ({
    page,
  }) => {
    const consoleErrors: string[] = [];
    page.on("pageerror", (err) => consoleErrors.push(err.message));

    await page.goto(`/dev/voice?api=${encodeURIComponent(API_URL)}`);
    await expect(page.getByTestId("status")).toHaveText("idle");

    // Start duplex from a real user click (resumes AudioContext + opens WS)
    await page.getByTestId("start-btn").click();
    await expect(page.getByTestId("status")).toHaveText("connected", { timeout: 15_000 });

    // Confirm continuous 1,024-byte uplink frames are flowing
    await expect
      .poll(
        async () => Number(await page.getByTestId("frames-sent").textContent()),
        { timeout: 10_000, message: "Expected uplink PCM frames to stream" },
      )
      .toBeGreaterThan(20);

    // Trigger TTS round trip via {"t":"say","text":...}
    await page.getByTestId("say-input").fill("Welcome to Gyan. Tell me about Kafka.");
    await page.getByTestId("say-btn").click();

    // Assert downlink TTS chunks arrive and playback worklet plays > 0 ms
    await expect
      .poll(
        async () => Number(await page.getByTestId("chunks-received").textContent()),
        { timeout: 20_000, message: "Expected downlink 24 kHz TTS audio chunks" },
      )
      .toBeGreaterThan(0);

    await expect
      .poll(
        async () => Number(await page.getByTestId("played-ms").textContent()),
        { timeout: 20_000, message: "Expected playback worklet played_ms > 0" },
      )
      .toBeGreaterThan(0);

    // Assert live captions arrive from the fake mic WAV (long_answer.wav ~13.4s + silence)
    await expect(page.getByTestId("caption-item").first()).toBeVisible({ timeout: 30_000 });
    const captionText = await page.getByTestId("captions").innerText();
    expect(captionText.trim().length).toBeGreaterThan(5);

    // Clean stop releases mic & socket without page errors
    await page.getByTestId("stop-btn").click();
    await expect(page.getByTestId("status")).toHaveText("closed");
    expect(consoleErrors).toEqual([]);
  });
});
