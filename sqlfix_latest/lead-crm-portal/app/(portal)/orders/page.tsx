"use client";

import { OFFERS } from "@/lib/offers";
import Link from "next/link";
import { useCallback, useRef, useState, useEffect } from "react";
import { Icon } from "@/components/ui/Icon";
import { Badge, Notice, PageHeader, Panel, StatCard, StatGrid, StatusBadge } from "@/components/ui/Primitives";
import { EmptyState, ErrorState, LoadingRows } from "@/components/ui/States";
import { MorePlacesPanel, PlaceFields, n } from "@/components/orders/Places";
import { crm, crmOrders, whenReady, type BulkCount, type BulkOrder, type BulkSearch } from "@/lib/api";
import { useCrmChange } from "@/lib/crmRealtime";
import { useLiveLoader } from "@/lib/live";
import { getTenantId } from "@/lib/tenant";

const CONTACTS = [["any", "Any contact"], ["phone", "Phone"], ["email", "Email"], ["website", "Website"]] as const;
const SIZES = [500, 5000, 50000];
const STATUS: Record<BulkOrder["status"], string> = { finding: "Finding businesses", delivering: "Delivering", quota: "Monthly limit reached", completed: "Completed", stopped: "Stopped", failed: "Failed" };
const REASONS: Record<string, string> = {
  duplicate: "Same business listed twice", opted_out: "Asked not to be contacted", on_your_block_list: "On your block list", contact_not_usable: "Contact not usable",
  shared_limit: "Already with the most customers allowed", category_limit: "Already with 3 sellers like you", window_limit: "Sold often lately", sold_recently: "Sold to another customer a short time ago", no_usable_name: "No usable name", website_gone: "Website no longer exists", closed: "Closed", held_exclusively: "Sold exclusively to another customer",
};

