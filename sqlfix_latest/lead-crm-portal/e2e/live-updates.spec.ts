import { createServer, type Server } from "node:http";
import { test, expect, type Page } from "@playwright/test";
import { installPortalApiMocks, SYNTHETIC_TENANT_ID as T } from "./fixtures/portal-mocks";

// Needs a portal built and started with NEXT_PUBLIC_SUPABASE_URL=http://127.0.0.1:54399, any anon key and local auth off.
// This file plays the auth server on that port and mocks the socket.
const base = process.env.LEADX_E2E_LIVE_URL;
test.skip(!base, "Set LEADX_E2E_LIVE_URL to a portal built as described above");

let auth: Server;
let authCalls = 0;
test.describe.configure({ mode: "serial" });
test.beforeAll(async () => {
  auth = createServer((_req, res) => { authCalls += 1; res.setHeader("content-type", "application/json"); res.end("{}"); });
  await new Promise<void>((done) => auth.listen(54399, "127.0.0.1", done));
});
test.afterAll(() => { auth?.close(); });

const deal = (id: string, title: string) => ({ id, tenant_id: T, title, stage_id: "s1", status: "open", value: 100, currency: "USD" });

async function openDeals(page: Page) {
  const state = { deals: [deal("d1", "First deal")], reads: 0, tokens: [] as unknown[], send: (_table: string) => {} };
  await page.routeWebSocket(/realtime\/v1\/websocket/, (ws) => {
    ws.onMessage((raw) => {
      if (typeof raw !== "string") return;
      const data = JSON.parse(raw);
      const list = Array.isArray(data);
      const [joinRef, ref, topic, event, payload] = list ? data : [data.join_ref, data.ref, data.topic, data.event, data.payload];
      const pack = (r: unknown, e: string, p: unknown) => JSON.stringify(list ? [joinRef, r, topic, e, p] : { join_ref: joinRef, ref: r, topic, event: e, payload: p });
      if (event === "phx_join") {
        state.tokens.push(payload.access_token);
        state.send = (table) => ws.send(pack(null, "broadcast", { type: "broadcast", event: "crm_change", payload: { table, event: "update" } }));
      }
      if (["phx_join", "heartbeat", "phx_leave", "access_token"].includes(event)) ws.send(pack(ref, "phx_reply", { status: "ok", response: {} }));
    });
  });
  await installPortalApiMocks(page, {
    onRequest: (path) => {
      if (path === "/auth/session/live-token") return { body: { token: "synthetic.live.token", expires_at: Math.floor(Date.now() / 1000) + 3600 } };
      if (path === `/crm/${T}/deal-stages`) return { body: { stages: [{ id: "s1", name: "New", slug: "new", position: 0 }] } };
      if (path === `/crm/${T}/deals`) { state.reads += 1; return { body: { total: state.deals.length, deals: state.deals } }; }
      return undefined;
    },
  });
  // A fresh load: the browser has only cookies and no in-memory login, as after every page reload.
  await page.context().addCookies([{ name: "leadx_session", value: "synthetic", url: base! }]);
  await page.goto(`${base}/deals`);
  await expect(page.getByText("First deal").first()).toBeVisible();
  await expect(page.getByRole("status", { name: /realtime.*Live/ })).toBeVisible();
  return state;
}

test("another user's change appears without a reload, even inside a burst of other changes", async ({ page }) => {
  const state = await openDeals(page);
  expect(state.tokens).toContain("synthetic.live.token");
  state.deals.push(deal("d2", "Deal from a colleague"));
  for (const table of ["jobs", "deals", "agent_runs"]) state.send(table);
  await expect(page.getByText("Deal from a colleague").first()).toBeVisible({ timeout: 4000 });
});

test("a steady stream of changes refreshes at a bounded rate instead of never or on every change", async ({ page }) => {
  const state = await openDeals(page);
  const before = state.reads;
  for (let i = 0; i < 60; i += 1) { state.send("deals"); await page.waitForTimeout(100); }
  const refreshes = state.reads - before;
  expect(refreshes).toBeGreaterThanOrEqual(2);
  expect(refreshes).toBeLessThanOrEqual(4);
});

test("page changes do not ask the auth server again", async ({ page }) => {
  await openDeals(page);
  const before = authCalls;
  for (const path of ["/contacts", "/companies", "/deals"]) await page.goto(`${base}${path}`);
  expect(authCalls - before).toBe(0);
});
