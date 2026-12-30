"use client";

import Link from "next/link";
import { useCallback, useState } from "react";
import { ProofSelect, requireNeed } from "@/components/ProofSelect";
import { OFFERS } from "@/lib/offers";
import { MorePlacesPanel, PlaceFields, n } from "@/components/orders/Places";
import { Notice, PageHeader, Panel, StatusBadge } from "@/components/ui/Primitives";
import { EmptyState, ErrorState, LoadingRows } from "@/components/ui/States";
import { crmAuto, type AutoLeads, type BulkSearch } from "@/lib/api";
import { useLiveLoader } from "@/lib/live";
import { getTenantId } from "@/lib/tenant";

const EVERY = [[24, "Every day"], [168, "Every week"], [720, "Every 30 days"]] as const;
const STATUS: Record<string, string> = {
  finding: "Finding businesses", delivering: "Delivering", completed: "Last round done", quota: "Waits for next month", stopped: "Last round stopped", failed: "Trying again soon", busy: "Waits for a running order",
  queued: "Starting", started: "Started", approved: "Starting", running: "Checking businesses", pending_approval: "With our team", held: "With our team", cancelled: "Last round stopped", rejected: "Last round refused", expired: "Last round expired",
};

export default function AutomaticPage() {
  const [search, setSearch] = useState<BulkSearch>({ vertical: "", country: "US", region: "", city: "" });
  const [kind, setKind] = useState<AutoLeads["kind"]>("list");
  const [amount, setAmount] = useState(100);
  const [every, setEvery] = useState(168);
  const [offer, setOffer] = useState("");
  const [proof, setProof] = useState("");
  const [nearby, setNearby] = useState(false);
  const [rows, setRows] = useState<AutoLeads[] | null>(null);
  const [listError, setListError] = useState<unknown>(null);
  const [error, setError] = useState<unknown>(null);
  const [notice, setNotice] = useState("");
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try { setRows((await crmAuto.list(getTenantId())).rows); setListError(null); } catch (caught) { setListError(caught); }
  }, []);
  useLiveLoader(load, 10_000, [], { deadlineMs: 0 });

  const change = (part: Partial<BulkSearch>) => setSearch((old) => ({ ...old, ...part }));
  const needsPlace = kind === "verified" && !search.region && !search.city.trim();

  async function run(work: () => Promise<unknown>, done: string) {
    setBusy(true); setError(null); setNotice("");
    try { await work(); await load(); setNotice(done); } catch (caught) { setError(caught); } finally { setBusy(false); }
  }

  return (
    <div className="page">
      <PageHeader eyebrow="Discover" title="Automatic leads" description="Choose who you want to reach. New leads arrive by themselves, up to your plan." actions={<Link href="/orders" className="btn-secondary">Order once</Link>} />
      {error ? <ErrorState error={error} /> : null}
      {notice ? <Notice tone="success" onDismiss={() => setNotice("")}>{notice}</Notice> : null}

      <Panel title="Add a target" description="Add one for each kind of customer you want. The first round starts right away.">
        <form className="space-y-5" onSubmit={(e) => { e.preventDefault(); void run(() => crmAuto.create(getTenantId(), { ...search, kind, amount, every_hours: every, offer, require_need: requireNeed(proof), nearby: kind === "list" && nearby }), "Started. The first leads arrive in a few minutes."); }}>
          <fieldset className="grid gap-3 sm:grid-cols-2">
            <legend className="field-label">Kind of leads</legend>
            {([["list", "List leads", "Fast and many. From open business data, then each website is read."], ["verified", "Verified leads", "Fewer and deeper. Contacts checked and fit scored before you get them."]] as const).map(([value, title, text]) => (
              <label key={value} className={`flex cursor-pointer items-start gap-3 rounded-lg border p-3 text-[0.8125rem] ${kind === value ? "border-brand-600 bg-surface-2 dark:border-brand-300" : "border-line"}`}>
                <input type="radio" name="auto-kind" className="mt-0.5 h-4 w-4 accent-brand-700" checked={kind === value} onChange={() => { setKind(value); setAmount(value === "list" ? 100 : 10); }} />
                <span><span className="block font-medium text-ink">{title}</span><span className="text-ink-muted">{text}</span></span>
              </label>
            ))}
          </fieldset>
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4"><PlaceFields id="auto" value={search} onChange={change} /></div>
          <div className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <div><label className="field-label" htmlFor="auto-amount">How many each time</label><input id="auto-amount" className="input tabular-nums" type="number" required min={1} max={kind === "list" ? 50000 : 500} value={amount || ""} onChange={(e) => setAmount(Math.floor(Number(e.target.value)) || 0)} /></div>
            <div><label className="field-label" htmlFor="auto-every">How often</label><select id="auto-every" className="select" value={every} onChange={(e) => setEvery(Number(e.target.value))}>{EVERY.map(([hours, label]) => <option key={hours} value={hours}>{label}</option>)}</select></div>
            {kind === "verified" ? <><div><label className="field-label" htmlFor="auto-offer">What you sell</label><select id="auto-offer" className="select" value={offer} onChange={(e) => setOffer(e.target.value)}><option value="">Something else</option>{OFFERS.filter(([key]) => key !== "other").map(([key, label]) => <option key={key} value={key}>{label}</option>)}</select></div><ProofSelect id="auto-proof" value={proof} onChange={setProof} /></> : null}
          </div>
          {needsPlace ? <p className="text-[0.8125rem] text-ink-muted">Verified leads need a state or a city.</p> : null}
          {kind === "list" && search.city.trim() ? <label className="flex items-start gap-2 text-[0.8125rem] text-ink-muted"><input type="checkbox" className="mt-0.5 h-4 w-4 accent-brand-700" checked={nearby} onChange={(e) => setNearby(e.target.checked)} />
            <span><span className="font-medium text-ink">Add nearby cities when this one is used up.</span> Off: we stay inside your city.</span></label> : null}
          <button type="submit" className="btn-primary" disabled={busy || needsPlace || search.vertical.trim().length < 2} aria-busy={busy}>{busy ? "Working…" : "Start automatic leads"}</button>
        </form>
      </Panel>

      <Panel title="Your targets" bodyClassName="p-0">
        {listError ? <div className="p-5"><ErrorState error={listError} onRetry={() => void load()} /></div>
          : rows === null ? <LoadingRows rows={3} cols={3} />
          : rows.length === 0 ? <EmptyState title="No targets yet" hint="Add the first one above." />
          : <ul className="divide-y divide-line">{rows.map((r) => {
            const place = [r.city, r.region, r.country].filter(Boolean).join(", ");
            const name = `${r.vertical}, ${place}`;
            return (
              <li key={r.id} className="space-y-3 px-5 py-4">
                <div className="flex flex-wrap items-center justify-between gap-3">
                  <div className="min-w-0">
                    <div className="flex flex-wrap items-center gap-2"><span className="font-semibold capitalize text-ink">{r.vertical}</span><span className="text-[0.8125rem] text-ink-muted">{place}</span><StatusBadge status={r.active ? r.status || "queued" : "paused"} label={r.active ? STATUS[r.status || "queued"] || "Running" : "Paused"} /></div>
                    <p className="mt-1 text-xs text-ink-muted">{r.kind === "list" ? "List" : "Verified"} leads. {r.wanted != null && r.status === "completed" ? `Last round: ${n(r.delivered)} of ${n(r.wanted)} delivered.` : ""} {r.nearby ? (r.added.length ? `Now also: ${r.added.join(", ")}.` : "Nearby cities are added when needed.") : ""} {r.active ? `Next round ${new Date(r.next_run_at).toLocaleString()}.` : ""}</p>
                  </div>
                  <div className="flex flex-wrap items-center gap-2">
                    <input aria-label={`How many each time for ${name}`} className="input w-24 tabular-nums" type="number" min={1} max={r.kind === "list" ? 50000 : 500} defaultValue={r.amount} key={r.amount}
                      onBlur={(e) => { const next = Math.floor(Number(e.target.value)); if (next >= 1 && next !== r.amount) void run(() => crmAuto.edit(getTenantId(), r.id, { amount: next }), `Next time you get up to ${n(next)}.`); }} />
                    <select aria-label={`How often for ${name}`} className="select w-36" value={r.every_hours} onChange={(e) => void run(() => crmAuto.edit(getTenantId(), r.id, { every_hours: Number(e.target.value) }), "Saved.")}>{EVERY.map(([hours, label]) => <option key={hours} value={hours}>{label}</option>)}</select>
                    <button type="button" className="btn-secondary btn-sm" disabled={busy} onClick={() => void run(() => crmAuto.edit(getTenantId(), r.id, { active: !r.active }), r.active ? "Paused." : "Running again.")}>{r.active ? "Pause" : "Resume"}</button>
                    <button type="button" className="btn-ghost btn-sm" disabled={busy} aria-label={`Remove ${name}`} onClick={() => { if (window.confirm("Remove this target? You keep the leads already delivered.")) void run(() => crmAuto.remove(getTenantId(), r.id), "Removed."); }}>Remove</button>
                  </div>
                </div>
                {r.used_up ? <><Notice tone="warning">{`Only ${n(r.delivered)} new businesses matched this time. We never fill up with others. Add a place or an industry to get more.`}</Notice>
                  <MorePlacesPanel search={{ vertical: r.vertical, country: r.country, region: r.region, city: r.city }} onPick={(part) => { change(part); setKind(r.kind); setAmount(r.amount); window.scrollTo({ top: 0, behavior: "smooth" }); }} /></> : null}
                {r.status === "quota" ? <Notice tone="warning">Your plan is used up for this month. <Link className="link" href="/settings/billing">Get more leads</Link></Notice> : null}
              </li>
            );
          })}</ul>}
      </Panel>
    </div>
  );
}
