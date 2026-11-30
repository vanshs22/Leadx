"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { crm } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";

/** "312 of 500 leads" in the top bar; turns amber at 80% and links to pricing, so running out is never a surprise. */
export function UsageMeter() {
  const [q, setQ] = useState<{ used: number; reserved: number; limit: number; rollover?: number } | null>(null);
  useEffect(() => {
    const load = () => {
      const tid = getTenantId();
      if (tid) crm.searchQuota(tid).then(setQ).catch(() => setQ(null));
    };
    load();
    window.addEventListener("leadx:tenant-ready", load);
    return () => window.removeEventListener("leadx:tenant-ready", load);
  }, []);
  if (!q || !q.limit) return null;
  const total = q.limit + (q.rollover || 0);
  const spent = q.used + q.reserved;
  const pct = Math.min(100, Math.round((spent / total) * 100));
  const high = pct >= 80;
  return (
    <Link href="/settings/billing" className="quiet-action" title={`${q.used} delivered, ${q.reserved} reserved for running searches, ${total} this month`}>
      <span className="tabular-nums">{spent.toLocaleString()} / {total.toLocaleString()} leads</span>
      <span className="h-1.5 w-14 overflow-hidden rounded-full bg-surface-3" role="progressbar" aria-label="Monthly leads used" aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
        <span className={`block h-full rounded-full ${high ? "bg-signal-500" : "bg-brand-500"}`} style={{ width: `${pct}%` }} />
      </span>
    </Link>
  );
}
