import { createServer, type Server } from "node:http";
import { test, expect } from "@playwright/test";
import { installPortalApiMocks, SYNTHETIC_TENANT_ID as T } from "./fixtures/portal-mocks";

// Needs the same portal build as live-updates.spec.ts.
const portal = process.env.LEADX_E2E_LIVE_URL;
const shots = process.env.LEADX_E2E_SHOTS;
test.skip(!portal, "Set LEADX_E2E_LIVE_URL to a portal built as described in live-updates.spec.ts");

let auth: Server;
test.beforeAll(async () => {
  auth = createServer((_req, res) => { res.setHeader("content-type", "application/json"); res.end("{}"); });
  await new Promise<void>((done) => auth.listen(54399, "127.0.0.1", done));
});
test.afterAll(() => { auth?.close(); });

const member = (id: string, name: string, goal: string, can_run: boolean, max_leads: number) => ({ id, name, goal, can_run, max_leads, needs_approval: false,
  proof: id === "checker" ? [{ tool: "qualification", status: "done", finished_at: "2026-12-20T10:00:00Z", error: null }] : [] });
const team = [member("finder", "Finder", "Find businesses that match what you sell.", false, 0), member("researcher", "Researcher", "Fill in each business.", true, 10),
  member("checker", "Checker", "Check that contacts work.", true, 10), member("writer", "Writer", "Draft messages for you to approve.", true, 10),
  member("follow_up", "Follow-up", "Keep tasks and deals from going stale.", true, 0), member("analyst", "Analyst", "Show what is working.", true, 0)];

for (const [label, width, height, theme] of [["desktop-dark", 1280, 800, "dark"], ["phone-light", 390, 844, "light"]] as const) {
  test(`helpers screen, ${label}`, async ({ page, context }) => {
    await page.setViewportSize({ width, height });
    await page.addInitScript((t) => window.localStorage.setItem("theme", t), theme);
    await page.route("http://127.0.0.1:54399/**", (route) => route.fulfill({ json: {} }));
    await installPortalApiMocks(page, { onRequest: (path) => (path === `/crm/${T}/agents/team` ? { body: { team } } : path.endsWith("/run") ? { body: { ok: true } } : undefined) });
    await context.addCookies([{ name: "leadx_session", value: "synthetic", url: portal! }]);
    await page.goto(`${portal}/helpers`);
    await expect(page.getByRole("heading", { name: "Researcher" })).toBeVisible();
    // Keyboard: the run button can be reached and pressed without a mouse.
    await page.getByRole("button", { name: "Run Researcher" }).focus();
    const sent = page.waitForRequest((r) => r.method() === "POST" && r.url().endsWith("/agents/team/researcher/run"));
    await page.keyboard.press("Enter");
    await sent;
    await expect(page.getByText("Researcher started.")).toBeVisible();
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true);
    if (shots) { await page.waitForTimeout(1500); await page.screenshot({ path: `${shots}/agents-${label}.png`, fullPage: true }); }
  });
}

test("status page says what works", async ({ page }) => {
  await page.route("**/public/status", (route) => route.fulfill({ json: { api: "ok", database: "ok", background_jobs: "delayed", checked_at: "2026-12-20T10:00:00Z" } }));
  await page.goto(`${portal}/status`);
  await expect(page.getByText("delayed")).toBeVisible();
  if (shots) await page.screenshot({ path: `${shots}/status.png` });
});
