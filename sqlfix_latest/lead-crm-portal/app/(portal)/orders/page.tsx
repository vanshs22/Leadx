"use client";

import Link from "next/link";
import { useCallback, useRef, useState } from "react";
import { Icon } from "@/components/ui/Icon";
import { Badge, Notice, PageHeader, Panel, StatCard, StatGrid, StatusBadge } from "@/components/ui/Primitives";
import { EmptyState, ErrorState, LoadingRows } from "@/components/ui/States";
import { crm, crmOrders, type BulkCount, type BulkOrder, type BulkSearch } from "@/lib/api";
import { useCrmChange } from "@/lib/crmRealtime";
import { useLiveLoader } from "@/lib/live";
import { getTenantId } from "@/lib/tenant";

const COUNTRIES = [
  ["US", "United States"], ["GB", "United Kingdom"], ["IN", "India"], ["CA", "Canada"], ["AU", "Australia"], ["IE", "Ireland"], ["NZ", "New Zealand"],
  ["DE", "Germany"], ["FR", "France"], ["ES", "Spain"], ["IT", "Italy"], ["NL", "Netherlands"], ["BE", "Belgium"], ["CH", "Switzerland"], ["AT", "Austria"],
  ["SE", "Sweden"], ["NO", "Norway"], ["DK", "Denmark"], ["FI", "Finland"], ["PL", "Poland"], ["PT", "Portugal"], ["MX", "Mexico"], ["BR", "Brazil"],
  ["AE", "United Arab Emirates"], ["SG", "Singapore"], ["ZA", "South Africa"],
] as const;
const STATES = "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split(" ");
const CONTACTS = [["any", "Any contact"], ["phone", "Phone"], ["email", "Email"], ["website", "Website"]] as const;
const SIZES = [500, 5000, 50000];
const STATUS: Record<BulkOrder["status"], string> = { finding: "Finding businesses", delivering: "Delivering", quota: "Monthly limit reached", completed: "Completed", stopped: "Stopped", failed: "Failed" };
const REASONS: Record<string, string> = {
  duplicate: "Same business listed twice", opted_out: "Asked not to be contacted", on_your_block_list: "On your block list", contact_not_usable: "Contact not usable",
  no_usable_name: "No usable name", closed: "Closed", held_exclusively: "Sold exclusively to another customer",
};
const n = (value: number | null | undefined) => Number(value || 0).toLocaleString("en-US");
const wait = (ms: number) => new Promise((done) => setTimeout(done, ms));

