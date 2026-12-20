import { expect, test, type Page } from "@playwright/test";

// Needs only the web server (run it against `next start` to check the production policy).
// Same fallback as next.config.ts, so the expected CSP matches a build without the env var.
const API_WS = new URL(process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000").origin.replace(
  /^http/,
  "ws"
);

async function recordCspViolations(page: Page): Promise<string[]> {
  const violations: string[] = [];
  await page.exposeFunction("__gyanCsp", (v: string) => {
    violations.push(v);
  });
  await page.addInitScript(() => {
    document.addEventListener("securitypolicyviolation", (e) => {
      (window as unknown as { __gyanCsp: (v: string) => void }).__gyanCsp(
        `${e.effectiveDirective} blocked ${e.blockedURI} on ${location.pathname}`
      );
    });
  });
  return violations;
}

test("Every page sends the security headers", async ({ request }) => {
  for (const path of ["/", "/setup", "/history", "/architecture"]) {
    const res = await request.get(path);
    const headers = res.headers();
    const csp = headers["content-security-policy"] ?? "";
    expect(csp, path).toContain("default-src 'self'");
    expect(csp, path).toContain("frame-ancestors 'none'");
    expect(csp, path).toContain(API_WS);
    expect(headers["x-frame-options"], path).toBe("DENY");
    expect(headers["referrer-policy"], path).toBe("no-referrer");
    expect(headers["permissions-policy"], path).toBe("microphone=(self)");
  }
});

test("The architecture diagrams may be framed by this site only", async ({ request }) => {
  const res = await request.get("/architecture/live-turn.html");
  expect(res.headers()["content-security-policy"]).toContain("frame-ancestors 'self'");
  expect(res.headers()["x-frame-options"]).toBe("SAMEORIGIN");
});

test("The policy blocks nothing the app uses: fonts, diagrams, worklets, the API socket", async ({
  page,
}) => {
  const violations = await recordCspViolations(page);

  for (const path of ["/", "/setup", "/history?mock=1", "/s/mock-live", "/s/mock-ready/report"]) {
    await page.goto(path, { waitUntil: "networkidle" });
  }

  await page.goto("/", { waitUntil: "networkidle" });
  await page.evaluate(() => document.fonts.ready);
  expect(await page.evaluate(() => document.fonts.check("16px Switzer"))).toBe(true);

  const workletLoaded = await page.evaluate(async () => {
    const ctx = new AudioContext();
    try {
      await ctx.audioWorklet.addModule("/worklets/playback-processor.js");
      return true;
    } finally {
      await ctx.close();
    }
  });
  expect(workletLoaded).toBe(true);

  await page.evaluate((url) => {
    const ws = new WebSocket(`${url}/ws/interview/csp-check`);
    ws.onerror = () => ws.close();
  }, API_WS);

  await page.goto("/architecture", { waitUntil: "networkidle" });
  const diagram = page.frameLocator("iframe").first();
  await expect(diagram.locator("svg").first()).toBeVisible();

  await page.waitForTimeout(500);
  expect(violations).toEqual([]);
});
