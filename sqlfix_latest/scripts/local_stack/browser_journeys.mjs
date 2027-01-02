// A tester's pass through the real portal: every step uses the UI the way a client / platform admin would.
import { chromium } from "../../lead-crm-portal/node_modules/@playwright/test/index.mjs";
import fs from "fs";
const seed = JSON.parse(fs.readFileSync(process.env.SEED_OUT || "/projects/sandbox/.tools/browser_seed.json"));
const BASE = process.env.PORTAL_URL, API = process.env.API_URL, SHOTS = process.env.SHOT_DIR || "/projects/sandbox/shots";
fs.mkdirSync(SHOTS, { recursive: true });
const R = []; const IGN = [/realtime\/v1\/websocket/, /favicon/, /platform\/me/];
const SVC = { apikey: process.env.SERVICE_JWT, Authorization: "Bearer " + process.env.SERVICE_JWT };
const rest = async (path) => (await fetch(process.env.SUPABASE_URL + "/rest/v1/" + path, { headers: SVC })).json();
async function open(role) {
  const b = await chromium.launch({ executablePath: process.env.LEADX_E2E_CHROMIUM || undefined }); const ctx = await b.newContext({ viewport: { width: 1360, height: 900 } }); const page = await ctx.newPage(); const net = [];
  page.on("response", r => { if (r.status() >= 500 && !IGN.some(x => x.test(r.url()))) net.push(`${r.status()} ${new URL(r.url()).pathname}`); });
  page.on("pageerror", e => net.push("pageerror " + String(e).slice(0, 100)));
  page.on("dialog", d => d.accept());
  return { b, page, net, role };
}
async function step(S, name, fn) {
  S.net.length = 0; const t0 = Date.now();
  try { await fn(S.page); if (S.net.length) throw new Error("server errors during step: " + [...new Set(S.net)].join(", ")); R.push({ role: S.role, step: name, status: "PASS", ms: Date.now() - t0 }); }
  catch (e) { R.push({ role: S.role, step: name, status: "FAIL", error: String(e.message || e).split("\n")[0].slice(0, 260) }); await S.page.screenshot({ path: `${SHOTS}/FAIL-${S.role}-${R.length}.png` }).catch(() => {}); }
}
const settle = async (p) => { await p.waitForLoadState("networkidle", { timeout: 15000 }).catch(() => {}); await p.waitForTimeout(400); };
const expectText = async (p, text, timeout = 12000) => { await p.getByText(text, { exact: false }).first().waitFor({ timeout }); };
const login = async (p, url, email, pw) => { await p.goto(BASE + url); await p.fill('input[type="email"]', email); await p.fill('input[type="password"]', pw); await p.click('button[type="submit"]'); };

// ------------------------------------------------------------------ VISITOR
const V = await open("visitor");
await step(V, "free counter: count dentists without an account, then sign up", async p => {
  await p.goto(BASE + "/count"); await settle(p);
  await p.locator("#count-industry").fill("dentist"); await p.locator("#count-state").selectOption("TX"); await p.locator("#count-city").fill("Austin");
  await p.getByRole("button", { name: "Count them" }).click(); await expectText(p, "dentist businesses in Austin, TX", 60000);
  if (!/[1-9]\d* dentist businesses/.test(await p.locator("main").innerText())) throw new Error("count is empty");
  await p.screenshot({ path: `${SHOTS}/public-count.png`, fullPage: true });
  await p.getByRole("link", { name: "Get the first 100 free" }).click(); await p.waitForURL(/signup/);
});
await step(V, "industry, help, sample and status pages open without an account", async p => {
  for (const [path, text] of [["/industries/roofers", "Leads: roofers"], ["/help", "How do I get my first leads?"], ["/sample?industry=roofer", "Get 10 free sample leads"], ["/status", "Acelune status"]]) {
    await p.goto(BASE + path); await settle(p); await expectText(p, text); await p.screenshot({ path: `${SHOTS}/public${path.replace(/[^a-z]/g, "-")}.png`, fullPage: true });
  }
  if ((await p.goto(BASE + "/industries/nonsense")).status() !== 404) throw new Error("unknown industry is not a 404");
});
await V.b.close();