export default function OrdersPage() {
  const [search, setSearch] = useState<BulkSearch>({ vertical: "", country: "US", region: "", city: "" });
  const [contact, setContact] = useState("any");
  const [size, setSize] = useState(500);
  const [fillIn, setFillIn] = useState(true);
  const [count, setCount] = useState<Extract<BulkCount, { status: "ready" }> | null>(null);
  const [busy, setBusy] = useState<"" | "count" | "order">("");
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState("");
  const [orders, setOrders] = useState<BulkOrder[] | null>(null);
  const [listError, setListError] = useState<unknown>(null);
  const run = useRef(0);
  const key = useRef("");

  const load = useCallback(async () => {
    try {
      setOrders((await crmOrders.list(getTenantId())).orders);
      setListError(null);
    } catch (caught) { setListError(caught); }
  }, []);
  useLiveLoader(load, 5_000, [], { deadlineMs: 0 });
  useCrmChange(() => { void load(); }, { tables: ["lead_assignments"] });

  function change(part: Partial<BulkSearch>) {
    run.current += 1;  // an answer for the old search must not appear under the new one
    setSearch((old) => ({ ...old, ...part }));
    setCount(null);
    setBusy("");
    setError(null);
  }

  async function countNow(event: React.FormEvent) {
    event.preventDefault();
    const mine = ++run.current;
    setBusy("count"); setError(null); setNotice(""); setCount(null);
    try {
      for (let attempt = 0; attempt < 90; attempt += 1) {
        const answer = await crmOrders.count(getTenantId(), search);
        if (mine !== run.current) return;
        if (answer.status === "ready") {
          key.current = crypto.randomUUID();
          setCount(answer);
          return;
        }
        await wait(1500);
        if (mine !== run.current) return;
      }
      throw new Error("Counting took too long. Try again in a minute.");
    } catch (caught) {
      if (mine === run.current) setError(caught);
    } finally {
      if (mine === run.current) setBusy("");
    }
  }

  async function order() {
    setBusy("order"); setError(null);
    try {
      await crmOrders.create(getTenantId(), { ...search, require_contact: contact, requested: size, fill_in: fillIn, key: key.current });
      setCount(null);
      setNotice("Order started. You can leave this page; it goes on without you.");
      await load();
    } catch (caught) { setError(caught); } finally { setBusy(""); }
  }

  async function act(id: string, action: "stop" | "resume" | "fill_on" | "fill_off") {
    if (action === "stop" && !window.confirm("Stop this order? You keep the leads already delivered.")) return;
    try {
      await crmOrders.change(getTenantId(), id, action);
      await load();
    } catch (caught) { setError(caught); }
  }

  async function download(id: string) {
    try { await crm.exportCsv(getTenantId(), { order_id: id }); } catch (caught) { setError(caught); }
  }

  const exist = count ? (contact === "any" ? count.total : count[contact as "phone" | "email" | "website"]) : 0;
  const deliverable = count ? Math.min(size, exist, count.quota_left) : 0;

  return (
    <div className="page">
      <PageHeader eyebrow="Discover" title="Order leads" description="See how many businesses really exist, then order up to 50,000 at once." />

      {error ? <ErrorState error={error} /> : null}
      {notice ? <Notice tone="success" onDismiss={() => setNotice("")}>{notice}</Notice> : null}

      <Panel title="Who do you want to reach?" description="Counting is free. The first count of a new search takes up to a minute.">
        <form className="space-y-5" onSubmit={countNow}>
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <div>
              <label className="field-label" htmlFor="order-industry">Industry</label>
              <input id="order-industry" className="input" required minLength={2} maxLength={80} placeholder="dentist" list="order-industries" value={search.vertical} onChange={(e) => change({ vertical: e.target.value })} />
              <datalist id="order-industries">{["dentist", "lawyer", "roofing", "plumber", "hvac", "real estate agent", "gym", "restaurant", "beauty salon", "accountant", "auto repair", "veterinarian"].map((x) => <option key={x} value={x} />)}</datalist>
            </div>
            <div>
              <label className="field-label" htmlFor="order-country">Country</label>
              <select id="order-country" className="select" value={search.country} onChange={(e) => change({ country: e.target.value, region: "" })}>{COUNTRIES.map(([code, name]) => <option key={code} value={code}>{name}</option>)}</select>
            </div>
            {search.country === "US" ? (
              <div>
                <label className="field-label" htmlFor="order-state">State</label>
                <select id="order-state" className="select" value={search.region} onChange={(e) => change({ region: e.target.value })}><option value="">All states</option>{STATES.map((x) => <option key={x}>{x}</option>)}</select>
              </div>
            ) : null}
            <div>
              <label className="field-label" htmlFor="order-city">City (optional)</label>
              <input id="order-city" className="input" maxLength={80} value={search.city} onChange={(e) => change({ city: e.target.value })} />
            </div>
          </div>
          <button type="submit" className="btn-primary" disabled={busy !== "" || search.vertical.trim().length < 2} aria-busy={busy === "count"}><Icon name="search" size={14} />{busy === "count" ? "Counting…" : "How many exist?"}</button>
          <p className="sr-only" role="status">{busy === "count" ? "Counting businesses" : count ? `${n(count.total)} businesses found` : ""}</p>
        </form>
      </Panel>

      {count ? (
        <Panel title={`${n(count.total)} businesses exist`} description="Open businesses in public data. After cleaning, a few of them drop out.">
          <div className="space-y-5">
            <StatGrid cols={4}>
              <StatCard label="With phone" value={n(count.phone)} />
              <StatCard label="With email" value={n(count.email)} hint="More are found on websites" />
              <StatCard label="With website" value={n(count.website)} />
              <StatCard label="Left in your plan" value={n(count.quota_left)} hint="List leads this month" />
            </StatGrid>
            <div className="grid gap-4 sm:grid-cols-2">
              <div>
                <label className="field-label" htmlFor="order-size">How many leads</label>
                <div className="flex flex-wrap items-center gap-2">
                  <input id="order-size" className="input w-32 tabular-nums" type="number" min={1} max={50000} value={size} onChange={(e) => setSize(Math.min(50000, Math.max(1, Math.floor(Number(e.target.value)) || 1)))} />
                  {SIZES.map((x) => <button key={x} type="button" className="btn-secondary btn-sm tabular-nums" aria-pressed={size === x} onClick={() => setSize(x)}>{n(x)}</button>)}
                </div>
              </div>
              <div>
                <label className="field-label" htmlFor="order-contact">Every lead must have</label>
                <select id="order-contact" className="select" value={contact} onChange={(e) => setContact(e.target.value)}>{CONTACTS.map(([value, label]) => <option key={value} value={value}>{label}</option>)}</select>
              </div>
            </div>
            <label className="flex items-start gap-2 text-[0.8125rem] text-ink-muted">
              <input type="checkbox" className="mt-0.5 h-4 w-4 accent-brand-700" checked={fillIn} onChange={(e) => setFillIn(e.target.checked)} />
              <span><span className="font-medium text-ink">Read each website after delivery.</span> Adds owners, emails and reasons to contact while you work.</span>
            </label>
            {deliverable < size ? (
              <Notice tone="warning">{exist < size
                ? `Only ${n(exist)} businesses match, so you will receive fewer than ${n(size)}.`
                : `Your plan has ${n(count.quota_left)} list leads left this month. The rest waits until you upgrade or the month changes.`}</Notice>
            ) : null}
            <button type="button" className="btn-primary" disabled={busy !== "" || exist === 0} aria-busy={busy === "order"} onClick={() => void order()}>{busy === "order" ? "Ordering…" : `Order ${n(size)} leads`}</button>
          </div>
        </Panel>
      ) : null}

      <Panel title="Your orders" description="Every business found ends in one place: delivered, rejected, already yours or waiting." bodyClassName="p-0">
        {listError ? <div className="p-5"><ErrorState error={listError} onRetry={() => void load()} /></div>
          : orders === null ? <LoadingRows rows={3} cols={4} />
          : orders.length === 0 ? <EmptyState title="No orders yet" hint="Count an industry above, then place your first order." />
          : <ul className="divide-y divide-line">{orders.map((o) => <OrderRow key={o.id} order={o} act={act} download={download} />)}</ul>}
      </Panel>
    </div>
  );
}

