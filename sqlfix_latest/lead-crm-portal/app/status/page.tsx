"use client";

import { clearVisibleInterval, setVisibleInterval } from "@/lib/live";
import { useEffect, useState } from "react";
import { getApiBase } from "@/lib/config";

type Status = { api: string; database: string; background_jobs: string; checked_at: string };

export default function StatusPage() {
  const [status, setStatus] = useState<Status | null>(null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const check = () => fetch(`${getApiBase()}/public/status`, { cache: "no-store" })
      .then((r) => (r.ok ? r.json() : Promise.reject(r.status)))
      .then((s) => { setStatus(s); setFailed(false); })
      .catch(() => setFailed(true));
    void check();
    const timer = setVisibleInterval(check, 60_000);
    return () => clearVisibleInterval(timer);
  }, []);
  const rows: Array<[string, string]> = [["Service", failed ? "down" : status?.api ?? "checking"], ["Database", failed ? "unknown" : status?.database ?? "checking"], ["Background jobs", failed ? "unknown" : status?.background_jobs ?? "checking"]];
  return <main className="mx-auto min-h-screen max-w-md px-5 py-16 text-ink">
    <h1 className="font-display text-2xl font-semibold">Acelune status</h1>
    <ul className="mt-6 divide-y divide-line rounded-xl border border-line bg-surface-2">
      {rows.map(([name, value]) => <li key={name} className="flex justify-between px-4 py-3 text-sm"><span>{name}</span><span className={value === "ok" ? "text-ink" : "font-semibold"}>{value === "ok" ? "Working" : value}</span></li>)}
    </ul>
    {status && !failed ? <p className="mt-3 text-xs text-ink-faint">Checked {new Date(status.checked_at).toLocaleString()}</p> : null}
  </main>;
}
