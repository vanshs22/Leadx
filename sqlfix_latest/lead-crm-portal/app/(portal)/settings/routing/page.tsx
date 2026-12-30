"use client";

import { useCallback, useEffect, useState } from "react";
import { PageHeader, Panel, Notice } from "@/components/ui/Primitives";
import { ErrorState, LoadingRows } from "@/components/ui/States";
import { crmWork, type LeadField, type RoutingRule } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";

const blank = (): RoutingRule => ({ state: "", city: "", trade: "", source: "", tier: "", to: [], max_open: 0, backup: "" });

export default function RoutingPage() {
  const [rules, setRules] = useState<RoutingRule[] | null>(null);
  const [team, setTeam] = useState<string[]>([]);
  const [digest, setDigest] = useState("off");
  const [fields, setFields] = useState<LeadField[]>([]);
  const [label, setLabel] = useState("");
  const [kind, setKind] = useState("text");
  const [options, setOptions] = useState("");
  const [msg, setMsg] = useState("");
  const [error, setError] = useState<unknown>(null);

  const load = useCallback(async () => {
    try {
      const [r, f] = await Promise.all([crmWork.routing(getTenantId()), crmWork.fields(getTenantId())]);
      setRules(r.rules); setTeam(r.teammates); setDigest(r.digest); setFields(f.fields); setError(null);
    } catch (caught) { setError(caught); }
  }, []);
  useEffect(() => { void load(); }, [load]);

  const change = (i: number, patch: Partial<RoutingRule>) => setRules((all) => (all || []).map((r, n) => (n === i ? { ...r, ...patch } : r)));
  async function save() {
    setMsg("");
    try { await crmWork.saveRouting(getTenantId(), { rules: rules || [], digest }); setMsg("Saved."); }
    catch (caught) { setMsg(caught instanceof Error ? caught.message : "Could not save."); }
  }
  async function addField(e: React.FormEvent) {
    e.preventDefault(); setMsg("");
    try { await crmWork.addField(getTenantId(), { label, field_type: kind, options: options.split(",").map((x) => x.trim()).filter(Boolean) }); setLabel(""); setOptions(""); await load(); }
    catch (caught) { setError(caught); }
  }

  return (
    <div className="page max-w-4xl">
      <PageHeader eyebrow="Settings" title="Routing and fields" description="Who gets each new lead, your summary email, and your own lead fields." />
      {error ? <ErrorState error={error} onRetry={() => void load()} /> : null}
      {rules === null && !error ? <div className="card"><LoadingRows rows={3} cols={3} /></div> : null}
      {rules ? (
        <Panel title="Routing rules" description="The first rule that matches a new lead wins. Empty boxes match anything.">
          <div className="space-y-4">
            {rules.map((r, i) => (
              <fieldset key={i} className="grid gap-2 border-t border-line pt-3 sm:grid-cols-3">
                <legend className="field-label">Rule {i + 1}</legend>
                <input className="input" aria-label="State" placeholder="State, e.g. NY" value={r.state} onChange={(e) => change(i, { state: e.target.value })} />
                <input className="input" aria-label="City" placeholder="City" value={r.city} onChange={(e) => change(i, { city: e.target.value })} />
                <input className="input" aria-label="Trade" placeholder="Trade, e.g. hvac" value={r.trade} onChange={(e) => change(i, { trade: e.target.value })} />
                <input className="input" aria-label="Source" placeholder="Source" value={r.source} onChange={(e) => change(i, { source: e.target.value })} />
                <select className="input" aria-label="Tier" value={r.tier} onChange={(e) => change(i, { tier: e.target.value })}><option value="">Any tier</option><option>A</option><option>B</option><option>C</option></select>
                <input className="input" aria-label="Most open leads each" type="number" min={0} value={r.max_open || ""} placeholder="Most open each" onChange={(e) => change(i, { max_open: Number(e.target.value) })} />
                <div className="sm:col-span-2"><span className="field-label">Give to (in turn)</span><div className="flex flex-wrap gap-3 text-[0.8125rem]">
                  {team.map((t) => <label key={t} className="flex items-center gap-1.5"><input type="checkbox" checked={r.to.includes(t)} onChange={() => change(i, { to: r.to.includes(t) ? r.to.filter((x) => x !== t) : [...r.to, t] })} />{t}</label>)}
                </div></div>
                <select className="input" aria-label="Backup when everyone is full" value={r.backup} onChange={(e) => change(i, { backup: e.target.value })}><option value="">No backup</option>{team.map((t) => <option key={t}>{t}</option>)}</select>
                <button type="button" className="btn-ghost btn-sm justify-self-start" onClick={() => setRules(rules.filter((_, n) => n !== i))}>Remove rule {i + 1}</button>
              </fieldset>
            ))}
            <button type="button" className="btn-secondary btn-sm" onClick={() => setRules([...rules, blank()])}>Add rule</button>
            <label className="block max-w-xs"><span className="field-label">Summary email of new leads</span><select className="input" value={digest} onChange={(e) => setDigest(e.target.value)}><option value="off">Off</option><option value="daily">Daily</option><option value="weekly">Weekly</option></select></label>
            <button type="button" className="btn-primary" disabled={rules.some((r) => !r.to.length)} onClick={() => void save()}>Save</button>
            {msg ? <Notice tone={msg === "Saved." ? "success" : "danger"}>{msg}</Notice> : null}
          </div>
        </Panel>
      ) : null}
      <Panel title="Lead fields" description="Fields your team fills in on every lead.">
        <ul className="divide-y divide-line text-[0.8125rem]">
          {fields.map((f) => <li key={f.id} className="flex items-center justify-between gap-3 py-2"><span className="text-ink">{f.label} <span className="text-ink-muted">· {f.field_type}</span></span><button type="button" className="btn-ghost btn-sm" onClick={() => void crmWork.removeField(getTenantId(), f.id).then(load).catch(setError)}>Remove {f.label}</button></li>)}
        </ul>
        <form onSubmit={addField} className="mt-3 flex flex-wrap gap-2">
          <input className="input min-w-0 flex-1" aria-label="Field name" placeholder="Field name" required maxLength={40} value={label} onChange={(e) => setLabel(e.target.value)} />
          <select className="input w-auto" aria-label="Field type" value={kind} onChange={(e) => setKind(e.target.value)}><option value="text">Text</option><option value="number">Number</option><option value="date">Date</option><option value="select">Choice</option><option value="bool">Yes or no</option></select>
          {kind === "select" ? <input className="input min-w-0 flex-1" aria-label="Choices" placeholder="Choices, comma separated" required value={options} onChange={(e) => setOptions(e.target.value)} /> : null}
          <button type="submit" className="btn-secondary">Add field</button>
        </form>
      </Panel>
    </div>
  );
}
