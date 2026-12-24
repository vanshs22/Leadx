"use client";

import { useEffect, useState } from "react";
import { admin } from "@/lib/admin";
import { Notice } from "@/components/ui/Primitives";

/** Opens the customer's portal read-only for 30 minutes. The reason is kept on record. */
export function SupportView({ tenantId }: { tenantId: string }) {
  const [reason, setReason] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [past, setPast] = useState<Awaited<ReturnType<typeof admin.supportViews>>["views"]>([]);
  useEffect(() => { admin.supportViews(tenantId).then((d) => setPast(d.views)).catch(() => undefined); }, [tenantId]);

  async function open(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true); setError("");
    try { await admin.startSupportView(tenantId, reason); window.location.assign("/dashboard"); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "Could not open the workspace."); setBusy(false); }
  }

  return (
    <section className="card-pad space-y-3">
      <h2 className="section-title">View as customer</h2>
      <p className="text-sm text-ink-muted">You see what the customer sees, for 30 minutes. You cannot change, send or export anything. Your reason is recorded.</p>
      <form onSubmit={open} className="flex flex-wrap items-end gap-2">
        <label className="min-w-0 flex-1"><span className="field-label">Reason</span>
          <input className="input" required minLength={5} maxLength={300} placeholder="Ticket 123: order looks stuck" value={reason} onChange={(e) => setReason(e.target.value)} /></label>
        <button className="btn-primary" disabled={busy}>Open read-only</button>
      </form>
      {error ? <Notice tone="danger">{error}</Notice> : null}
      {past.length ? <ul className="space-y-1 text-xs text-ink-muted">{past.slice(0, 5).map((v) => <li key={v.id}>{new Date(v.started_at).toLocaleString()}: {v.reason}</li>)}</ul> : null}
    </section>
  );
}