// ------------------------------------------------------------------ NEW CUSTOMER
const inbox = async (email) => (await fetch(`${process.env.RESEND_API_BASE}/__inbox/${encodeURIComponent(email)}`)).json();
const codeFor = async (email) => { const m = (await inbox(email)).find(x => /verification code/.test(x.subject)); if (!m) throw new Error("no code was emailed to " + email); return m.text.match(/\b\d{6}\b/)[0]; };
const auth = (path, body, key = process.env.SERVICE_JWT) => fetch(process.env.SUPABASE_URL + "/auth/v1/" + path, { method: "POST", headers: { apikey: key, "Content-Type": "application/json", Authorization: "Bearer " + key }, body: JSON.stringify(body) });
const N = await open("new customer"); const NEW = "owner@fresh-agency.test", PW1 = "Fresh-Passw0rd!1", PW2 = "Fresh-Passw0rd!2";
await step(N, "sign up from nothing: a wrong code is refused, the emailed code opens a new workspace", async p => {
  // Someone else started an account with this address first: their password must not survive.
  await auth("signup", { email: NEW, password: "Attacker-Passw0rd!" });
  await p.goto(BASE + "/signup"); await p.fill("#signup-email", NEW); await p.fill("#signup-password", PW1); await p.getByRole("button", { name: "Create account" }).click();
  await p.waitForURL(/verify-email/, { timeout: 15000 }); const code = await codeFor(NEW);
  await p.fill("#verify-email-code", code === "000000" ? "000001" : "000000"); await p.getByRole("button", { name: "Verify email" }).click(); await expectText(p, "wrong or has expired");
  if ((await auth("token?grant_type=password", { email: NEW, password: PW1 })).ok) throw new Error("signed in without the code");
  await p.screenshot({ path: `${SHOTS}/signup-verify.png` });
  await p.fill("#verify-email-code", code); await p.getByRole("button", { name: "Verify email" }).click();
  await p.waitForURL(/onboarding/, { timeout: 30000 }); await expectText(p, "Who do you want to reach?");
  if ((await auth("token?grant_type=password", { email: NEW, password: "Attacker-Passw0rd!" })).ok) throw new Error("the first password still works");
  const rows = await rest(`tenant_members?email=eq.${NEW}&select=role,status,tenants(name,plan)`); if (rows.length !== 1 || rows[0].role !== "owner" || rows[0].tenants.plan !== "free") throw new Error(JSON.stringify(rows));
});
await step(N, "onboarding delivers the first leads", async p => {
  await p.locator("#start-offer").selectOption("websites"); await p.locator("#start-industry").fill("plumber"); await p.locator("#start-state").selectOption("TX"); await p.locator("#start-city").fill("Houston");
  await p.getByRole("button", { name: "Continue" }).click(); await expectText(p, "8 businesses exist", 60000);
  await p.getByRole("button", { name: "Get my first 8 leads" }).click(); await expectText(p, "8 leads delivered", 90000);
  await p.goto(BASE + "/leads"); await settle(p); await expectText(p, "Houston plumber No"); await p.screenshot({ path: `${SHOTS}/signup-first-leads.png` });
});
await step(N, "signing up with an address that has an account looks the same and changes nothing", async p => {
  const x = await N.b.newContext(); const q = await x.newPage();
  await q.goto(BASE + "/signup"); await q.fill("#signup-email", seed.client_email); await q.fill("#signup-password", PW1); await q.getByRole("button", { name: "Create account" }).click(); await q.waitForURL(/verify-email/, { timeout: 15000 });
  await q.fill("#verify-email-code", await codeFor(seed.client_email)); await q.getByRole("button", { name: "Verify email" }).click(); await expectText(q, "already have an account. Sign in"); await x.close();
  if (!(await auth("token?grant_type=password", { email: seed.client_email, password: seed.password })).ok) throw new Error("the owner's password changed");
});
await step(N, "password reset by the emailed link, then sign in with the new password", async p => {
  const x = await N.b.newContext(); const q = await x.newPage();
  await q.goto(BASE + "/forgot-password"); await q.fill("#forgot-email", NEW); await q.getByRole("button", { name: "Send reset link" }).click(); await expectText(q, "a reset link is on its way");
  await q.goto((await inbox(NEW)).find(m => /Reset/.test(m.subject)).text); await q.fill("#reset-password", PW2); await q.fill("#reset-confirm", PW2); await q.getByRole("button", { name: "Save new password" }).click();
  await q.waitForURL(/login\?reset=1/, { timeout: 15000 }); await login(q, "/login", NEW, PW2); await q.waitForURL(/dashboard/, { timeout: 20000 }); await x.close();
});
await step(N, "a brand-new teammate accepts an invite and joins that workspace", async p => {
  const mate = "mate@fresh-agency.test", token = "journey-" + Date.now(); const [m] = await rest(`tenant_members?email=eq.${NEW}&select=tenant_id`);
  const made = await fetch(process.env.SUPABASE_URL + "/rest/v1/tenant_invites", { method: "POST", headers: { ...SVC, "Content-Type": "application/json" }, body: JSON.stringify({ tenant_id: m.tenant_id, email: mate, role: "member", token, status: "pending", expires_at: new Date(Date.now() + 864e5).toISOString() }) }); if (!made.ok) throw new Error(await made.text());
  const x = await N.b.newContext(); const q = await x.newPage();
  await q.goto(`${BASE}/accept-invite?token=${token}`); await q.fill("#invite-full-name", "New Mate"); await q.fill("#invite-email", mate); await q.fill("#invite-password", PW1); await q.getByRole("button", { name: "Join workspace" }).click(); await q.waitForURL(/verify-email/, { timeout: 15000 });
  await q.fill("#verify-email-code", await codeFor(mate)); await q.getByRole("button", { name: "Verify email" }).click(); await q.waitForURL(/dashboard/, { timeout: 30000 }); await settle(q); await x.close();
  const rows = await rest(`tenant_members?email=eq.${mate}&select=tenant_id,role,status`); if (rows.length !== 1 || rows[0].tenant_id !== m.tenant_id || rows[0].status !== "active" || rows[0].role !== "member") throw new Error(JSON.stringify(rows));
});
await N.b.close();

