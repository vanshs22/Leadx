"use client";

import { OFFERS } from "@/lib/offers";
import Link from "next/link";
import { useCallback, useRef, useState } from "react";
import { MorePlacesPanel, PlaceFields, n } from "@/components/orders/Places";
import { Notice, PageHeader, Panel, StatCard, StatGrid } from "@/components/ui/Primitives";
import { ErrorState } from "@/components/ui/States";
import { crm, crmAuto, crmOrders, whenReady, type BulkCount, type BulkOrder, type BulkSearch, type LeadCard } from "@/lib/api";
import { useLiveLoader } from "@/lib/live";
import { getTenantId } from "@/lib/tenant";

type Ready = Extract<BulkCount, { status: "ready" }>;
const FIRST = 100;

/** From signup to the first leads: who, how many exist, deliver. */
export default function OnboardingPage() {
  const [search, setSearch] = useState<BulkSearch>({ vertical: "", country: "US", region: "", city: "" });
  const [offer, setOffer] = useState("");
  const [count, setCount] = useState<Ready | null>(null);
  const [order, setOrder] = useState<BulkOrder | null>(null);
  const [leads, setLeads] = useState<LeadCard[]>([]);
  const [weekly, setWeekly] = useState(false);
  const [busy, setBusy] = useState<"" | "count" | "order" | "weekly">("");
  const [error, setError] = useState<unknown>(null);
  const run = useRef(0);
  const key = useRef("");
  const step = order ? 3 : count ? 2 : 1;
  const running = order?.status === "finding" || order?.status === "delivering";

  function change(part: Partial<BulkSearch>) { run.current += 1; setSearch((old) => ({ ...old, ...part })); setCount(null); setBusy(""); setError(null); }

  const watch = useCallback(async () => {
    if (!order || (!running && leads.length)) return;
    try {
      const fresh = (await crmOrders.list(getTenantId())).orders.find((o) => o.id === order.id);
      if (fresh) setOrder(fresh);
      if (fresh?.delivered && !leads.length) setLeads((await crm.leads(getTenantId(), { limit: 8 })).leads || []);
    } catch (caught) { setError(caught); }
  }, [order, running, leads.length]);
  useLiveLoader(watch, 3_000, [order?.id], { deadlineMs: 0 });

  async function look(event: React.FormEvent) {
    event.preventDefault();
    const mine = ++run.current;
    setBusy("count"); setError(null);
    try {
      const answer = await whenReady(() => crmOrders.count(getTenantId(), search), () => mine !== run.current);
      if (answer) { key.current = crypto.randomUUID(); setCount(answer); }
    } catch (caught) { if (mine === run.current) setError(caught); } finally { if (mine === run.current) setBusy(""); }
  }

  const amount = count ? Math.min(FIRST, count.total, count.quota_left) : 0;

  async function deliver() {
    setBusy("order"); setError(null);
    try { setOrder(await crmOrders.create(getTenantId(), { ...search, require_contact: "any", requested: amount, fill_in: true, offer_category: offer && offer !== "other" ? offer : undefined, key: key.current })); }
    catch (caught) { setError(caught); } finally { setBusy(""); }
  }

  async function everyWeek() {
    setBusy("weekly"); setError(null);
    try {
      await crmAuto.create(getTenantId(), { ...search, kind: search.region || search.city.trim() ? "verified" : "list", offer: offer === "other" ? "" : offer, amount: 10, every_hours: 168 });
      setWeekly(true);
    } catch (caught) { setError(caught); } finally { setBusy(""); }
  }

  return (
    <div className="page max-w-3xl">
      <PageHeader eyebrow="Get started" title="Your first leads" description="Tell us who you want to reach. Your first leads arrive in a few minutes." meta={<span className="tabular-nums">Step {step} of 3</span>} />
      <div className="h-1 overflow-hidden rounded-full bg-surface-3" aria-hidden="true"><div className="h-full rounded-full bg-brand-600 transition-[width] dark:bg-brand-300" style={{ width: `${(step / 3) * 100}%` }} /></div>
      {error ? <ErrorState error={error} /> : null}

      {!order ? (
        <Panel title="Who do you want to reach?">
          <form className="space-y-5" onSubmit={look}>
            <div><label className="field-label" htmlFor="start-offer">What do you sell?</label><select id="start-offer" className="select" value={offer} onChange={(e) => setOffer(e.target.value)}><option value="">Choose one</option>{OFFERS.map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></div>
            <div className="grid gap-4 sm:grid-cols-2"><PlaceFields id="start" value={search} onChange={change} /></div>
            {!count ? <button type="submit" className="btn-primary" disabled={busy !== "" || search.vertical.trim().length < 2} aria-busy={busy === "count"}>{busy === "count" ? "Counting, up to a minute…" : "Continue"}</button> : null}
          </form>
        </Panel>
      ) : null}

      {count && !order ? (
        <Panel title={`${n(count.total)} businesses exist`} description="Open businesses in public data that match you.">
          <div className="space-y-5">
            <StatGrid cols={3}><StatCard label="With phone" value={n(count.phone)} /><StatCard label="With email" value={n(count.email)} hint="More are found on websites" /><StatCard label="With website" value={n(count.website)} /></StatGrid>
            {count.total < FIRST ? <MorePlacesPanel search={search} onPick={change} /> : null}
            {amount > 0 ? <button type="button" className="btn-primary" disabled={busy !== ""} aria-busy={busy === "order"} onClick={() => void deliver()}>{busy === "order" ? "Starting…" : `Get my first ${n(amount)} leads`}</button>
              : count.quota_left <= 0 ? <Notice tone="warning">Your list leads for this month are used. <Link className="link" href="/settings/billing">Get more leads</Link></Notice> : null}
          </div>
        </Panel>
      ) : null}

      {order ? (
        <Panel title={order.delivered ? `${n(order.delivered)} leads delivered` : order.status === "failed" ? "The source did not answer" : "Finding your leads"} bodyClassName={leads.length ? "p-0" : "panel-body"}
          description={running ? "This takes a minute or two. You can leave this page; it goes on without you." : order.fill_in ? "We now read each website and add owners and emails." : undefined}
          footer={<><Link href="/orders" className="btn-ghost">See the order</Link><Link href="/leads" className="btn-primary">Open my leads</Link></>}>
          <p className="sr-only" role="status">{n(order.delivered)} leads delivered</p>
          {leads.length ? (
            <div className="overflow-x-auto"><table className="data-table !min-w-[420px]"><caption className="sr-only">First leads</caption>
              <thead><tr><th scope="col">Business</th><th scope="col">City</th><th scope="col">Phone</th></tr></thead>
              <tbody>{leads.map((l) => <tr key={l.assignment_id}><td className="font-medium text-ink">{l.company_name || l.name}</td><td className="text-ink-muted">{l.city}</td><td className="tabular-nums text-ink-muted">{l.phone_e164 || l.phone_normalized || l.phone}</td></tr>)}</tbody></table></div>
          ) : order.error ? <Notice tone="danger">{order.error}</Notice> : <p className="text-[0.8125rem] text-ink-muted">{running ? "Searching open business data…" : "No matching business could be delivered. Try a larger area."}</p>}
        </Panel>
      ) : null}

      {order && order.delivered > 0 ? (
        <Panel title="Want new ones every week?" description="Ten new leads a week for the same target, up to your plan. Change or stop it at any time.">
          {weekly ? <Notice tone="success">Done. <Link className="link" href="/automatic">See automatic leads</Link></Notice>
            : <button type="button" className="btn-secondary" disabled={busy !== ""} aria-busy={busy === "weekly"} onClick={() => void everyWeek()}>{busy === "weekly" ? "Starting…" : "Send me new leads every week"}</button>}
        </Panel>
      ) : null}
    </div>
  );
}
