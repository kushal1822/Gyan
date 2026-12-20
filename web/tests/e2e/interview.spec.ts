import { expect, test } from "@playwright/test";

const API_URL = process.env.E2E_API_URL || "http://127.0.0.1:8000";

function randomOwnerKey(): string {
  const bytes = new Uint8Array(16);
  crypto.getRandomValues(bytes);
  return Buffer.from(bytes).toString("base64url");
}

test.describe("G1 live interview hook (/dev/interview -> /ws/interview/{id})", () => {
  test("runs useInterview end to end against a consented sample session", async ({
    page,
    request,
  }) => {
    const ownerKey = randomOwnerKey();

    // 1. Create sample session
    const createRes = await request.post(`${API_URL}/api/sessions/sample`, {
      headers: { "X-Owner-Key": ownerKey },
    });
    test.skip(
      createRes.status() === 404,
      "Backend /api/sessions/sample not mounted yet",
    );
    expect(createRes.status(), await createRes.text()).toBe(201);
    const created = (await createRes.json()) as { id: string; status: string };
    const sessionId = created.id;

    // 2. Grant recording consent
    const consentRes = await request.post(`${API_URL}/api/sessions/${sessionId}/consent`, {
      headers: {
        "X-Owner-Key": ownerKey,
        "Content-Type": "application/json",
      },
      data: { notice_version: "v1", echo_mode: "headset" },
    });
    expect(consentRes.status(), await consentRes.text()).toBe(204);

    // 3. Open dev interview harness and start from a user gesture
    const url =
      `/dev/interview?api=${encodeURIComponent(API_URL)}` +
      `&sessionId=${encodeURIComponent(sessionId)}` +
      `&ownerKey=${encodeURIComponent(ownerKey)}` +
      `&echoMode=headset`;
    await page.goto(url);
    await page.getByTestId("start-btn").click();
    await expect(page.getByTestId("status")).toHaveText("live", { timeout: 15_000 });

    // 4. Greeting interviewer caption arrives
    await expect(page.getByTestId("caption-interviewer").first()).toBeVisible({
      timeout: 20_000,
    });

    // 5. Wait for candidate caption from fake mic WAV (or press Done after speech)
    await expect(page.getByTestId("caption-candidate").first()).toBeVisible({
      timeout: 30_000,
    });
    await page.getByTestId("done-btn").click();

    // 6. Wait for second interviewer caption (LLM + TTS turn)
    await expect
      .poll(
        async () => page.getByTestId("caption-interviewer").count(),
        { timeout: 30_000, message: "Expected interviewer reply caption after candidate answer" },
      )
      .toBeGreaterThanOrEqual(2);

    // 7. End session cleanly
    await page.getByTestId("end-btn").click();
    await expect(page.getByTestId("status")).toHaveText("ended", { timeout: 15_000 });
    await expect(page.getByTestId("report-path")).toContainText(`/s/${sessionId}/report`);
  });
});
