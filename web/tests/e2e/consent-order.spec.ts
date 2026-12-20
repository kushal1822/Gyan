import { expect, test, type Route } from "@playwright/test";

// The API is faked with page.route, so this spec needs only the web server and spends no provider quota.
const SID = "0a1b2c3d-0000-4000-8000-00000000c0de";

const PLANNED_SESSION = {
  id: SID,
  status: "planned",
  role_title: "Backend Engineer — Consent order check",
  prefs: { duration_min: 5, focus: [] },
  plan_preview: {
    topics: [{ name: "Distributed rate limiting", why: "Core to the role." }],
    requirements: [{ text: "Redis rate limiting", priority: "must" }],
  },
  recording_consent: false,
  error: null,
  limits: { duration_min: 5 },
};

const CORS_HEADERS = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Headers": "*",
  "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
};

async function fulfillCors(route: Route, init: { status?: number; json?: unknown }) {
  if (route.request().method() === "OPTIONS") {
    await route.fulfill({ status: 204, headers: CORS_HEADERS });
    return;
  }
  await route.fulfill({ status: init.status ?? 200, headers: CORS_HEADERS, json: init.json });
}

test("Recording consent is saved before the microphone is ever opened", async ({ page }) => {
  const events: string[] = [];
  await page.exposeFunction("__gyanRecord", (event: string) => {
    events.push(event);
  });
  await page.addInitScript(() => {
    const devices = navigator.mediaDevices;
    if (!devices) return;
    const original = devices.getUserMedia.bind(devices);
    devices.getUserMedia = (constraints) => {
      (window as unknown as { __gyanRecord: (e: string) => void }).__gyanRecord("getUserMedia");
      return original(constraints);
    };
  });

  await page.route("**/healthz", (route) => fulfillCors(route, { json: { status: "ok" } }));
  await page.route(`**/api/sessions/${SID}`, (route) =>
    fulfillCors(route, { json: PLANNED_SESSION })
  );
  await page.route(`**/api/sessions/${SID}/consent`, async (route) => {
    if (route.request().method() === "POST") {
      const body = JSON.parse(route.request().postData() ?? "{}") as { echo_mode?: string };
      events.push(`consent:${body.echo_mode}`);
    }
    await fulfillCors(route, { status: 204 });
  });

  await page.goto(`/s/${SID}`);
  await expect(page.getByText(/Planned topics/i)).toBeVisible();

  await page.getByRole("button", { name: /continue/i }).click();
  await expect(
    page.getByRole("heading", { name: /You are about to speak with an AI interviewer/i })
  ).toBeVisible({ timeout: 5_000 });
  expect(events).toEqual([]);

  await page.getByRole("button", { name: /I agree/i }).click();
  await expect(page.getByRole("heading", { name: /Check microphone/i })).toBeVisible();
  await expect.poll(() => events.includes("getUserMedia")).toBe(true);
  expect(events[0]).toMatch(/^consent:(headset|speakers)$/);
});