export default function OrdersPage() {
  const [search, setSearch] = useState<BulkSearch>({ vertical: "", country: "US", region: "", city: "" });
  const [contact, setContact] = useState("any");
  const [offer, setOffer] = useState("");
  const [size, setSize] = useState(500);
  const [fillIn, setFillIn] = useState(true);
  const [fresh, setFresh] = useState(false);
  const [count, setCount] = useState<Extract<BulkCount, { status: "ready" }> | null>(null);
  const [busy, setBusy] = useState<"" | "count" | "order">("");
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState("");
  const [orders, setOrders] = useState<BulkOrder[] | null>(null);
  const [listError, setListError] = useState<unknown>(null);
  const [layout, setLayout] = useState("full");
  const [dont, setDont] = useState("");
  const [sends, setSends] = useState<Awaited<ReturnType<typeof crmOrders.deliveries>> | null>(null);
  const [words, setWords] = useState("");
  const [either, setEither] = useState("");
  useEffect(() => { const q = new URLSearchParams(window.location.search).get("q"); if (q) setWords(q.slice(0, 200)); }, []);
  const run = useRef(0);
  const key = useRef("");

  const load = useCallback(async () => {
    try {
      setOrders((await crmOrders.list(getTenantId())).orders);
      setListError(null);
      setSends(await crmOrders.deliveries(getTenantId()).catch(() => null));  // admins only; others see no log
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
    await countOf(search);
  }

  async function fromWords(event: React.FormEvent) {
    event.preventDefault();
    setError(null); setNotice("");
    try {
      const { either: both, zip, ...found } = await crmOrders.parse(getTenantId(), words);
      change(found);
      setEither(both ? found.city : "");
      if (zip) setNotice(`Orders cannot search one postcode yet. Type the city to include ${zip}.`);
      else if (found.vertical.length >= 2 && (found.city || found.region || found.country !== "US")) await countOf(found);
    } catch (caught) { setError(caught); }
  }

  async function countOf(search: BulkSearch) {
    const mine = ++run.current;
    setBusy("count"); setError(null); setNotice(""); setCount(null);
    try {
      const answer = await whenReady(() => crmOrders.count(getTenantId(), search), () => mine !== run.current);
      if (!answer) return;
      key.current = crypto.randomUUID();
      setCount(answer);
    } catch (caught) {
      if (mine === run.current) setError(caught);
    } finally {
      if (mine === run.current) setBusy("");
    }
  }

  async function order() {
    setBusy("order"); setError(null);
    try {
      await crmOrders.create(getTenantId(), { ...search, require_contact: contact, requested: size, fill_in: fillIn, just_opened: fresh, offer_category: offer || undefined, key: key.current });
      setCount(null);
      setNotice("Order started. You can leave this page; it goes on without you.");
      await load();
    } catch (caught) { setError(caught); } finally { setBusy(""); }
  }

  async function block(event: React.FormEvent) {
    event.preventDefault();
    const lines = dont.split("\n").map((x) => x.trim()).filter(Boolean);
    if (!lines.length) return;
    try {
      const got = await crmOrders.dontSend(getTenantId(), lines.slice(0, 5000));
      setDont(""); setError(null);
      setNotice(`Added ${n(got.added)}. You will not be sent these.${got.skipped ? ` ${n(got.skipped)} lines were not a phone, email or website.` : ""}`);
    } catch (caught) { setError(caught); }
  }

  async function act(id: string, action: "stop" | "resume" | "fill_on" | "fill_off" | "send") {
    if (action === "stop" && !window.confirm("Stop this order? You keep the leads already delivered.")) return;
    try {
      await crmOrders.change(getTenantId(), id, action);
      if (action === "send") setNotice("Sending again. Leads already there are skipped.");
      await load();
    } catch (caught) { setError(caught); }
  }

  async function download(id: string) {
    try { await crm.exportCsv(getTenantId(), { order_id: id, layout }); } catch (caught) { setError(caught); }
  }

  const exist = count ? (contact === "any" ? count.total : count[contact as "phone" | "email" | "website"]) : 0;
  const deliverable = count ? Math.min(size, exist, count.quota_left) : 0;

  return (
    <div className="page">
      <PageHeader eyebrow="Discover" title="Order leads" description="See how many businesses really exist, then order up to 50,000 at once." actions={<Link href="/automatic" className="btn-secondary">Get leads every week</Link>} />

      {error ? <ErrorState error={error} /> : null}
      {notice ? <Notice tone="success" onDismiss={() => setNotice("")}>{notice}</Notice> : null}

      <Panel title="Who do you want to reach?" description="Counting is free. The first count of a new search takes up to a minute.">
        <form className="mb-5 flex flex-wrap items-end gap-2" onSubmit={fromWords}>
          <div className="min-w-60 flex-1">
            <label className="field-label" htmlFor="order-words">Say it in a few words</label>
            <input id="order-words" className="input w-full" maxLength={200} placeholder="new york hvac" value={words} onChange={(e) => setWords(e.target.value)} />
          </div>
          <button type="submit" className="btn-secondary" disabled={words.trim().length < 2 || busy !== ""}>Find</button>
          {either ? <p className="w-full text-xs text-ink-muted">Searching {either} city. <button type="button" className="underline" onClick={() => { setEither(""); const all = { ...search, city: "" }; change(all); void countOf(all); }}>Search all of {either} state instead</button></p> : null}
        </form>
        <form className="space-y-5" onSubmit={countNow}>
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <PlaceFields id="order" value={search} onChange={change} />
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
                <label className="field-label" htmlFor="order-offer">What you sell (optional)</label>
                <select id="order-offer" className="select" value={offer} onChange={(e) => setOffer(e.target.value)}>
                  <option value="">Choose one</option>
                  {OFFERS.filter(([value]) => value !== "other").map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                </select>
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
            <label className="flex items-start gap-2 text-[0.8125rem] text-ink-muted">
              <input type="checkbox" className="mt-0.5 h-4 w-4 accent-brand-700" checked={fresh} onChange={(e) => setFresh(e.target.checked)} />
              <span><span className="font-medium text-ink">Only businesses opened in the last 6 months.</span> Far fewer: only some city registers say when a business opened.</span>
            </label>
            {deliverable < size ? (
              <Notice tone="warning">{exist < size
                ? `Only ${n(exist)} businesses match, so you will receive fewer than ${n(size)}.`
                : `Your plan has ${n(count.quota_left)} list leads left this month. The rest waits until you upgrade or the month changes.`}</Notice>
            ) : null}
            {exist < size ? <MorePlacesPanel search={search} onPick={change} /> : null}
            <button type="button" className="btn-primary" disabled={busy !== "" || exist === 0} aria-busy={busy === "order"} onClick={() => void order()}>{busy === "order" ? "Ordering…" : `Order ${n(size)} leads`}</button>
          </div>
        </Panel>
      ) : null}

      <Panel title="Your orders" description="Every business found ends in one place: delivered, rejected, already yours or waiting." bodyClassName="p-0">
        {listError ? <div className="p-5"><ErrorState error={listError} onRetry={() => void load()} /></div>
          : orders === null ? <LoadingRows rows={3} cols={4} />
          : orders.length === 0 ? <EmptyState title="No orders yet" hint="Count an industry above, then place your first order." />
          : <ul className="divide-y divide-line">{orders.map((o) => <OrderRow key={o.id} order={o} act={act} download={download} canSend={!!sends?.connected.length} pick={(part) => { change(part); window.scrollTo({ top: 0, behavior: "smooth" }); }} />)}</ul>}
      </Panel>

      <Panel title="Downloads and your own customers">
        <div className="grid gap-5 lg:grid-cols-2">
          <div>
            <label className="field-label" htmlFor="order-layout">CSV layout</label>
            <select id="order-layout" className="select" value={layout} onChange={(e) => setLayout(e.target.value)}>
              <option value="full">Everything</option><option value="hubspot">HubSpot import</option><option value="instantly">Instantly (leads with email)</option>
              <option value="calls">Call list</option><option value="letters">Printed letters</option>
            </select>
          </div>
          <form onSubmit={block} className="space-y-2">
            <label className="field-label" htmlFor="order-dont">Don&apos;t send me these</label>
            <textarea id="order-dont" className="input min-h-24 w-full" value={dont} onChange={(e) => setDont(e.target.value)} placeholder={"One phone, email or website per line"} />
            <button type="submit" className="btn-secondary btn-sm" disabled={!dont.trim()}>Add to my block list</button>
          </form>
        </div>
      </Panel>

      {sends?.failed.length ? (
        <Panel title="Sends that failed" description="Fix the connection, then press Send again on the order." bodyClassName="p-0">
          <ul className="divide-y divide-line">{sends.failed.map((f) => (
            <li key={`${f.assignment_id}-${f.provider}-${f.created_at}`} className="flex flex-wrap justify-between gap-2 px-5 py-2 text-xs">
              <span className="capitalize text-ink">{f.provider}</span><span className="min-w-0 flex-1 truncate text-ink-muted">{f.error || "no reason given"}</span>
              <span className="text-ink-faint">{new Date(f.created_at).toLocaleString()}</span>
            </li>
          ))}</ul>
        </Panel>
      ) : null}
    </div>
  );
}

function OrderRow({ order: o, act, download, canSend, pick }: { canSend: boolean; pick: (part: Partial<BulkSearch>) => void; order: BulkOrder; act: (id: string, action: "stop" | "resume" | "fill_on" | "fill_off" | "send") => Promise<void>; download: (id: string) => Promise<void> }) {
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
          {o.delivered > 0 && canSend && !running ? <button type="button" className="btn-ghost btn-sm" onClick={() => void act(o.id, "send")}>Send again</button> : null}
          {o.delivered > 0 ? <Link href="/leads" className="btn-secondary btn-sm">Open leads</Link> : null}
        </div>
      </div>
      <Progress label="Delivered" value={o.delivered} max={o.requested} />
      {o.progress?.areas ? <Progress label="Towns and ZIP codes searched" value={o.progress.areas - (o.progress.areas_left || 0)} max={o.progress.areas} /> : null}
      {o.status === "completed" ? <p className="text-xs font-medium text-ink">{o.short_by ? `Everything searched${o.progress?.areas ? `: ${n(o.progress.areas)} towns and ZIP codes` : ""}. ${n(o.delivered)} found.` : "Target met."}</p> : null}
      {Object.keys(o.sources || {}).length ? <p className="text-xs text-ink-muted">From: {Object.entries(o.sources || {}).sort((a, b) => b[1] - a[1]).map(([from, amount]) => `${from === "bank" ? "saved leads" : from.replace(/_/g, " ")} (${n(amount)})`).join(", ")}</p> : null}
      {o.delivered > 0 && (o.fill_in || o.filled_in > 0) ? (
        <div className="flex items-end gap-3">
          <div className="flex-1"><Progress label={o.fill_done ? "Websites read, finished" : o.fill_in ? "Websites read" : "Websites read, paused"} value={o.filled_in} max={o.with_website} /></div>
          {!o.fill_done ? <button type="button" className="btn-ghost btn-sm" onClick={() => void act(o.id, o.fill_in ? "fill_off" : "fill_on")}>{o.fill_in ? "Pause" : "Continue"}</button> : null}
        </div>
      ) : null}
      {o.error ? <Notice tone="danger">{o.error}</Notice> : null}
      {o.status === "completed" && o.short_by > 0 ? <Notice tone="warning">{`${n(o.short_by)} fewer than ordered: no more matching businesses exist. You were charged only for the ${n(o.delivered)} delivered.`}</Notice> : null}
      {o.status === "completed" && o.short_by > 0 ? <MorePlacesPanel search={{ vertical: o.vertical, country: o.country, region: o.region || "", city: o.city || "" }} onPick={pick} /> : null}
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
