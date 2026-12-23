import { chromium } from "@playwright/test";
import fs from "fs";
const BASE = "http://127.0.0.1:3111", OUT = "/projects/sandbox/qa/ui"; fs.mkdirSync(OUT, { recursive: true });
const b = await chromium.launch({ args: ["--no-sandbox"] });
const page = await (await b.newContext({ viewport: { width: 1360, height: 860 } })).newPage();
let errs = [], bad = [];
page.on("console", (m) => m.type() === "error" && errs.push(m.text().slice(0, 120)));
page.on("response", (r) => r.status() >= 500 && bad.push(`${r.status()} ${r.url().slice(0, 90)}`));
await page.goto(BASE + "/admin/login"); await page.fill("#admin-email", process.env.QA_EMAIL); await page.fill("#admin-password", process.env.QA_PASSWORD);
await Promise.all([page.waitForURL((u) => !u.pathname.endsWith("/login"), { timeout: 25000 }).catch(() => {}), page.click("button[type=submit]")]);
console.log("admin login ->", new URL(page.url()).pathname);
for (const p of ["", "tenants", "pipeline", "runs", "leads", "jobs", "keys", "agents", "automation", "autonomous", "health", "icps", "intelligence", "notifications", "ops", "prospecting", "replies", "scale", "search", "security", "support", "suppression", "territory", "usage"]) {
  errs = []; bad = []; const t = Date.now();
  const r = await page.goto(`${BASE}/admin/${p}`, { waitUntil: "load", timeout: 30000 }).catch((e) => ({ status: () => "ERR" }));
  await page.waitForLoadState("networkidle", { timeout: 7000 }).catch(() => {});
  const h1 = (await page.locator("h1").first().innerText().catch(() => "")).slice(0, 40);
  const body = await page.locator("body").innerText().catch(() => "");
  const crash = /application error|something went wrong|unhandled|internal server error/i.test(body);
  const gate = new URL(page.url()).pathname.includes("/login") ? "->login" : "";
  console.log(`${String(r.status()).padEnd(5)} /admin/${p.padEnd(13)} ${String(Date.now() - t).padStart(5)}ms err=${errs.length} 5xx=${bad.length}${crash ? " CRASH" : ""} ${gate} ${h1}${bad[0] ? " | " + bad[0] : ""}`);
  if (["", "tenants", "pipeline"].includes(p)) await page.screenshot({ path: `${OUT}/admin_${p || "home"}.png` });
}
await b.close();
