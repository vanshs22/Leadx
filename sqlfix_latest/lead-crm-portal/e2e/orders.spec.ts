import { test, expect } from "@playwright/test";
import { installPortalApiMocks, SYNTHETIC_TENANT_ID as T } from "./fixtures/portal-mocks";

// Needs the same portal build as live-updates.spec.ts.
const portal = process.env.LEADX_E2E_LIVE_URL;
test.skip(!portal, "Set LEADX_E2E_LIVE_URL to a portal built as described in live-updates.spec.ts");

const base = { id: "o1", vertical: "dentist", country: "US", region: null, city: null, require_contact: "any", requested: 500, fill_in: true, fill_done: false, error: null,
  created_at: "2026-12-01T00:00:00Z", found: 0, delivered: 0, rejected: 0, already_yours: 0, waiting: 0, filled_in: 0, with_website: 0, reasons: {}, adds_up: true, short_by: 500, status: "finding" };

test("count, order, live progress and receipt", async ({ page, context }) => {
  let counts = 0;
  let orders: object[] = [];
  await page.route("http://127.0.0.1:54399/**", (route) => route.fulfill({ json: {} }));
  await installPortalApiMocks(page, {
    onRequest: (path) => {
      if (path === `/crm/${T}/bulk-orders/count`) return { body: ++counts === 1 ? { status: "counting" } : { status: "ready", total: 700, phone: 650, email: 200, website: 600, quota_left: 300 } };
      if (path === `/crm/${T}/bulk-orders`) return { body: orders.length ? { ...base, orders } : { orders } };
      return undefined;
    },
  });
  await context.addCookies([{ name: "leadx_session", value: "synthetic", url: portal! }]);
  await page.goto(`${portal}/orders`);
  await expect(page.getByText("No orders yet")).toBeVisible();
  await page.getByLabel("Industry").fill("dentist");
  await page.getByRole("button", { name: "How many exist?" }).click();
  await expect(page.getByRole("heading", { name: "700 businesses exist" })).toBeVisible();
  await expect(page.getByText("Your plan has 300 list leads left this month.")).toBeVisible();
  await page.getByLabel("Every lead must have").selectOption("email");
  await expect(page.getByText("Only 200 businesses match")).toBeVisible();

  const sent = page.waitForRequest((r) => r.method() === "POST" && r.url().endsWith("/bulk-orders"));
  orders = [base];
  await page.getByRole("button", { name: "Order 500 leads" }).click();
  expect((await sent).postDataJSON()).toMatchObject({ vertical: "dentist", country: "US", require_contact: "email", requested: 500 });
  await expect(page.getByText("Finding businesses")).toBeVisible();

  orders = [{ ...base, status: "completed", found: 230, delivered: 200, rejected: 20, already_yours: 10, short_by: 300, reasons: { opted_out: 20 } }];
  await expect(page.getByText("300 fewer than ordered")).toBeVisible({ timeout: 15_000 });
  await expect(page.getByText("Asked not to be contacted (20)")).toBeVisible();

  // A changed search never keeps the old number.
  await page.getByRole("button", { name: "How many exist?" }).click();
  await expect(page.getByRole("heading", { name: "700 businesses exist" })).toBeVisible();
  await page.getByLabel("Industry").fill("roofer");
  await expect(page.getByRole("heading", { name: "700 businesses exist" })).toBeHidden();
});