function OrderRow({ order: o, act, download }: { order: BulkOrder; act: (id: string, action: "stop" | "resume" | "fill_on" | "fill_off") => Promise<void>; download: (id: string) => Promise<void> }) {
  const running = o.status === "finding" || o.status === "delivering";
  const place = [o.city, o.region, o.country].filter(Boolean).join(", ");
  const reasons = Object.entries(o.reasons || {}).sort((a, b) => b[1] - a[1]);
  return (
    <li className="space-y-4 px-5 py-4">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2"><span className="font-semibold capitalize text-ink">{o.vertical}</span><span className="text-[0.8125rem] text-ink-muted">{place}</span><StatusBadge status={o.status} label={STATUS[o.status]} />{!o.adds_up ? <Badge tone="danger">Counts do not match</Badge> : null}</div>
          <div className="mt-1 text-xs text-ink-faint">{new Date(o.created_at).toLocaleString()}{o.require_contact !== "any" ? ` · every lead has ${o.require_contact === "email" ? "an" : "a"} ${o.require_contact}` : ""}</div>
        </div>
        <div className="flex flex-wrap gap-2">
          {running ? <button type="button" className="btn-secondary btn-sm" onClick={() => void act(o.id, "stop")}>Stop</button> : null}
          {["stopped", "quota", "failed"].includes(o.status) ? <button type="button" className="btn-secondary btn-sm" onClick={() => void act(o.id, "resume")}>Resume</button> : null}
          {o.delivered > 0 ? <button type="button" className="btn-secondary btn-sm" onClick={() => void download(o.id)}><Icon name="download" size={14} />CSV</button> : null}
          {o.delivered > 0 ? <Link href="/leads" className="btn-secondary btn-sm">Open leads</Link> : null}
        </div>
      </div>
      <Progress label="Delivered" value={o.delivered} max={o.requested} />
      {o.delivered > 0 && (o.fill_in || o.filled_in > 0) ? (
        <div className="flex items-end gap-3">
          <div className="flex-1"><Progress label={o.fill_done ? "Websites read, finished" : o.fill_in ? "Websites read" : "Websites read, paused"} value={o.filled_in} max={o.with_website} /></div>
          {!o.fill_done ? <button type="button" className="btn-ghost btn-sm" onClick={() => void act(o.id, o.fill_in ? "fill_off" : "fill_on")}>{o.fill_in ? "Pause" : "Continue"}</button> : null}
        </div>
      ) : null}
      {o.error ? <Notice tone="danger">{o.error}</Notice> : null}
      {o.status === "completed" && o.short_by > 0 ? <Notice tone="warning">{`${n(o.short_by)} fewer than ordered: no more matching businesses exist. You were charged only for the ${n(o.delivered)} delivered.`}</Notice> : null}
      <dl className="flex flex-wrap gap-x-6 gap-y-2 text-xs">
        {([["Found", o.found], ["Delivered", o.delivered], ["Rejected", o.rejected], ["Already yours", o.already_yours], ["Waiting", o.waiting]] as const).map(([label, value]) => (
          <div key={label} className="flex gap-1.5"><dt className="text-ink-faint">{label}</dt><dd className="font-medium tabular-nums text-ink">{n(value)}</dd></div>
        ))}
      </dl>
      {reasons.length ? <p className="text-xs text-ink-muted">Rejected because: {reasons.map(([why, amount]) => `${REASONS[why] || why.replace(/_/g, " ")} (${n(amount)})`).join(", ")}</p> : null}
    </li>
  );
}

function Progress({ label, value, max }: { label: string; value: number; max: number }) {
  const pct = max ? Math.min(100, (value / max) * 100) : 0;
  return (
    <div>
      <div className="flex justify-between gap-3 text-xs"><span className="text-ink-muted">{label}</span><span className="tabular-nums text-ink">{n(value)} of {n(max)}</span></div>
      <div className="mt-1.5 h-1.5 overflow-hidden rounded-full bg-surface-3" role="progressbar" aria-label={label} aria-valuemin={0} aria-valuemax={max} aria-valuenow={value}>
        <div className="h-full rounded-full bg-brand-700 transition-[width] duration-700 motion-reduce:transition-none dark:bg-brand-300" style={{ width: `${pct}%` }} />
      </div>
    </div>
  );
}
