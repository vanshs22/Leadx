"use client";

import { useEffect, useState } from "react";
import Link from "next/link";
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
    {data.launch ? <StatGrid cols={3}>
      <StatCard label="Workspaces" value={data.launch.workspaces} hint={`${data.launch.signups_7_days} joined in the last 7 days`} />
      <StatCard label="Got a first lead" value={data.launch.got_first_lead} hint={data.launch.minutes_to_first_lead == null ? undefined : `${data.launch.minutes_to_first_lead} minutes after signup for the middle customer`} />
      <StatCard label="Paying" value={data.launch.paying} hint={`${data.launch.at_risk} customers at risk`} />
    </StatGrid> : null}
    <DataTable caption="Customer health"><thead><tr><th>Customer</th><th>Plan</th><th>Watch</th><th>This month</th><th>Good, 7 days</th><th>Reported bad</th><th>Failed jobs</th><th>Provider cost</th></tr></thead>
      <tbody>{[...data.customers].sort((a, b) => Number(!!b.risk) - Number(!!a.risk) || Number(!!b.paying) - Number(!!a.paying)).slice(0, 200).map((c) => <tr key={c.tenant_id}>
        <td><Link className="link" href={`/admin/tenants/${c.tenant_id}`}>{c.name}</Link></td><td>{c.plan}{c.paying ? " (paying)" : ""}</td><td>{c.risk || "OK"}</td><td>{c.month_delivered} / {c.month_limit}</td><td>{c.week_good}</td><td>{c.week_bad}</td><td>{c.week_failed_jobs}</td><td>${Number(c.month_cost_usd || 0).toFixed(2)}</td>
      </tr>)}</tbody></DataTable>
  </section>;
}
