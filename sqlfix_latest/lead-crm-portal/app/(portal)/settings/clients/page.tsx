"use client";

import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { agency, type AgencyClient } from "@/lib/api";
import { getApiBase } from "@/lib/config";
import { getTenantId } from "@/lib/tenant";
import { Notice, PageHeader, Panel, StatCard, StatGrid } from "@/components/ui/Primitives";
import { DataState, EmptyState, LoadingRows } from "@/components/ui/States";

type Data = Awaited<ReturnType<typeof agency.clients>>;
const n = (x: number | null | undefined) => Number(x || 0).toLocaleString();

export default function ClientsPage() {
  const [data, setData] = useState<Data | null>(null), [error, setError] = useState<unknown>(null), [loading, setLoading] = useState(true);
  const [msg, setMsg] = useState<{ tone: "success" | "danger"; text: string } | null>(null), [link, setLink] = useState(""), [busy, setBusy] = useState(false);
  const [name, setName] = useState(""), [listed, setListed] = useState(0), [verified, setVerified] = useState(0);
  const [proven, setProven] = useState(0);

  const load = useCallback(async () => {
    try { setData(await agency.clients(getTenantId())); setError(null); } catch (caught) { setError(caught); } finally { setLoading(false); }
  }, []);
  useEffect(() => { void load(); }, [load]);

  /** Every action: run, say what happened, show the new numbers. */
  async function run(action: () => Promise<string>) {
    setBusy(true); setMsg(null); setLink("");
    try { const text = await action(); await load(); setMsg({ tone: "success", text }); }  // reload first: it resets the inputs
    catch (caught) { setMsg({ tone: "danger", text: caught instanceof Error ? caught.message : "That did not work. Please try again." }); }
    finally { setBusy(false); }
  }

  const create = (e: React.FormEvent) => {
    e.preventDefault();
    void run(async () => {
      await agency.create(getTenantId(), { name: name.trim(), quota: verified, list_quota: listed, proven_quota: proven });
      setName(""); setListed(0); setVerified(0); setProven(0);
      return "Client workspace created. Invite the client so they can sign in.";
    });
  };
  const invite = (c: AgencyClient) => {
    const email = window.prompt(`Email of the person at ${c.name}`)?.trim();
    if (email) void run(async () => {
      const r = await agency.invite(getTenantId(), c.id, email);
      if (!r.ok) throw new Error(r.error === "already_member" ? "This person already has access." : "The invite could not be created.");
      setLink(r.invite_url || "");
      return r.email_sent ? `Invite sent to ${email}.` : "The invite is ready. Copy the link and send it to your client.";
    });
  };
  const report = (c: AgencyClient) => void run(async () => {
    const r = await agency.report(getTenantId(), c.id);
    setLink(new URL(`${getApiBase()}${r.share_path}`, window.location.origin).href);
    return `Report for ${c.name} is ready. The link works for 7 days.`;
  });

  const full = data ? data.clients.length >= data.max_clients : false;
  return (
    <div className="page">
      <PageHeader eyebrow="Workspace settings" title="Client workspaces" description="Give each client their own workspace and a share of your leads." />
      {msg ? <Notice tone={msg.tone} onDismiss={() => setMsg(null)}>{msg.text}</Notice> : null}
      {link ? <Panel title="Link to share"><input aria-label="Link to share" className="input font-mono text-xs" readOnly value={link} onFocus={(e) => e.target.select()} /></Panel> : null}
      <DataState loading={loading} error={error} onRetry={() => void load()} skeleton={<div className="card"><LoadingRows rows={4} cols={4} /></div>}>
        {data && data.max_clients === 0 ? (
          <Panel title="Not in your plan"><EmptyState title="Client workspaces come with Enriched, Proven and Agency" hint="Enriched and Proven have room for 5 clients, Agency for 25." action={<Link href="/pricing" className="btn-primary">View plans</Link>} /></Panel>
        ) : data ? <>
          <StatGrid cols={4}>
            <StatCard label="Clients" value={`${data.clients.length} of ${data.max_clients}`} />
            <StatCard label="List leads left to give" value={n(data.quota.unallocated_list)} hint="Or to use yourself" />
            <StatCard label="Verified leads left to give" value={n(data.quota.unallocated)} hint="Or to use yourself" />
            <StatCard label="Proven leads left to give" value={n(data.quota.unallocated_proven ?? 0)} hint="Or to use yourself" />
          </StatGrid>
          <Panel title="Your clients" description="Monthly shares come out of your own plan. Results are for the last 30 days." bodyClassName="p-0">
            {data.clients.length ? (
              <div className="overflow-x-auto">
                <table className="data-table !min-w-[720px]">
                  <caption className="sr-only">Client workspaces</caption>
                  <thead><tr><th scope="col">Client</th><th scope="col">List / verified / proven a month</th><th scope="col">Delivered</th><th scope="col">Booked</th><th scope="col">Won</th><th scope="col"><span className="sr-only">Actions</span></th></tr></thead>
                  <tbody>{data.clients.map((c) => <ClientRow key={`${c.id}:${c.quota}:${c.list_quota}:${c.proven_quota}`} client={c} busy={busy} onInvite={() => invite(c)} onReport={() => report(c)}
                    onSave={(quota, list_quota, proven_quota) => void run(async () => { await agency.setQuota(getTenantId(), c.id, { quota, list_quota, proven_quota }); return `${c.name} now has ${n(list_quota)} list, ${n(quota)} verified and ${n(proven_quota)} proven leads a month.`; })} />)}</tbody>
                </table>
              </div>
            ) : <EmptyState title="No clients yet" hint="Add the first one below." />}
          </Panel>
          <Panel title="Add a client" description={full ? "Your plan has no room for another client." : undefined}>
            <form className="grid items-end gap-4 sm:grid-cols-5" onSubmit={create}>
              <div><label className="field-label" htmlFor="client-name">Name</label><input id="client-name" className="input" required maxLength={120} value={name} onChange={(e) => setName(e.target.value)} /></div>
              <div><label className="field-label" htmlFor="client-list">List leads a month</label><input id="client-list" className="input tabular-nums" type="number" min={0} value={listed} onChange={(e) => setListed(Math.max(0, Math.floor(Number(e.target.value)) || 0))} /></div>
              <div><label className="field-label" htmlFor="client-verified">Verified leads a month</label><input id="client-verified" className="input tabular-nums" type="number" min={0} value={verified} onChange={(e) => setVerified(Math.max(0, Math.floor(Number(e.target.value)) || 0))} /></div>
              <div><label className="field-label" htmlFor="client-proven">Proven leads a month</label><input id="client-proven" className="input tabular-nums" type="number" min={0} value={proven} onChange={(e) => setProven(Math.max(0, Math.floor(Number(e.target.value)) || 0))} /></div>
              <button type="submit" className="btn-primary" disabled={busy || full || !name.trim()}>Add client</button>
            </form>
          </Panel>
        </> : null}
      </DataState>
    </div>
  );
}

