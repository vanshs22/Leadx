"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { crm } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";

/** The kind of lead that is closest to its limit, in the top bar; turns amber at 80%, so running out is never a surprise. */
export function UsageMeter() {
  const [q, setQ] = useState<Awaited<ReturnType<typeof crm.searchQuota>> | null>(null);
  useEffect(() => {
    const load = () => {
      const tid = getTenantId();
      if (tid) crm.searchQuota(tid).then(setQ).catch(() => setQ(null));
    };
    load();
    window.addEventListener("leadx:tenant-ready", load);
    return () => window.removeEventListener("leadx:tenant-ready", load);
  }, []);
  if (!q) return null;
  const kinds = [{ name: "list", spent: q.list?.used || 0, total: (q.list?.limit || 0) + (q.list?.extra || 0) }, { name: "verified", spent: q.used + q.reserved, total: q.limit + (q.rollover || 0) }]
    .filter((k) => k.total > 0).map((k) => ({ ...k, pct: Math.min(100, Math.round((k.spent / k.total) * 100)) })).sort((x, y) => y.pct - x.pct);
  if (!kinds.length) return null;
  const { name, spent, total, pct } = kinds[0];
  const high = pct >= 80;
  return (
    <Link href="/settings/billing" className="quiet-action" title={kinds.map((k) => `${k.spent.toLocaleString()} of ${k.total.toLocaleString()} ${k.name} leads used this month`).join(", ")}>
      <span className="tabular-nums">{spent.toLocaleString()} / {total.toLocaleString()} {name} leads</span>
      <span className="h-1.5 w-14 overflow-hidden rounded-full bg-surface-3" role="progressbar" aria-label={`Monthly ${name} leads used`} aria-valuenow={pct} aria-valuemin={0} aria-valuemax={100}>
        <span className={`block h-full rounded-full ${high ? "bg-signal-500" : "bg-brand-500"}`} style={{ width: `${pct}%` }} />
      </span>
    </Link>
  );
}
