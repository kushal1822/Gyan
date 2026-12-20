import { expect, test } from "@playwright/test";

// Full product flow in installed Edge with the fake mic (tests/fixtures/long_answer.wav, looped):
// landing → sample persona → plan preview → preflight (speakers mode) → AI disclosure + consent
// → live voice turns (real Gnani STT/TTS + live LLM through the local API) → end → report.
// Needs: API on E2E_API_URL (default http://127.0.0.1:8000) with ALLOWED_ORIGINS covering the web
// origin, and the web app built with NEXT_PUBLIC_API_URL pointing at it. Spends live quota:
// run deliberately (≈3 LLM turns + 1 assessor call), never in a loop.

const API_URL = process.env.E2E_API_URL || "http://127.0.0.1:8000";

test("sample persona: landing → consent → live voice → report", async ({ page, request }) => {
  test.setTimeout(300_000);

  const health = await request.get(`${API_URL}/readyz`).catch(() => null);
  test.skip(!health || health.status() !== 200, `API not ready at ${API_URL}`);

  const consoleErrors: string[] = [];
  page.on("console", (msg) => {
    if (msg.type() === "error") consoleErrors.push(msg.text());
  });

  await page.goto("/");
  await page.getByRole("button", { name: /Try the sample interview/i }).first().click();
  await page.waitForURL(/\/s\/[0-9a-f-]{36}$/, { timeout: 45_000 });
  const sessionId = page.url().split("/s/")[1];

  await page.getByRole("button", { name: /Continue to AI disclosure/i }).click();
  await page.getByRole("button", { name: /I agree — check my mic/i }).click();
  await page.getByRole("button", { name: /Speakers mode/i }).click();
  await page.getByRole("button", { name: /^Start interview$/i }).click();

  const startButton = page.getByRole("button", { name: /Start voice session/i });
  if (await startButton.isVisible({ timeout: 6_000 }).catch(() => false)) {
    await startButton.click();
  }

  const log = page.getByRole("log");
  const interviewerTurns = log.getByText("Gyan · AI interviewer", { exact: true });
  const candidateTurns = log.getByText("You", { exact: true });

  // Greeting + opening question spoken by Gyan.
  await expect(interviewerTurns.first()).toBeVisible({ timeout: 45_000 });

  // The fake mic answers; the turn closes on the end-of-turn gate (the clip ends in 1.8 s of
  // silence) and Gyan replies. Two full exchanges.
  for (let exchange = 1; exchange <= 2; exchange += 1) {
    await expect(candidateTurns.nth(exchange - 1)).toBeVisible({ timeout: 60_000 });
    await expect(interviewerTurns.nth(exchange)).toBeVisible({ timeout: 60_000 });
  }

  // HUD latency readout is verified by screenshot / real-mic run (the looping fake mic distorts it).

  await page.getByRole("button", { name: /End interview/i }).click();
  const confirm = page.getByRole("button", { name: /^(End|End interview|Yes, end)/i }).last();
  if (await confirm.isVisible({ timeout: 2_000 }).catch(() => false)) {
    await confirm.click();
  }

  await page.waitForURL(new RegExp(`/s/${sessionId}/report$`), { timeout: 60_000 });
  await expect(page.getByText(/Demonstrated \d+ of \d+ requirements/i)).toBeVisible({
    timeout: 150_000,
  });
  await expect(page.getByText(/as transcribed/i).first()).toBeVisible();

  await page.screenshot({ path: `test-results/product-flow-report-${sessionId}.png`, fullPage: true });
  expect(consoleErrors.filter((e) => !/favicon|DevTools/i.test(e))).toEqual([]);
});
