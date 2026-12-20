import { expect, test, type Page } from "@playwright/test";
import path from "node:path";

const SHOT_DIR = process.env.GYAN_SHOT_DIR || "";

async function maybeShot(page: Page, filename: string, fullPage = false) {
  if (!SHOT_DIR) return;
  await page.screenshot({
    path: path.join(SHOT_DIR, filename),
    fullPage,
  });
}

async function assertNoHorizontalOverflow(page: Page) {
  const overflow = await page.evaluate(
    () => document.documentElement.scrollWidth - window.innerWidth
  );
  expect(overflow, "horizontal overflow in px").toBeLessThanOrEqual(1);
}

test.describe("Gyan UI screens — 1440x900 desktop & 390x844 mobile", () => {
  test("Landing page / renders brand, warm-up pill, AI line, interactive fragments, and footer credit", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/", { waitUntil: "networkidle" });
    await page.evaluate(() => document.fonts.ready);

    await expect(page.getByRole("heading", { level: 1 })).toContainText(
      "AI voice mock"
    );
    await expect(page.getByText(/You’ll talk to an AI/i).first()).toBeVisible();
    await expect(page.locator("[data-warmup-state]").first()).toBeVisible();
    await expect(
      page.getByRole("button", { name: /Try the sample interview/i }).first()
    ).toBeVisible();
    await expect(
      page.getByRole("link", { name: /Use my résumé/i }).first()
    ).toBeVisible();
    await expect(page.getByText(/by gnani\.ai/i).first()).toBeVisible();

    // Interactive answer toggle in hero
    await page.getByRole("button", { name: "Concrete answer" }).click();
    await expect(
      page.getByText(/cut p95 latency from 840 ms to 190 ms/i)
    ).toBeVisible();

    // Interactive 3-stage slider
    const slider = page.getByRole("slider", { name: "Interview stage" });
    await slider.fill("2");
    await expect(
      page.getByText(/Read quote-backed evidence, not a score/i)
    ).toBeVisible();

    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-landing-1440.png", true);

    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(150);
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-landing-390.png", true);
  });

  test("Setup form /setup enforces unticked data consent, duration defaults, and error/trimmed states", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/setup", { waitUntil: "networkidle" });

    await expect(
      page.getByRole("heading", { name: "Set up your interview" })
    ).toBeVisible();

    // Consent checkbox MUST start unticked and gate Submit
    const consentBox = page.getByRole("checkbox");
    await expect(consentBox).not.toBeChecked();
    const submitBtn = page.getByRole("button", {
      name: /Build my interview plan/i,
    });
    await expect(submitBtn).toBeDisabled();

    // Default duration is 8 min
    await expect(
      page.getByRole("button", { name: "8 min", pressed: true })
    ).toBeVisible();

    // Plain notice names Gnani, Groq, 30 days, and no raw audio stored
    await expect(page.getByText("Gnani", { exact: true })).toBeVisible();
    await expect(page.getByText("Groq", { exact: true })).toBeVisible();
    await expect(page.getByText(/No raw audio is stored/i).first()).toBeVisible();

    // Paste résumé + JD + tick consent enables submit
    await page.getByRole("tab", { name: "Paste text" }).click();
    await page
      .getByLabel("Paste résumé text")
      .fill(
        "Senior backend engineer with 7 years building Postgres payment ledgers and Redis rate limiters."
      );
    await page
      .getByRole("textbox", { name: "Job description" })
      .fill(
        "Looking for a Senior Backend Engineer experienced in distributed rate limiting, Postgres tuning, and Sev-1 incident response."
      );
    await expect(submitBtn).toBeDisabled();
    await consentBox.click();
    await expect(submitBtn).toBeEnabled();

    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-setup-1440.png", true);

    // Scanned PDF error + trimmed notice preview
    await page.goto("/setup?mockError=scanned_pdf&mockTrimmed=1", {
      waitUntil: "networkidle",
    });
    await expect(page.getByText(/Scanned PDF detected/i)).toBeVisible();
    await expect(
      page.getByText(/Input trimmed for planning budget/i)
    ).toBeVisible();

    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(150);
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-setup-390.png", true);
  });

  test("Session /s/[id] walks planning, plan preview, preflight, consent, live room, reconnecting, and resume", async ({
    page,
  }) => {
    // 1. Planning skeleton
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/s/mock-planning", { waitUntil: "networkidle" });
    await expect(
      page.getByText(/Building your interview plan/i)
    ).toBeVisible();
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-session-planning-1440.png");

    // 2. Plan preview (topics + why)
    await page.goto("/s/mock-preview", { waitUntil: "networkidle" });
    await expect(
      page.getByRole("heading", { name: "Distributed rate limiting" })
    ).toBeVisible();
    await expect(page.getByText(/Planned topics/i)).toBeVisible();
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-session-preview-1440.png", true);

    // 3. Preflight (mic picker, meter, echo test, headphones recommended)
    await page.goto("/s/mock-preflight", { waitUntil: "networkidle" });
    await expect(page.getByText("Headphones recommended")).toBeVisible();
    await page.getByRole("button", { name: "Run echo test" }).click();
    await expect(page.getByText(/Clean audio path detected/i)).toBeVisible();
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-session-preflight-1440.png", true);

    // 4. AI disclosure + recording consent (equal-weight buttons)
    await page.goto("/s/mock-consent", { waitUntil: "networkidle" });
    await expect(
      page.getByRole("heading", {
        name: /You are about to speak with an AI interviewer/i,
      })
    ).toBeVisible();
    await expect(
      page.getByRole("link", { name: "Decline and leave" })
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: /I agree — check my mic/i })
    ).toBeVisible();
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-session-consent-1440.png");

    // 5. Live room (orb, AI badge, recording indicator, captions aria-live, latency HUD, typed fallback)
    await page.goto("/s/mock-live", { waitUntil: "networkidle" });
    await expect(
      page.getByText("AI interviewer", { exact: true })
    ).toBeVisible();
    await expect(page.getByText(/Topic 1\/4/i)).toBeVisible();
    await expect(page.locator('[role="log"][aria-live="polite"]')).toBeVisible();
    await expect(
      page.getByRole("button", { name: /Done \(Space\)/i })
    ).toBeVisible();
    await expect(page.getByText(/Turn:/i)).toBeVisible();

    // Open typed fallback and send a typed answer
    await page.getByRole("button", { name: /Type answer instead/i }).click();
    await page
      .getByLabel(/Typed answer fallback/i)
      .fill("I used an atomic Lua script in Redis for rate limiting.");
    await page.getByRole("button", { name: "Send" }).click();
    await expect(
      page.getByText(/I used an atomic Lua script in Redis/i)
    ).toBeVisible();

    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-session-live-1440.png");

    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(150);
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-session-live-390.png", true);

    // 6. Reconnecting banner
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/s/mock-reconnecting", { waitUntil: "networkidle" });
    await expect(
      page.getByText(/Connection lost — reconnecting/i)
    ).toBeVisible();
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-session-reconnecting-1440.png");

    // 7. After-reload Resume gate
    await page.goto("/s/mock-resume", { waitUntil: "networkidle" });
    await expect(
      page.getByRole("heading", { name: /Welcome back/i })
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: /Resume interview/i })
    ).toBeVisible();
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-session-resume-1440.png");
  });

  test("Report /s/[id]/report renders verified quotes, headline without 0-100 score, drills, transcript jump, and quota state", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/s/mock-ready/report", { waitUntil: "networkidle" });

    await expect(page.getByRole("heading", { level: 1 })).toContainText(
      "Demonstrated 3 of 6 requirements · 1 not assessed"
    );
    // Explicitly assert NO 0-100 score text exists
    const bodyText = await page.locator("main").innerText();
    expect(bodyText).not.toMatch(/\b\d{1,3}\s*\/\s*100\b/);

    await expect(page.getByText(/as transcribed/i).first()).toBeVisible();
    await expect(page.getByText(/practice judgement/i).first()).toBeVisible();
    await expect(page.getByText(/2-minute drill/i).first()).toBeVisible();
    await expect(page.getByText(/Method & honesty notes/i)).toBeVisible();
    await expect(page.getByText(/Full transcript/i)).toBeVisible();

    // Clicking a quote links & highlights the transcript turn
    await page
      .getByRole("link", { name: /View in transcript/i })
      .first()
      .click();
    await expect(page.locator("#turn-2")).toBeVisible();

    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-report-1440.png", true);

    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(150);
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-report-390.png", true);

    // Quota state
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/s/mock-quota/report", { waitUntil: "networkidle" });
    await expect(
      page.getByRole("heading", { name: /Analysis pending, retry later/i })
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: /Retry analysis/i })
    ).toBeVisible();
    await maybeShot(page, "final-report-quota-1440.png");
  });

  test("History /history renders sessions, delete dialogs, empty state, and /architecture renders all 8 sections", async ({
    page,
  }) => {
    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/history?mock=1", { waitUntil: "networkidle" });
    await expect(
      page.getByText("Senior Backend Engineer — Payments Infrastructure")
    ).toBeVisible();
    await expect(
      page.getByRole("button", { name: /Delete all history/i })
    ).toBeVisible();
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-history-1440.png", true);

    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(150);
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-history-390.png", true);

    await page.setViewportSize({ width: 1440, height: 900 });
    await page.goto("/history?mock=empty", { waitUntil: "networkidle" });
    await expect(
      page.getByText(/No interviews saved in this browser yet/i)
    ).toBeVisible();
    await assertNoHorizontalOverflow(page);

    // Architecture shell
    await page.goto("/architecture?mock=1", { waitUntil: "networkidle" });
    for (const heading of [
      "Overview",
      "System context",
      "Live turn",
      "Barge-in & resume",
      "Data & privacy",
      "Decisions",
      "Measured latency",
      "Honest limits",
    ]) {
      await expect(page.getByRole("heading", { name: heading })).toBeVisible();
    }
    await expect(page.getByText("1,210 ms")).toBeVisible();
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-architecture-1440.png", true);

    await page.setViewportSize({ width: 390, height: 844 });
    await page.waitForTimeout(150);
    await assertNoHorizontalOverflow(page);
    await maybeShot(page, "final-architecture-390.png", true);
  });
});
