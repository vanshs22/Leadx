"use client";

import { useEffect, useState } from "react";
import { admin } from "@/lib/admin";
import { DataTable, Notice, StatCard, StatGrid } from "@/components/ui/Primitives";

type Health = Awaited<ReturnType<typeof admin.customerHealth>>;

export function CustomerHealth() {
  const [data, setData] = useState<Health | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => { admin.customerHealth().then(setData).catch(() => setFailed(true)); }, []);
  if (failed) return <Notice tone="warning">Customer health needs the newest database file.</Notice>;
  if (!data) return null;
  return <section className="space-y-3">
    <StatGrid cols={3}>
      <StatCard label="Good leads, last 7 days" value={data.week_good_leads} />
      <StatCard label="Provider spend this month" value={`$${data.month_provider_spend_usd}`} />
      <StatCard label="Provider cost per lead" value={data.cost_per_lead_usd == null ? "—" : `$${data.cost_per_lead_usd}`} />
    </StatGrid>
    <DataTable caption="Customer health"><thead><tr><th>Customer</th><th>Plan</th><th>This month</th><th>Good, 7 days</th><th>Reported bad</th><th>Failed jobs</th></tr></thead>
      <tbody>{data.customers.slice(0, 200).map((c) => <tr key={c.tenant_id}><td>{c.name}</td><td>{c.plan}</td><td>{c.month_delivered} / {c.month_limit}</td><td>{c.week_good}</td><td>{c.week_bad}</td><td>{c.week_failed_jobs}</td></tr>)}</tbody></DataTable>
  </section>;
}
