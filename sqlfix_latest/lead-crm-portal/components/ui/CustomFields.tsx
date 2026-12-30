"use client";

import { useEffect, useState } from "react";
import { crm, crmWork, type LeadField } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";
import { Notice, Panel } from "@/components/ui/Primitives";

type Row = [string, string];

/** Your own fields on a lead. Saving is refused if someone else changed them since this page loaded. */
export function CustomFields({ assignmentId, fields }: { assignmentId: string; fields: Record<string, unknown> }) {
  const [saved, setSaved] = useState<Record<string, unknown>>(fields);
  const [rows, setRows] = useState<Row[]>(Object.entries(fields).map(([k, v]) => [k, String(v ?? "")]));
  const [msg, setMsg] = useState("");
  const [busy, setBusy] = useState(false);
  const [defs, setDefs] = useState<LeadField[]>([]);
  useEffect(() => { crmWork.fields(getTenantId()).then((r) => setDefs(r.fields)).catch(() => {}); }, []);
  // The workspace's own fields are always offered, empty until filled.
  useEffect(() => { setRows((have) => [...have, ...defs.filter((f) => !have.some(([k]) => k === f.field_key)).map((f): Row => [f.field_key, ""])]); }, [defs]);
  const set = (i: number, j: 0 | 1, value: string) => setRows(rows.map((r, n) => (n === i ? (j ? [r[0], value] : [value, r[1]]) : r)));

  async function save() {
    setBusy(true); setMsg("");
    const next = Object.fromEntries(rows.filter(([k, v]) => k.trim() && (v !== "" || !defs.some((f) => f.field_key === k))).map(([k, v]) => [k.trim(), v]));
    try {
      await crm.updateLead(getTenantId(), assignmentId, { custom_fields: next, expected_custom_fields: saved });
      setSaved(next); setMsg("Saved.");
    } catch (caught) { setMsg(caught instanceof Error ? caught.message : "Could not save."); }
    finally { setBusy(false); }
  }

  return (
    <Panel title="Your fields" description="Anything your team wants to record about this lead.">
      <div className="space-y-2">
        {rows.map(([k, v], i) => { const def = defs.find((f) => f.field_key === k); return def ? (
          <label key={i} className="flex items-center gap-2"><span className="w-32 shrink-0 text-[0.8125rem] text-ink-muted">{def.label}</span>
            {def.field_type === "select" || def.field_type === "bool" ? (
              <select className="input" value={v} onChange={(e) => set(i, 1, e.target.value)}><option value="">—</option>{(def.field_type === "bool" ? ["Yes", "No"] : def.options).map((o) => <option key={o}>{o}</option>)}</select>
            ) : <input className="input" type={def.field_type === "number" ? "number" : def.field_type === "date" ? "date" : "text"} value={v} onChange={(e) => set(i, 1, e.target.value)} />}
          </label>
        ) : (
          <div key={i} className="flex gap-2">
            <input className="input" aria-label={`Field ${i + 1} name`} placeholder="Name" value={k} onChange={(e) => set(i, 0, e.target.value)} />
            <input className="input" aria-label={`Field ${i + 1} value`} placeholder="Value" value={v} onChange={(e) => set(i, 1, e.target.value)} />
            <button type="button" className="btn-secondary btn-sm" aria-label={`Remove field ${i + 1}`} onClick={() => setRows(rows.filter((_, n) => n !== i))}>Remove</button>
          </div>
        ); })}
        <div className="flex gap-2">
          <button type="button" className="btn-secondary btn-sm" onClick={() => setRows([...rows, ["", ""]])}>Add field</button>
          <button type="button" className="btn-primary btn-sm" disabled={busy} onClick={() => void save()}>{busy ? "Saving…" : "Save fields"}</button>
        </div>
        {msg ? <Notice tone={msg === "Saved." ? "success" : "danger"}>{msg}</Notice> : null}
      </div>
    </Panel>
  );
}
