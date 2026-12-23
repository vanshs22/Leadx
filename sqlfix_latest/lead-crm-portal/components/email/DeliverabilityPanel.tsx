"use client";

import { useEffect, useState } from "react";
import { crm } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";
import { Notice, Panel, StatusBadge } from "@/components/ui/Primitives";

type Report = {
  domain_auth: { domain: string; ok: boolean; spf?: string | null; dmarc?: string | null; dmarc_policy?: string | null; problems: string[] };
  health: { ok: boolean; reason?: string | null; warning?: string | null; sends?: number; hard_bounce_pct?: number; complaint_pct?: number; window_days?: number };
  thresholds: { hard_bounce_pct: number; complaint_pct: number; min_sends: number; window_days: number };
};

/** SPF/DMARC on the sending domain, and the bounce/complaint rates that pause outreach automatically. */
export function DeliverabilityPanel() {
  const [r, setR] = useState<Report | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    const tid = getTenantId();
    if (tid) crm.deliverability(tid).then(setR).catch((e) => setError(e?.message || "Could not load deliverability"));
  }, []);
  if (error) return <Panel title="Deliverability"><Notice tone="danger">{error}</Notice></Panel>;
  if (!r) return null;
  const { domain_auth: a, health: h, thresholds: t } = r;
  const paused = !h.ok && h.reason && h.reason !== "health_unavailable";
  return (
    <Panel title="Deliverability" description={`Gmail, Yahoo and Microsoft expect SPF and DMARC on ${a.domain || "your sending domain"}. Outreach pauses itself above ${t.hard_bounce_pct}% hard bounces or ${t.complaint_pct}% spam complaints over ${t.window_days} days.`}>
      <dl className="grid gap-3 text-[0.8125rem] sm:grid-cols-3">
        <div><dt className="text-ink-muted">SPF</dt><dd className="mt-1"><StatusBadge status={a.spf ? "ok" : "failed"} label={a.spf ? "Found" : "Missing"} /></dd></div>
        <div><dt className="text-ink-muted">DMARC</dt><dd className="mt-1"><StatusBadge status={a.dmarc ? "ok" : "failed"} label={a.dmarc ? `Policy: ${a.dmarc_policy || "none"}` : "Missing"} /></dd></div>
        <div><dt className="text-ink-muted">Sending</dt><dd className="mt-1"><StatusBadge status={paused ? "paused" : "active"} label={paused ? "Paused" : "Active"} /></dd></div>
      </dl>
      <p className="mt-4 text-[0.8125rem] tabular-nums text-ink-muted">
        Last {h.window_days ?? t.window_days} days: {h.sends ?? 0} emails, {h.hard_bounce_pct ?? 0}% hard bounces, {h.complaint_pct ?? 0}% spam complaints.
        {(h.sends ?? 0) < t.min_sends ? ` Rates are judged once ${t.min_sends} emails have gone out.` : ""}
      </p>
      {paused ? <div className="mt-3"><Notice tone="warning">Outreach is paused to protect your sender reputation. It resumes automatically when the rate falls; meanwhile, review where the bounced or complaining addresses came from.</Notice></div> : null}
      {h.warning === "complaints_rising" ? <div className="mt-3"><Notice tone="warning">{`Spam complaints are rising. Sending pauses at ${t.complaint_pct}%. Send to fewer, better-matched leads until the rate falls.`}</Notice></div> : null}
      {a.problems.length ? <ul className="mt-3 list-disc space-y-1 pl-5 text-[0.8125rem] text-ink-muted">{a.problems.map((p) => <li key={p}>{p}</li>)}</ul> : null}
    </Panel>
  );
}