function ClientRow({ client: c, busy, onSave, onInvite, onReport }: { client: AgencyClient; busy: boolean; onSave: (quota: number, listQuota: number, provenQuota: number) => void; onInvite: () => void; onReport: () => void }) {
  const [listed, setListed] = useState(Number(c.list_quota ?? c.quota ?? 0)), [verified, setVerified] = useState(Number(c.quota || 0));
  const [proven, setProven] = useState(Number(c.proven_quota || 0));
  const changed = listed !== Number(c.list_quota ?? c.quota ?? 0) || verified !== Number(c.quota || 0) || proven !== Number(c.proven_quota || 0);
  return (
    <tr>
      <td className="font-medium text-ink">{c.name}</td>
      <td>
        <div className="flex items-center gap-2">
          <input aria-label={`List leads a month for ${c.name}`} className="input h-9 w-24 tabular-nums" type="number" min={0} value={listed} onChange={(e) => setListed(Math.max(0, Math.floor(Number(e.target.value)) || 0))} />
          <input aria-label={`Verified leads a month for ${c.name}`} className="input h-9 w-24 tabular-nums" type="number" min={0} value={verified} onChange={(e) => setVerified(Math.max(0, Math.floor(Number(e.target.value)) || 0))} />
          <input aria-label={`Proven leads a month for ${c.name}`} className="input h-9 w-24 tabular-nums" type="number" min={0} value={proven} onChange={(e) => setProven(Math.max(0, Math.floor(Number(e.target.value)) || 0))} />
          {changed ? <button type="button" className="btn-primary btn-sm" disabled={busy} onClick={() => onSave(verified, listed, proven)}>Save</button> : null}
        </div>
      </td>
      <td className="tabular-nums">{n(c.delivered)}</td><td className="tabular-nums">{n(c.booked)}</td><td className="tabular-nums">{n(c.won)}</td>
      <td><div className="flex justify-end gap-2"><button type="button" className="btn-secondary btn-sm" disabled={busy} onClick={onInvite}>Invite</button><button type="button" className="btn-secondary btn-sm" disabled={busy} onClick={onReport}>Report</button></div></td>
    </tr>
  );
}
