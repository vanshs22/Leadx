"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { PAY_LABELS, billing, crm, type PayMethod } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";
import { EmptyState, ErrorState } from "@/components/ui/States";
import { Badge, PageHeader, Panel, StatusBadge } from "@/components/ui/Primitives";
import { Icon } from "@/components/ui/Icon";
import { FreshnessNote } from "@/components/ui/SurfaceMeta";

const money = (amount: number, currency: string) => new Intl.NumberFormat(undefined, { style: "currency", currency: String(currency || "USD").toUpperCase() }).format(Number(amount) || 0);

export default function BillingSettingsPage() {
  const [data, setData] = useState<any>(null);
  const [quota, setQuota] = useState<Awaited<ReturnType<typeof crm.searchQuota>> | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [loading, setLoading] = useState(true);
  const [invoices, setInvoices] = useState<any[]>([]);
  const [busy, setBusy] = useState("");
  const [msg, setMsg] = useState<{ tone: "success" | "danger"; text: string } | null>(null);
  const [confirmCancel, setConfirmCancel] = useState(false);
  const load = () => {
    setLoading(true);
    setError(null);
    Promise.all([billing.status(), crm.searchQuota(getTenantId())]).then(([status, quota]) => {
      setData(status); setQuota(quota);
      if (status.provider === "razorpay" || status.lead_packs?.length) billing.invoices().then((r) => setInvoices(r.invoices || [])).catch(() => {});  // admins only; others see none
    }).catch(setError).finally(() => setLoading(false));
  };
  useEffect(() => {
    load();
    if (new URLSearchParams(window.location.search).get("pack")) setMsg({ tone: "success", text: "Thank you. Your extra leads appear here as soon as the payment is confirmed. Refresh in a minute." });
  }, []);
  async function run(key: string, action: () => Promise<string | void>) {
    setBusy(key); setMsg(null);
    try { const text = await action(); if (text) { load(); setMsg({ tone: "success", text }); } }
    catch (e: any) { setMsg({ tone: "danger", text: e?.message || "That did not work. Please try again." }); }
    finally { setBusy(""); }
  }
  const go = (request: Promise<{ redirect_url?: string }>) => request.then((r) => { if (!r.redirect_url) throw new Error("The payment page could not be opened."); window.location.href = r.redirect_url; });
  const kinds = quota ? [
    { name: "List leads", hint: "From open business data, used by Order leads.", used: quota.list?.used || 0, reserved: 0, total: (quota.list?.limit || 0) + (quota.list?.extra || 0) },
    { name: "Verified leads", hint: "Website read, contacts checked, fit scored.", used: quota.used, reserved: quota.reserved, total: quota.limit + (quota.rollover || 0) },
    ...(quota.proven ? [{ name: "Proven leads", hint: "Verified, with a dated proof that the business needs what you sell.", used: quota.proven.used, reserved: quota.proven.reserved, total: quota.proven.limit + quota.proven.extra }] : []),
  ] : [];
  const ending = data?.cancellation_state === "period_end";
  const until = data?.period_end ? new Date(data.period_end).toLocaleDateString() : "the end of the paid period";
  const status = data?.billing_status || "free";
  return <div className="page max-w-5xl">
    <PageHeader eyebrow="Workspace settings" title="Billing" description="Your plan, what is left this month, and payments." actions={<button type="button" aria-label="Refresh billing status" className="btn-secondary" onClick={load} disabled={loading}><Icon name="refresh" size={14} aria-hidden="true" />Refresh</button>} meta={<FreshnessNote label="Billing status" detail="current plan" />} />
    {msg ? <div className={`notice ${msg.tone === "success" ? "notice-success" : "notice-danger"}`} role={msg.tone === "danger" ? "alert" : "status"}>{msg.text}</div> : null}
    {loading ? <div className="grid gap-4 lg:grid-cols-3" aria-busy="true"><span className="sr-only">Loading billing…</span><div className="card-pad lg:col-span-2"><div className="skeleton h-3 w-24" /><div className="skeleton mt-3 h-7 w-40" /><div className="skeleton mt-5 h-2 w-full" /></div><div className="card-pad"><div className="skeleton h-3 w-24" /><div className="skeleton mt-3 h-7 w-28" /></div></div> : error ? <ErrorState error={error} onRetry={load} /> : data ? <>
      <div className="grid items-start gap-4 lg:grid-cols-3">
        <Panel
          title="Current plan"
          description="Plan and monthly capacity for this workspace."
          className="lg:col-span-2"
          actions={<StatusBadge status={status === "free" ? "active" : status} label={status} />}
          footer={<><span>Upgrade capacity or move to Agency for multi-client operations.</span><Link href="/pricing" className="btn-primary shrink-0">View plans</Link></>}
        >
          <div className="flex flex-wrap items-end justify-between gap-4">
            <div>
              <div className="stat-label">Plan</div>
              <div className="mt-1.5 flex items-center gap-2"><span className="font-display text-[1.625rem] font-semibold capitalize leading-none text-ink">{data.plan}</span>{data.billing_interval ? <Badge tone="neutral" className="capitalize">{data.billing_interval}</Badge> : null}</div>
            </div>
          </div>
          <div className="mt-6 space-y-5">
            {kinds.map((k) => {
              const spent = k.used + k.reserved, pct = k.total > 0 ? Math.min(100, Math.round((spent / k.total) * 100)) : 0;
              return <div key={k.name}>
                <div className="flex items-center justify-between text-xs">
                  <span className="font-medium text-ink">{k.name} this month</span>
                  <span className="tabular-nums text-ink-muted">{spent.toLocaleString()} / {k.total.toLocaleString()}</span>
                </div>
                <div className="mt-2 h-2 overflow-hidden rounded-full bg-surface-3" role="meter" aria-label={`${k.name} used this month`} aria-valuemin={0} aria-valuemax={k.total} aria-valuenow={Math.min(spent, k.total)}>
                  <div className={`h-full rounded-full ${pct >= 90 ? "bg-amber-500" : "bg-brand-600 dark:bg-brand-300"}`} style={{ width: `${pct}%` }} />
                </div>
                <p className="field-hint">{k.hint}{k.reserved ? ` ${k.reserved.toLocaleString()} are held for running requests.` : ""}</p>
              </div>;
            })}
          </div>
        </Panel>
        <Panel title="Payment" description={data.subscribed ? (data.provider === "crypto" ? `Paid with crypto until ${until}. It does not renew by itself.` : ending ? `Ends on ${until}. You keep the plan until then.` : `Renews on ${until}.`) : "No paid subscription."}>
          <dl className="space-y-3 text-[0.8125rem]">
            <div className="flex items-center justify-between gap-3"><dt className="text-ink-muted">Billing status</dt><dd><StatusBadge status={status === "free" ? "active" : status} label={status} /></dd></div>
            <div className="flex items-center justify-between gap-3"><dt className="text-ink-muted">Payment method</dt><dd><StatusBadge status={data.has_payment_method ? "connected" : "pending"} label={data.has_payment_method ? "On file" : "None"} /></dd></div>
            <div className="flex items-center justify-between gap-3"><dt className="text-ink-muted">Checkout</dt><dd><StatusBadge status={data.checkout_available ? "connected" : "pending"} label={data.checkout_available ? "Available" : "Not configured"} /></dd></div>
          </dl>
          {data.subscribed && data.provider === "crypto" ? <Link href={`/checkout?plan=${data.plan}&interval=${data.billing_interval || "monthly"}`} className="btn-secondary mt-4 w-full">Add more time</Link> : null}
          {data.subscribed && data.provider === "stripe" ? <button type="button" className="btn-secondary mt-4 w-full" disabled={!!busy} onClick={() => run("portal", () => go(billing.portal()))}>Change card, invoices or cancel</button> : null}
          {data.subscribed && data.provider === "razorpay" && !ending ? (confirmCancel ? (
            <div className="mt-4 space-y-2">
              <p className="text-xs leading-5 text-ink-muted">You keep the plan until {until}. After that the workspace moves to Free. Your leads stay.</p>
              <div className="flex gap-2">
                <button type="button" className="btn-danger flex-1" disabled={!!busy} onClick={() => run("cancel", async () => { await billing.cancel(); setConfirmCancel(false); return `Cancelled. You keep the plan until ${until}.`; })}>{busy === "cancel" ? "Cancelling…" : "Yes, cancel"}</button>
                <button type="button" className="btn-secondary flex-1" onClick={() => setConfirmCancel(false)}>Keep plan</button>
              </div>
            </div>
          ) : <button type="button" className="btn-secondary mt-4 w-full" onClick={() => setConfirmCancel(true)}>Cancel subscription</button>) : null}
        </Panel>
      </div>
      {data.lead_packs?.length ? (
        <Panel title="Extra leads" description="One payment, no subscription. Used after your plan's own leads, and kept until you use them.">
          <div className="grid gap-3 sm:grid-cols-3">
            {data.lead_packs.map((p: any) => <div key={p.key} className="space-y-3 rounded-xl border border-line p-4">
              <p className="text-sm font-semibold text-ink">{p.name}</p>
              {(Object.keys(p.prices) as PayMethod[]).map((m) => <button key={m} type="button" className="btn-secondary btn-sm w-full" aria-label={`Buy ${p.name}: ${PAY_LABELS[m]}`} disabled={!!busy} onClick={() => run(p.key + m, () => go(billing.buyPack(p.key, m)))}>{busy === p.key + m ? "Opening…" : `${PAY_LABELS[m]} · ${money(p.prices[m].price, p.prices[m].currency)}`}</button>)}
            </div>)}
          </div>
        </Panel>
      ) : null}
      <Panel title="Invoices" description="Billing history for this workspace." bodyClassName={invoices.length ? "p-0" : "panel-body"}>
        {invoices.length ? (
          <div className="overflow-x-auto">
            <table className="data-table">
              <caption className="sr-only">Invoices</caption>
              <thead><tr><th scope="col">Invoice</th><th scope="col">Date</th><th scope="col">Status</th><th scope="col" className="!text-right">Amount</th></tr></thead>
              <tbody>{invoices.map((inv, i) => <tr key={inv.id || i}><td>{inv.url ? <a className="link" href={inv.url} target="_blank" rel="noopener noreferrer">{inv.number || inv.id}</a> : inv.number || inv.id || "—"}</td><td className="tabular-nums text-ink-muted">{String(inv.created_at || inv.date || "").slice(0, 10) || "—"}</td><td><StatusBadge status={inv.status} /></td><td className="text-right tabular-nums">{inv.amount != null ? money(inv.amount, inv.currency) : "—"}</td></tr>)}</tbody>
            </table>
          </div>
        ) : <EmptyState title="No invoices here" hint={data.subscribed && data.provider === "stripe" ? "Your invoices are in the payment portal. Open it from the Payment card above." : "Invoices and lead packs appear here after your first payment."} />}
      </Panel>
    </> : null}
  </div>;
}
