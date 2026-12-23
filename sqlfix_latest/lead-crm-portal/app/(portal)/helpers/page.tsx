"use client";

import Link from "next/link";
import { useCallback, useEffect, useState } from "react";
import { crm, type TeamMember } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";
import { Notice, PageHeader, StatusBadge } from "@/components/ui/Primitives";
import { DataState } from "@/components/ui/States";

export default function HelpersPage() {
  const [team, setTeam] = useState<TeamMember[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState("");
  const [message, setMessage] = useState<{ tone: "success" | "danger"; text: string } | null>(null);
  const load = useCallback(async () => {
    setError(null);
    try { setTeam((await crm.team(getTenantId())).team); } catch (caught) { setError(caught); } finally { setLoading(false); }
  }, []);
  useEffect(() => { void load(); }, [load]);

  async function run(member: TeamMember) {
    setBusy(member.id); setMessage(null);
    try { await crm.runMember(getTenantId(), member.id); setMessage({ tone: "success", text: `${member.name} started.` }); await load(); }
    catch (caught) { setMessage({ tone: "danger", text: caught instanceof Error ? caught.message : "Could not start this agent." }); }
    finally { setBusy(""); }
  }

  return <div className="page space-y-5">
    <PageHeader eyebrow="Workspace" title="Helpers" description="Six helpers. Each shows what it last did. Runs from here use no paid data provider, and nothing is sent without your approval." actions={<button className="btn-secondary" onClick={() => void load()}>Refresh</button>} />
    {message ? <Notice tone={message.tone}>{message.text}</Notice> : null}
    <DataState loading={loading} error={error} onRetry={() => void load()} isEmpty={false}>
      <div className="grid gap-4 md:grid-cols-2 xl:grid-cols-3">
        {team.map((m) => <article key={m.id} aria-label={m.name} className="card-pad flex flex-col gap-3">
          <div><h2 className="section-title text-base">{m.name}</h2><p className="mt-1 text-sm text-ink-muted">{m.goal}</p></div>
          <ul className="space-y-1.5 text-xs text-ink-muted">
            {m.proof.slice(0, 3).map((p) => <li key={p.tool} className="flex items-center justify-between gap-2"><span>{p.tool.replace(/_/g, " ")}{p.finished_at ? ` · ${new Date(p.finished_at).toLocaleString()}` : ""}</span><StatusBadge status={p.status} /></li>)}
            {!m.proof.length ? <li>No runs yet.</li> : null}
          </ul>
          <div className="mt-auto">
            {m.can_run
              ? <><button type="button" className="btn-primary btn-sm" aria-label={`Run ${m.name}`} disabled={!!busy} onClick={() => void run(m)}>{busy === m.id ? "Starting…" : "Run"}</button>{m.max_leads ? <span className="ml-2 text-xs text-ink-faint">your {m.max_leads} newest leads</span> : null}</>
              : <Link href="/orders" className="btn-secondary btn-sm">Order leads</Link>}
          </div>
        </article>)}
      </div>
    </DataState>
  </div>;
}
