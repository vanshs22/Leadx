// Live UI QA: real browser, real Supabase login as the client, every portal page visited.
// Records status, console errors, failed requests, and a screenshot per page.
import { chromium } from "@playwright/test";
import fs from "fs";

const BASE = process.env.UI_BASE || "http://127.0.0.1:3111";
const [email, password] = [process.env.QA_EMAIL, process.env.QA_PASSWORD];
const OUT = "/projects/sandbox/qa/ui";
fs.mkdirSync(OUT, { recursive: true });
const pages = (process.env.UI_PAGES || "").split(",").filter(Boolean);
const results = [];
const browser = await chromium.launch({ args: ["--no-sandbox"] });
const ctx = await browser.newContext({ viewport: { width: 1360, height: 860 } });
const page = await ctx.newPage();
let consoleErrors = [], failed = [];
page.on("console", (m) => { if (m.type() === "error") consoleErrors.push(m.text().slice(0, 160)); });
page.on("requestfailed", (r) => failed.push(`${r.method()} ${r.url().slice(0, 90)} ${r.failure()?.errorText}`));
page.on("response", (r) => { if (r.status() >= 400 && !r.url().includes("_next/image")) failed.push(`${r.status()} ${r.url().slice(0, 100)}`); });

// public pages first
for (const p of ["/", "/pricing", "/sample", "/login", "/signup", "/privacy", "/terms", "/security"]) {
  consoleErrors = []; failed = [];
  const t = Date.now();
  const r = await page.goto(BASE + p, { waitUntil: "load", timeout: 30000 }).catch((e) => ({ status: () => "ERR:" + e.message.slice(0, 60) }));
  const title = await page.title().catch(() => "");
  const h1 = await page.locator("h1").first().innerText().catch(() => "");
  results.push({ page: p, kind: "public", status: r.status(), ms: Date.now() - t, title: title.slice(0, 50), h1: h1.slice(0, 50), errors: consoleErrors.length, failed: failed.length, detail: [...consoleErrors, ...failed].slice(0, 2) });
}

// login as the client
await page.goto(BASE + "/login", { waitUntil: "load" });
await page.fill("#login-email", email);
await page.fill("#login-password", password);
const t0 = Date.now();
await Promise.all([page.waitForURL((u) => !u.pathname.startsWith("/login"), { timeout: 25000 }).catch(() => {}), page.click("button[type=submit]")]);
const loggedIn = !new URL(page.url()).pathname.startsWith("/login");
results.push({ page: "LOGIN", kind: "auth", status: loggedIn ? "ok" : "FAILED", ms: Date.now() - t0, title: page.url().replace(BASE, ""), h1: "", errors: 0, failed: 0, detail: [] });
await page.screenshot({ path: `${OUT}/after-login.png` });

const portal = pages.length ? pages : ["today", "dashboard", "leads", "pipeline", "contacts", "companies", "deals", "sequences", "automations", "plays", "replies", "reports", "revenue", "growth", "agents", "search", "import", "team", "settings", "settings/billing", "settings/integrations", "notifications", "approvals", "logs", "intelligence", "onboarding", "compose", "activities", "duplicates"];
if (loggedIn) {
  for (const p of portal) {
    consoleErrors = []; failed = [];
    const t = Date.now();
    const r = await page.goto(`${BASE}/${p}`, { waitUntil: "load", timeout: 30000 }).catch((e) => ({ status: () => "ERR:" + e.message.slice(0, 50) }));
    await page.waitForLoadState("networkidle", { timeout: 8000 }).catch(() => {});
    const h1 = await page.locator("h1").first().innerText().catch(() => "");
    const body = (await page.locator("body").innerText().catch(() => "")).slice(0, 4000);
    const crashed = /application error|something went wrong|unhandled|internal server error/i.test(body);
    const redirected = new URL(page.url()).pathname.startsWith("/login");
    results.push({ page: "/" + p, kind: "portal", status: redirected ? "->login" : r.status(), ms: Date.now() - t, title: (await page.title()).slice(0, 40), h1: h1.slice(0, 40), errors: consoleErrors.length, failed: failed.length, crashed, detail: [...consoleErrors, ...failed].slice(0, 2) });
    await page.screenshot({ path: `${OUT}/${p.replace(/\//g, "_")}.png` });
  }
}
await browser.close();
fs.writeFileSync(`${OUT}/results.json`, JSON.stringify(results, null, 1));
for (const r of results) console.log(`${String(r.status).padEnd(8)} ${r.page.padEnd(22)} ${String(r.ms).padStart(5)}ms err=${r.errors} fail=${r.failed}${r.crashed ? " CRASH" : ""}  ${r.h1 || r.title}${r.detail?.length ? "  | " + r.detail[0].slice(0, 90) : ""}`);