// ------------------------------------------------------------------ CLIENT
const C = await open("client");
await step(C, "login rejects a wrong password and stays on the login page", async p => {
  await login(p, "/login", seed.client_email, "wrong-password-1"); await p.waitForTimeout(2500);
  if (!p.url().includes("/login")) throw new Error("left login page with a bad password");
  if (!/invalid|incorrect|failed|wrong/i.test(await p.locator("body").innerText())) throw new Error("no error message shown");
});
await step(C, "login succeeds and lands on the dashboard", async p => { await login(p, "/login", seed.client_email, seed.password); await p.waitForURL(/dashboard/, { timeout: 20000 }); await expectText(p, "Browser Agency"); await p.screenshot({ path: `${SHOTS}/client-dashboard.png` }); });
if (R.at(-1).status === "FAIL") { console.log("FAIL login does not work, nothing else can be checked: " + R.at(-1).error); console.log("SUMMARY 0 pass 1 fail"); process.exit(1); }
await step(C, "leads page lists the delivered leads", async p => { await p.goto(BASE + "/leads"); await settle(p); await expectText(p, "Austin Bright Dental"); await expectText(p, "Dallas Dental Care"); await p.screenshot({ path: `${SHOTS}/client-leads.png` }); });
await step(C, "smart search understands plain English and filters the list", async p => {
  await p.getByRole("button", { name: "Smart search" }).click();
  await p.getByLabel("Search leads").fill("hot dental in Austin with email"); await expectText(p, "Understood as", 15000); await settle(p);
  const body = await p.locator("body").innerText();
  if (!body.includes("Austin Bright Dental")) throw new Error("expected lead missing"); if (body.includes("Dallas Dental Care") || body.includes("Austin Iron Gym")) throw new Error("filter did not exclude other leads");
  await p.screenshot({ path: `${SHOTS}/client-smart-search.png` });
  await p.getByRole("button", { name: "Alert me about new matches" }).click(); await expectText(p, "Saved.", 8000);
  const saved = await rest(`saved_views?tenant_id=eq.${seed.tenant_id}&entity=eq.smart_search&select=name`); if (saved.length !== 1) throw new Error("saved search not stored");
});
await step(C, "lead lifecycle board shows leads and a card can be dragged to another stage", async p => {
  await p.goto(BASE + "/pipeline"); await settle(p); await expectText(p, "Austin Bright Dental");
  await p.screenshot({ path: `${SHOTS}/client-pipeline.png` });
  const card = p.getByText("Austin Bright Dental", { exact: false }).first();
  const cols = await p.locator("[data-stage], [data-column], section[aria-label], [role=list]").count();
  const target = p.getByText(/^Contacted/i).first();
  await card.dragTo(target, { timeout: 8000 }); await p.waitForTimeout(1500);
  const rows = await rest(`lead_assignments?id=eq.${seed.lead_bright}&select=stage_slug`);
  if (rows[0]?.stage_slug === "new") throw new Error(`drag did not change the stage (columns detected: ${cols}, stage still new)`);
});
await step(C, "create a company from the form and see it in the list", async p => {
  await p.goto(BASE + "/companies"); await settle(p); await p.getByText("New company", { exact: true }).first().click();
  const form = p.locator("form").filter({ has: p.locator('input[placeholder="acme.com"]') }); await form.locator("input").first().fill("Journey Dental Co");
  await form.locator('input[placeholder="acme.com"]').fill("journeydental.test"); await p.getByRole("button", { name: "Create company" }).last().click(); await settle(p);
  await expectText(p, "Journey Dental Co"); const rows = await rest("companies?name=eq.Journey Dental Co&select=domain"); if (rows[0]?.domain !== "journeydental.test") throw new Error("company not saved correctly: " + JSON.stringify(rows));
});
await step(C, "duplicates page finds a duplicate account and merges it", async p => {
  await fetch(process.env.SUPABASE_URL + "/rest/v1/companies", { method: "POST", headers: { ...SVC, "Content-Type": "application/json" }, body: JSON.stringify({ tenant_id: seed.tenant_id, name: "JOURNEY DENTAL LLC", website: "https://www.journeydental.test", domain: null }) });
  await p.goto(BASE + "/duplicates"); await settle(p); await expectText(p, "matched on");
  await p.getByRole("button", { name: /Merge into kept record/ }).first().click(); await expectText(p, "Merged.", 10000);
  const rows = await rest(`companies?tenant_id=eq.${seed.tenant_id}&name=ilike.*journey dental*&select=id`); if (rows.length !== 1) throw new Error("expected 1 company after merge, got " + rows.length);
});
await step(C, "create a deal from the form", async p => {
  await p.goto(BASE + "/deals"); await settle(p); await p.getByText("New deal", { exact: true }).first().click();
  const form = p.locator("form").filter({ has: p.locator('input[type="number"]') }); await form.locator("input").first().fill("Journey retainer"); await form.locator('input[type="number"]').first().fill("4200");
  await form.locator('button[type="submit"], button:has-text("Save"), button:has-text("Create")').first().click(); await settle(p); await expectText(p, "Journey retainer");
});
await step(C, "import a CSV: preview then run, rows land in the CRM", async p => {
  fs.writeFileSync("/tmp/journey.csv", "name,domain,city\nImport One,importone.test,Austin\nImport Two,importtwo.test,Dallas\n");
  await p.goto(BASE + "/import"); await settle(p); await p.setInputFiles("#import-csv-file", "/tmp/journey.csv"); await p.getByRole("button", { name: "Preview" }).click(); await expectText(p, "Import One");
  await p.getByRole("button", { name: /^Import/ }).first().click(); await p.waitForTimeout(8000);
  const rows = await rest(`companies?tenant_id=eq.${seed.tenant_id}&name=like.Import*&select=name`); if (rows.length !== 2) throw new Error("expected 2 imported companies, got " + rows.length);
});
await step(C, "request new opportunities (discovery request)", async p => {
  await p.goto(BASE + "/search"); await settle(p); const ins = p.locator("main input"); await ins.nth(0).fill("physiotherapy clinic"); await ins.nth(1).fill("Austin, TX");
  await p.getByRole("button", { name: /Request opportunities/ }).first().click(); await p.waitForTimeout(2500);
  const rows = await rest(`discovery_requests?tenant_id=eq.${seed.tenant_id}&select=vertical,status`); if (!rows.some(r => /physio/i.test(r.vertical) && r.status !== "pending_approval")) throw new Error("request did not start by itself: " + JSON.stringify(rows));
  // On the Managed plan the same request waits for an operator; the admin journey below approves it.
  const plan = (value) => fetch(`${process.env.SUPABASE_URL}/rest/v1/tenants?id=eq.${seed.tenant_id}`, { method: "PATCH", headers: { ...SVC, "Content-Type": "application/json" }, body: JSON.stringify({ plan: value }) });
  await plan("managed"); await p.goto(BASE + "/search"); await settle(p); await ins.nth(0).fill("optician"); await ins.nth(1).fill("Austin, TX");
  await p.getByRole("button", { name: /Request opportunities/ }).first().click(); await expectText(p, "our team", 10000); await plan("growth");
});
await step(C, "a failed run is explained in words, not code", async p => {
  const url = "**/discovery-requests/*/status";
  await p.route(url, r => r.fulfill({ contentType: "application/json", body: JSON.stringify({ status: "failed", terminal_reason: "run_board_unavailable", reason_code: "run_board_unavailable", reuse: { stale_count: 0, reused_count: 0 } }) }));
  try {
    await p.goto(BASE + "/growth"); await settle(p);
    const card = p.getByRole("status", { name: "Latest discovery run" }); await card.waitFor({ timeout: 15000 });
    const text = await card.innerText();
    if (/\{"|\b[a-z]+_[a-z_]+\b/.test(text)) throw new Error("code text in the run panel: " + text.slice(0, 200));
    for (const words of ["This run did not finish", "stale count 0", "run board unavailable"]) if (!text.includes(words)) throw new Error("missing: " + words);
    await card.screenshot({ path: `${SHOTS}/run-panel-failed.png`, animations: "disabled" });
  } finally { await p.unroute(url); }
});
await step(C, "plays: create a signal play from the builder and see it listed", async p => {
  await p.goto(BASE + "/plays"); await settle(p); await p.getByLabel("Name (optional)").fill("Redesign follow-up"); await p.getByRole("button", { name: "Create play" }).click(); await expectText(p, "Play created and active.", 10000);
  await expectText(p, "Redesign follow-up"); const rows = await rest(`workflow_definitions?tenant_id=eq.${seed.tenant_id}&trigger_type=eq.lead.signal_detected&select=name,enabled`); if (!rows.some(r => r.name === "Redesign follow-up" && r.enabled)) throw new Error("play not stored");
});
await step(C, "lead drawer: data quality, outreach drafts and website check all respond", async p => {
  await p.goto(BASE + "/leads"); await settle(p); await p.getByText("Open", { exact: true }).first().click(); await p.waitForURL(/\/leads\/[0-9a-f-]{36}/, { timeout: 15000 }); await settle(p); await p.getByRole("button", { name: "Data quality" }).click(); await expectText(p, "confidence", 10000);
  await p.getByRole("button", { name: "Draft outreach" }).click(); await expectText(p, "Drafts only", 10000); const body = await p.locator("body").innerText(); if (!/unsubscribe/i.test(body)) throw new Error("draft is missing the unsubscribe footer");
  await p.screenshot({ path: `${SHOTS}/client-lead-intel.png` });
  await p.getByRole("button", { name: "Check website for changes" }).click(); await p.waitForTimeout(6000); const t = await p.locator("body").innerText(); if (/Internal server error|Traceback/i.test(t)) throw new Error("raw server error shown");
});
await step(C, "accounts: buying committee shows roles for an account", async p => {
  const co = (await rest(`companies?tenant_id=eq.${seed.tenant_id}&name=eq.Journey Dental Co&select=id`))[0]; const hdr = { ...SVC, "Content-Type": "application/json" };
  for (const [n, ti, em] of [["Pat Owner", "Owner", "pat@journeydental.test"], ["Rae Desk", "Front Desk Receptionist", null]]) await fetch(process.env.SUPABASE_URL + "/rest/v1/contacts", { method: "POST", headers: hdr, body: JSON.stringify({ tenant_id: seed.tenant_id, company_id: co.id, full_name: n, title: ti, email: em }) });
  await p.goto(BASE + "/companies"); await settle(p); await p.getByLabel(/Show activity timeline for Journey Dental Co/).click(); await expectText(p, "Buying committee", 10000); await expectText(p, "Pat Owner"); await p.screenshot({ path: `${SHOTS}/client-committee.png` });
});
await step(C, "billing and top bar show both kinds of lead", async p => {
  await p.goto(BASE + "/settings/billing"); await settle(p); await expectText(p, "List leads this month"); await expectText(p, "Verified leads this month");
  await p.screenshot({ path: `${SHOTS}/client-billing.png` });
});
await step(C, "billing: buy extra leads opens the payment page; a paid pack shows in the quota and the history", async p => {
  await p.goto(BASE + "/settings/billing"); await settle(p); await expectText(p, "Extra leads", 10000);
  await p.route(/rzp\.test/, r => r.fulfill({ contentType: "text/html", body: "Payment page" }));  // the provider's page is not on this machine
  await p.getByRole("button", { name: "Buy 100 verified leads: UPI or card (India)" }).click(); await p.waitForURL(/rzp\.test\/plink_/, { timeout: 15000 });
  const id = p.url().split("/").pop(); await fetch(process.env.RAZORPAY_API_BASE + "/__set", { method: "POST", body: JSON.stringify({ id, status: "paid" }) });
  const body = JSON.stringify({ event: "payment_link.paid", payload: { payment_link: { entity: { id } } } }); const sig = (await import("node:crypto")).createHmac("sha256", "rzp_whsec_local").update(body).digest("hex");
  const r = await fetch(process.env.API_URL + "/billing/webhook/razorpay", { method: "POST", body, headers: { "x-razorpay-signature": sig } }); if (!r.ok) throw new Error("webhook " + r.status);
  await p.goto(BASE + "/settings/billing"); await settle(p); await expectText(p, "/ 600", 10000); await expectText(p, "100 verified leads", 10000); await p.screenshot({ path: `${SHOTS}/client-billing.png`, fullPage: true });
});
await step(C, "clients: add a client workspace, change its share, invite the client, make a report", async p => {
  await p.goto(BASE + "/settings/clients"); await settle(p);
  await p.getByLabel("Name").fill("Smile Client"); await p.getByLabel("List leads a month", { exact: true }).fill("50"); await p.getByLabel("Verified leads a month", { exact: true }).fill("20");
  await p.getByRole("button", { name: "Add client" }).click(); await expectText(p, "Client workspace created");
  await p.getByLabel("Verified leads a month for Smile Client").fill("30"); await p.getByRole("button", { name: "Save" }).click(); await expectText(p, "now has 50 list, 30 verified and 0 proven");
  const child = (await rest(`tenants?parent_tenant_id=eq.${seed.tenant_id}&select=leads_per_month_limit,list_leads_per_month_limit`))[0];
  if (child.leads_per_month_limit !== 30 || child.list_leads_per_month_limit !== 50) throw new Error(JSON.stringify(child));
  await p.getByLabel("Verified leads a month for Smile Client").fill("999999"); await p.getByRole("button", { name: "Save" }).click(); await expectText(p, "free to give away");
  await p.getByRole("button", { name: "Report" }).click(); await expectText(p, "Report for Smile Client is ready");
  const link = await p.getByLabel("Link to share").inputValue(); const r = await fetch(link); if (r.status !== 200 || !(await r.text()).includes("Smile Client")) throw new Error("report link does not open: " + link + " " + r.status);
  await p.screenshot({ path: `${SHOTS}/client-clients.png` });
});
await step(C, "pricing: choosing a paid plan reaches Stripe checkout (stand-in)", async p => {
  await p.goto(BASE + "/pricing"); await settle(p);
  await p.getByRole("button", { name: "Choose Enriched" }).click(); await p.waitForURL(/\/checkout/, { timeout: 15000 }); await settle(p);
  await p.route(/stripe\.test/, r => r.fulfill({ contentType: "text/html", body: "Payment page" }));  // the provider's page is not on this machine
  const resp = p.waitForResponse(r => r.url().includes("/create-checkout-session"), { timeout: 20000 });
  await p.getByRole("button", { name: /Continue to secure payment|^Pay with Card$/ }).click(); const r = await resp;  // two ways to pay show one button each
  if (r.status() !== 200) throw new Error("checkout session request returned " + r.status());
  await p.waitForTimeout(1500);
});
await step(C, "live update: a lead delivered while the page is open appears without a manual refresh (Realtime server is absent, so this exercises the polling fallback)", async p => {
  await p.goto(BASE + "/leads"); await settle(p);
  const hdr = { ...SVC, "Content-Type": "application/json", Prefer: "return=representation" };
  const g = await (await fetch(process.env.SUPABASE_URL + "/rest/v1/leads_global", { method: "POST", headers: hdr, body: JSON.stringify({ name: "Live Arrival Dental", city: "Austin", state: "TX", category: "dental", fingerprint: "live" + Date.now() }) })).json();
  await fetch(process.env.SUPABASE_URL + "/rest/v1/lead_assignments", { method: "POST", headers: hdr, body: JSON.stringify({ tenant_id: seed.tenant_id, lead_id: g[0].id, vertical: "dental", status: "new", tier: "B", delivered_at: new Date().toISOString() }) });
  await p.getByText("Live Arrival Dental").first().waitFor({ timeout: 60000 });
});
await step(C, "invite a teammate", async p => { await p.goto(BASE + "/team"); await settle(p); await p.getByPlaceholder("email@company.com").fill("mate@leadx.test"); await p.getByRole("button", { name: "Send invite" }).click(); await expectText(p, "mate@leadx.test", 10000); });
await step(C, "client cannot open admin pages", async p => { await p.goto(BASE + "/admin/tenants"); await p.waitForTimeout(2500); const body = await p.locator("body").innerText(); if (/Browser Agency/.test(body) && /Tenants|Clients/i.test(body) && p.url().includes("/admin/tenants")) throw new Error("admin tenants page rendered for a client"); });
const pick = async (p, id, city) => { await p.fill(`#${id}-industry`, "dentist"); await p.selectOption(`#${id}-state`, "TX"); await p.fill(`#${id}-city`, city); };
await step(C, "first leads: say who, see how many exist, get them, then every week", async p => {
  await p.goto(BASE + "/onboarding"); await settle(p); await p.selectOption("#start-offer", "websites"); await pick(p, "start", "Austin");
  await p.getByRole("button", { name: "Continue" }).click(); await expectText(p, "40 businesses exist", 30000); await p.screenshot({ path: `${SHOTS}/client-onboarding-count.png` });
  await p.getByRole("button", { name: "Get my first 40 leads" }).click(); await expectText(p, "40 leads delivered", 90000); await expectText(p, "Austin dentist No"); await p.screenshot({ path: `${SHOTS}/client-onboarding-done.png` });
  await p.getByRole("button", { name: "Send me new leads every week" }).click(); await expectText(p, "See automatic leads", 20000);
});
await step(C, "automatic leads: add a target, a used-up area offers places nearby, pause and remove", async p => {
  await p.goto(BASE + "/automatic"); await settle(p); await pick(p, "auto", "Round Rock"); await p.fill("#auto-amount", "50");
  await p.getByRole("button", { name: "Start automatic leads" }).click(); await expectText(p, "Only 12 new businesses matched", 90000);
  await p.getByRole("button", { name: "Show more places and related industries" }).first().click(); await p.getByRole("button", { name: /^Austin, TX/ }).waitFor({ timeout: 60000 });
  await p.screenshot({ path: `${SHOTS}/client-automatic.png`, fullPage: true });
  await p.getByRole("button", { name: /^Austin, TX/ }).click(); if (await p.inputValue("#auto-city") !== "Austin") throw new Error("the suggestion did not fill the form");
  const row = p.locator("li").filter({ hasText: "Round Rock" }); await row.getByRole("button", { name: "Pause" }).click(); await row.getByText("Paused", { exact: true }).waitFor({ timeout: 10000 });
  await row.getByRole("button", { name: /^Remove/ }).click(); await expectText(p, "Removed."); if (await p.locator("li").filter({ hasText: "Round Rock" }).count()) throw new Error("target still listed");
});
await step(C, "team: give new leads in turn", async p => {
  await p.goto(BASE + "/team"); await settle(p); await p.getByLabel(/Give new leads to the team in turn/).check(); await expectText(p, "New leads now go to your team in turn.");
  const t = await rest(`tenants?id=eq.${seed.tenant_id}&select=assign_in_turn`); if (t[0].assign_in_turn !== true) throw new Error("not saved"); await p.screenshot({ path: `${SHOTS}/client-team.png` });
  await p.getByLabel(/Give new leads to the team in turn/).uncheck(); await expectText(p, "New leads now stay unassigned.");
});
await step(C, "sign out ends the session; protected pages bounce to login", async p => {
  await p.goto(BASE + "/dashboard"); await settle(p); await p.getByText("Sign out", { exact: true }).first().click(); await p.waitForURL(/login|\/$/, { timeout: 10000 });
  await p.goto(BASE + "/leads"); await p.waitForTimeout(2000); if (!/login/.test(p.url())) throw new Error("still authenticated after sign out: " + p.url());
});
await C.b.close();

// ------------------------------------------------------------------ ADMIN
const A = await open("admin");
await step(A, "admin login rejects wrong password", async p => { await login(p, "/admin/login", seed.admin_email, "nope-nope-nope"); await p.waitForTimeout(2500); if (!p.url().includes("login")) throw new Error("left login with bad password"); });
await step(A, "admin login succeeds", async p => { await login(p, "/admin/login", seed.admin_email, seed.password); await p.waitForURL(u => !u.pathname.includes("login"), { timeout: 20000 }); await settle(p); await p.screenshot({ path: `${SHOTS}/admin-dashboard.png` }); });
await step(A, "admin sees the client workspace in Tenants", async p => { await p.goto(BASE + "/admin/tenants"); await settle(p); await expectText(p, "Browser Agency"); await p.screenshot({ path: `${SHOTS}/admin-tenants.png` }); });
await step(A, "admin sees the client's opportunity request and can approve it", async p => {
  await p.goto(BASE + "/admin/leads"); await settle(p); const found = await p.getByText(/optician/i).first().isVisible().catch(() => false);
  if (!found) { await p.goto(BASE + "/admin/search"); await settle(p); await expectText(p, "optician", 8000); }
  await p.screenshot({ path: `${SHOTS}/admin-requests.png` });
  await p.getByRole("button", { name: /Approve/ }).first().click(); await p.waitForTimeout(2500);
  const rows = await rest(`discovery_requests?tenant_id=eq.${seed.tenant_id}&vertical=eq.optician&select=status`); if (!rows.some(r => /approved|queued|running|completed/i.test(r.status))) throw new Error("request not approved: " + JSON.stringify(rows));
});
await step(A, "admin jobs, runs and scale pages render", async p => { for (const x of ["jobs", "runs", "scale", "usage", "health", "security"]) { await p.goto(BASE + "/admin/" + x); await settle(p); await p.waitForTimeout(300); } await p.screenshot({ path: `${SHOTS}/admin-security.png` }); });
await step(A, "support view: see the customer's portal read-only, then stop", async p => {
  await p.goto(BASE + "/admin/tenants/" + seed.tenant_id); await settle(p);
  await p.getByLabel("Reason").fill("Ticket 9: check the lead list"); await p.getByRole("button", { name: "Open read-only" }).click();
  await p.waitForURL(/dashboard/, { timeout: 20000 }); await expectText(p, "Support view of Browser Agency", 15000);
  await p.goto(BASE + "/leads"); await settle(p); await expectText(p, "Austin Bright Dental"); await p.screenshot({ path: `${SHOTS}/support-view.png` });
  await p.getByRole("button", { name: "Stop viewing" }).click(); await p.waitForURL(/admin\/tenants/, { timeout: 15000 });
  const rows = await rest(`support_views?tenant_id=eq.${seed.tenant_id}&select=reason,ended_at`); if (rows.length !== 1 || !rows[0].ended_at) throw new Error("view not ended");
});
await step(A, "admin sign out", async p => { await p.goto(BASE + "/admin"); await settle(p); await p.getByText(/Sign out/i).first().click(); await p.waitForTimeout(2000); await p.goto(BASE + "/admin/tenants"); await p.waitForTimeout(2000); if (!p.url().includes("login")) throw new Error("admin still signed in: " + p.url()); });
await A.b.close();
// ---- booking pages: the guest confirms from the mail; shared addresses can be replaced ----
const G = await open("guest");
const patch = (path, body) => fetch(`${process.env.SUPABASE_URL}/rest/v1/${path}`, { method: "PATCH", headers: { ...SVC, "Content-Type": "application/json" }, body: JSON.stringify(body) });
const meeting = (await rest(`leadx_booking_types?tenant_id=eq.${seed.tenant_id}&select=id`))[0].id;
const PHONE = { width: 390, height: 844 }, WIDE = { width: 1360, height: 900 };
const snap = (p, name) => p.screenshot({ path: `${SHOTS}/booking-${name}.png`, fullPage: true, animations: "disabled" });
const shot = async (p, name) => { await snap(p, name); await p.setViewportSize(PHONE); await snap(p, name + "-phone");
  const wide = await p.evaluate(() => document.documentElement.scrollWidth > window.innerWidth + 2); await p.setViewportSize(WIDE); if (wide) throw new Error(name + " scrolls sideways on a phone"); };
const times = (p) => p.locator(".card-pad button[aria-pressed]");
const book = async (p, email) => { await p.goto(`${BASE}/book/${meeting}`); await times(p).first().waitFor({ timeout: 15000 }); await times(p).first().click();
  await p.getByLabel("Your name").fill("Gail Guest"); await p.getByLabel("Email").fill(email); await p.getByRole("button", { name: "Book this time" }).click(); await expectText(p, "check your mail"); };
const linkFor = async (email) => { const m = (await inbox(email)).find(x => /^Confirm your meeting/.test(x.subject)); if (!m) throw new Error("no confirmation mail for " + email); return m.text.match(/https?:\/\/\S+\?confirm=[0-9a-f]+/)[0]; };
let first = "";
await step(G, "guest books a time and is told to confirm from their mail", async p => {
  await book(p, "gail@guest.test"); await shot(p, "check-mail"); first = await linkFor("gail@guest.test");
  const rows = await rest(`leadx_bookings?guest_email=eq.gail@guest.test&select=status`); if (rows[0]?.status !== "pending") throw new Error("not held: " + JSON.stringify(rows));
});
await step(G, "the mailed link shows the held time, and the button confirms it", async p => {
  await p.goto(first); await expectText(p, "held for you"); await shot(p, "confirm");
  await p.getByRole("button", { name: "Confirm this meeting" }).click(); await expectText(p, "Booked for"); await shot(p, "booked");
  if (!(await inbox("gail@guest.test")).some(x => /^Booked/.test(x.subject))) throw new Error("no 'Booked' mail");
});
await step(G, "a used link shows the meeting, with no second confirm button", async p => {
  await p.goto(first); await expectText(p, "Booked for"); if (await p.getByRole("button", { name: "Confirm this meeting" }).count()) throw new Error("confirm button still shown");
});
await step(G, "guest moves the meeting, then cancels it", async p => {
  await p.goto(first); await p.getByRole("button", { name: "Change the time" }).click(); await times(p).nth(3).waitFor({ timeout: 15000 }); await times(p).nth(3).click();
  await p.getByRole("button", { name: /^Move to/ }).click(); await p.getByRole("button", { name: /^Move to/ }).waitFor({ state: "detached", timeout: 15000 }); await expectText(p, "Booked for"); await shot(p, "moved");
  await p.getByRole("button", { name: "Cancel the meeting" }).click(); await expectText(p, "This meeting is cancelled"); await shot(p, "cancelled");
});
await step(G, "a hold older than 30 minutes cannot be confirmed, and the page says so", async p => {
  await book(p, "late@guest.test"); const link = await linkFor("late@guest.test");
  await patch("leadx_bookings?guest_email=eq.late@guest.test", { created_at: new Date(Date.now() - 31 * 60000).toISOString() });
  await p.goto(link); await p.getByRole("button", { name: "Confirm this meeting" }).click(); await expectText(p, "This hold has ended"); await p.getByRole("link", { name: "Book another time" }).waitFor({ timeout: 5000 });
  if (await p.getByRole("button", { name: "Confirm this meeting" }).count()) throw new Error("a dead confirm button is still shown"); await shot(p, "lapsed");
});
const H = await open("client"); await login(H.page, "/login", seed.client_email, seed.password); await H.page.waitForURL(/dashboard/, { timeout: 20000 });
const status = async (p, path) => (await p.request.get(`${BASE}/backend${path}`)).status();
await step(H, "calendar: a new calendar address stops the old one", async p => {
  const feed = async () => (await (await p.request.get(`${BASE}/backend/crm/${seed.tenant_id}/booking-types`)).json()).feed_path;
  await p.goto(BASE + "/calendar"); await settle(p); const old = await feed(); await shot(p, "calendar-panel");
  await p.getByRole("button", { name: "Make a new address" }).click(); await p.waitForTimeout(1500); const now = await feed();
  if (now === old) throw new Error("address did not change"); if (await status(p, old) !== 404) throw new Error("old address still works"); if (await status(p, now) !== 200) throw new Error("new address does not work");
});
await step(H, "growth: a new form link stops the old one", async p => {
  await p.goto(BASE + "/growth"); await settle(p); const open = p.getByRole("link", { name: "Open the form" }); const old = await open.getAttribute("href"); await shot(p, "form-panel");
  await p.getByRole("button", { name: "Make a new link" }).click(); await p.waitForTimeout(1500); const now = await open.getAttribute("href");
  if (now === old) throw new Error("link did not change"); const api = (href) => "/public/form/" + href.split("/f/")[1];
  if (await status(p, api(old)) !== 404) throw new Error("old link still works"); if (await status(p, api(now)) !== 200) throw new Error("new link does not work");
});
await step(H, "own domain: add it, prove it with DNS, send a test, remove it", async p => {
  await p.goto(BASE + "/settings/email"); await settle(p);
  await p.locator("#email-domain").fill("agency-mail.test"); await p.locator("#email-from_name").fill("Sam at Browser Agency"); await p.locator("#email-from_email").fill("sam@agency-mail.test");
  await p.getByRole("button", { name: "Connect domain" }).click(); await expectText(p, "_acelune.agency-mail.test"); await expectText(p, "Missing");
  if (!(await p.getByRole("button", { name: "Send me a test" }).isDisabled())) throw new Error("a test can be sent before the domain is proven");
  await shot(p, "domain-records");
  const rows = await rest(`tenant_email_settings?tenant_id=eq.${seed.tenant_id}&select=dns_records`);
  const records = {}; for (const r of rows[0].dns_records) records[r.name] = [r.value];
  fs.writeFileSync(process.env.LEADX_DNS_FIXTURE, JSON.stringify(records));
  await p.getByRole("button", { name: "Check now" }).click(); await expectText(p, "Your domain is verified and ready."); await shot(p, "domain-verified");
  await p.getByRole("button", { name: "Send me a test" }).click(); await expectText(p, `Test sent to ${seed.client_email}`);
  const mail = (await (await fetch(`${process.env.SES_API_BASE}/__inbox/${encodeURIComponent(seed.client_email)}`)).json())[0];
  if (!mail || !mail.FromEmailAddress.includes("sam@agency-mail.test") || mail.TenantName !== `leadx-${seed.tenant_id}`) throw new Error("test mail: " + JSON.stringify(mail));
  await p.getByRole("button", { name: "Remove domain" }).click(); await p.getByRole("alertdialog").getByRole("button", { name: "Remove domain" }).click(); await expectText(p, "Domain removed.");
});
await G.b.close(); await H.b.close();
fs.writeFileSync(process.env.JOURNEY_OUT || "browser_journeys.json", JSON.stringify(R, null, 1));
for (const r of R) console.log(`${r.status} [${r.role}] ${r.step}${r.error ? "  -> " + r.error : ""}`);
console.log("SUMMARY", R.filter(r => r.status === "PASS").length, "pass", R.filter(r => r.status === "FAIL").length, "fail");
