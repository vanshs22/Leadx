"use client";

import { useEffect, useState } from "react";
import { Panel } from "@/components/ui/Primitives";
import { crmWork, type SourceResult } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";

export function BySource() {
  const [rows, setRows] = useState<SourceResult[] | null>(null);
  useEffect(() => { crmWork.bySource(getTenantId()).then((r) => setRows(r.sources)).catch(() => setRows([])); }, []);
  if (!rows?.length) return null;
  return (
    <Panel title="Where results come from" description="Leads delivered in the last 90 days, by where they were found." bodyClassName="p-0">
      <div className="overflow-x-auto">
        <table className="w-full text-[0.8125rem] tabular-nums">
          <thead><tr>{["Source", "Leads", "Replied", "Meetings", "Won", "Value won"].map((h, i) => <th key={h} scope="col" className={`label px-4 py-2 ${i ? "text-right" : "text-left"}`}>{h}</th>)}</tr></thead>
          <tbody>{rows.map((r) => <tr key={r.source} className="border-t border-line"><th scope="row" className="px-4 py-2 text-left font-medium text-ink">{r.source.replace(/_/g, " ")}</th>{[r.leads, r.replied, r.meetings, r.won, r.revenue].map((v, i) => <td key={i} className="px-4 py-2 text-right text-ink-muted">{v.toLocaleString()}</td>)}</tr>)}</tbody>
        </table>
      </div>
    </Panel>
  );
}
