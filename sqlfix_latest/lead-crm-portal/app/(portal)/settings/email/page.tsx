"use client";

import { useLiveLoader } from "@/lib/live";
import { useCallback, useEffect, useState } from "react";
import Link from "next/link";
import { getTenantId } from "@/lib/tenant";
import { getApiBase } from "@/lib/config";
import { getSupabase } from "@/lib/supabaseClient";
import { Badge, ConfirmDialog, PageHeader, Notice, Panel, StatusBadge } from "@/components/ui/Primitives";
import { CopyButton } from "@/components/ui/CopyButton";
import { Icon } from "@/components/ui/Icon";
import { DeliverabilityPanel } from "@/components/email/DeliverabilityPanel";

type DnsRec = { type?: string; name?: string; value?: string; found?: boolean };
type Settings = {
  domain?: string;
  from_email?: string;
  from_name?: string;
  reply_to?: string;
  domain_verified?: boolean;
  dns_records?: DnsRec[];
};

async function authHeaders(): Promise<Record<string, string>> {
  const h: Record<string, string> = { "Content-Type": "application/json" };
  try {
    const sb = getSupabase();
    const { data } = await sb.auth.getSession();
    const token = data.session?.access_token;
    if (token) h["Authorization"] = `Bearer ${token}`;
  } catch {
    /* optional in dev */
  }
  const tid = getTenantId();
  if (tid) h["X-Tenant-Id"] = tid;
  return h;
}

export default function EmailSettingsPage() {
  const [form, setForm] = useState({ domain: "", from_name: "", from_email: "", reply_to: "" });
  const [settings, setSettings] = useState<Settings | null>(null);
  const [ready, setReady] = useState<boolean | null>(null);
  const [msg, setMsg] = useState("");
  const [err, setErr] = useState("");
  const [busy, setBusy] = useState(false);
  const [removing, setRemoving] = useState(false);
  const [lastChecked, setLastChecked] = useState("");
  const [pollingExpired, setPollingExpired] = useState(false);

  const tid = typeof window !== "undefined" ? getTenantId() : "";
  const call = useCallback(async (path: string, method = "GET", body?: object) => {
    const r = await fetch(`${getApiBase()}/crm/${tid}/email-settings${path}`, {
      method, headers: await authHeaders(), credentials: "include", body: body ? JSON.stringify(body) : undefined,
    });
    const j = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(typeof j.detail === "string" ? j.detail : j.error || r.statusText);
    return j;
  }, [tid]);

  const load = useCallback(async () => {
    if (!tid) { setReady(true); return; }
    try {
      const j = await call("");
      const s: Settings | null = j.settings?.domain ? j.settings : null;
      setReady(!!j.ses_account_ready);
      setSettings(s);
      if (s) setForm({ domain: s.domain || "", from_name: s.from_name || "", from_email: s.from_email || "", reply_to: s.reply_to || "" });
    } catch (e: any) {
      setReady(true);
      setErr(e?.message || "Could not load the email settings.");
    }
  }, [tid, call]);

  useEffect(() => { load(); }, [load]);

  const verified = !!settings?.domain_verified;
  const pending = !!settings && !verified;
  const records = settings?.dns_records || [];

  const checkNow = useCallback(async () => {
    const j = await call("/check", "POST");
    setLastChecked(new Date().toLocaleTimeString());
    await load();
    return !!j.verified;
  }, [call, load]);

  // Checks by itself while the records are missing; only an owner or admin may, so a refusal is ignored here.
  const poll = useCallback(async () => {
    if (pending) await checkNow().catch(() => {});
  }, [pending, checkNow]);
  useLiveLoader(poll, pending ? 20000 : 0, [pending, tid], { onDeadline: () => setPollingExpired(true) });

  async function run(action: () => Promise<string>) {
    setBusy(true);
    setErr("");
    setMsg("");
    try {
      setMsg(await action());
    } catch (e: any) {
      setErr(e?.message || "That did not work. Try again.");
    } finally {
      setBusy(false);
    }
  }

  const connect = () => run(async () => {
    const j = await call("/domain", "POST", form);
    await load();
    return j.verified ? "Your domain is verified and ready." : "Saved. Add the DNS records below; this page checks by itself.";
  });
  const check = () => run(async () => {
    setPollingExpired(false);
    return (await checkNow()) ? "Your domain is verified and ready." : "Some records are not found yet. DNS can take from a few minutes to 72 hours.";
  });
  const sendTest = () => run(async () => `Test sent to ${(await call("/test", "POST")).to}.`);
  const remove = () => {
    setRemoving(false);
    return run(async () => {
      await call("/domain", "DELETE");
      setForm({ domain: "", from_name: "", from_email: "", reply_to: "" });
      await load();
      return "Domain removed.";
    });
  };

  const field = (key: keyof typeof form, label: string, placeholder: string, hint?: string, wide = false) => (
    <div className={wide ? "sm:col-span-2" : ""}>
      <label htmlFor={`email-${key}`} className="field-label">{label}</label>
      <input id={`email-${key}`} className="input" placeholder={placeholder} value={form[key]} onChange={(e) => setForm({ ...form, [key]: e.target.value })} />
      {hint ? <p className="field-hint">{hint}</p> : null}
    </div>
  );
  const status = ready === null ? ["processing", "Checking"] : !ready ? ["blocked", "Not available"] : verified ? ["verified", "Verified"] : pending ? ["pending", "Awaiting DNS"] : ["draft", "Not connected"];

  return (
    <div className="page max-w-5xl">
      <PageHeader eyebrow="Workspace settings" title="Email & domain" description="Send from your own address. Add a few DNS records once; we do the sending and bring replies back into your CRM." meta={<><StatusBadge status={status[0]} label={status[1]} />{lastChecked ? <span className="tabular-nums">Last check {lastChecked}</span> : null}</>} />

      {ready === false ? <Notice tone="warning" title="Not switched on yet">Sending from your own domain is not available on this server yet. Please contact support.</Notice> : null}
      {pollingExpired && pending ? <Notice tone="warning" title="Automatic checking paused">Click Check now after you have added the records.</Notice> : null}
      {msg ? <Notice tone="success">{msg}</Notice> : null}
      {err ? <Notice tone="danger" title="That did not work">{err}</Notice> : null}

      <Panel
        title="1. Your sender"
        description="The name and address your leads will see."
        footer={<>
          <span className="min-w-0">{settings ? <button type="button" className="btn-ghost btn-sm" disabled={busy} onClick={() => setRemoving(true)}>Remove domain</button> : null}</span>
          <button type="button" className="btn-primary" disabled={busy || !ready || !form.domain.trim()} onClick={connect}>{busy ? "Working…" : settings ? "Save" : "Connect domain"}</button>
        </>}
      >
        <div className="grid gap-4 sm:grid-cols-2">
          {field("domain", "Domain", "youragency.com", "Without https://.", true)}
          {field("from_name", "From name", "Sam at Your Agency")}
          {field("from_email", "From email", "sam@youragency.com")}
          {field("reply_to", "Send a copy of each reply to", "you@youragency.com", "Your sign-in email or an address on this domain. Replies always appear in the CRM.", true)}
        </div>
      </Panel>

      {records.length > 0 && (
        <Panel
          title="2. DNS records"
          description="Add these where your domain is managed (Cloudflare, GoDaddy, Namecheap and so on)."
          bodyClassName="p-0"
          footer={<>
            <CopyButton label="Copy all for my web person" value={records.map((r) => `${r.type}  ${r.name}  ${r.value}`).join("\n")} />
            <button type="button" className="btn-ghost" disabled={busy} onClick={check}><Icon name="check" size={13} aria-hidden="true" />Check now</button>
          </>}
        >
          <div className="overflow-x-auto">
            <table className="data-table">
              <caption className="sr-only">DNS records to add</caption>
              <thead><tr><th scope="col">Type</th><th scope="col">Name / Host</th><th scope="col">Value / Target</th><th scope="col">Status</th></tr></thead>
              <tbody>
                {records.map((r) => (
                  <tr key={r.name}>
                    <td><Badge tone="neutral" className="font-mono">{r.type}</Badge></td>
                    <td className="break-all font-mono text-xs">{r.name} <CopyButton value={r.name} /></td>
                    <td className="break-all font-mono text-xs">{r.value} <CopyButton value={r.value} /></td>
                    <td><Badge tone={r.found ? "success" : "warn"}>{r.found ? "Found" : "Missing"}</Badge></td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </Panel>
      )}

      {settings ? (
        <Panel title="3. Try it" description={verified ? `Ready: mail goes out from ${settings.from_email}.` : "Unlocks when every record is found."}>
          <div className="flex flex-wrap items-center gap-2">
            <button type="button" className="btn-primary" disabled={busy || !verified} onClick={sendTest}>Send me a test</button>
            {verified ? <Link href="/leads" className="btn-ghost">Go to Leads<Icon name="arrow" size={13} aria-hidden="true" /></Link> : null}
          </div>
        </Panel>
      ) : null}

      <DeliverabilityPanel />

      <ConfirmDialog open={removing} danger title="Remove this domain?" description="Mail will no longer be sent from it. You can connect it again later." confirmLabel="Remove domain" onConfirm={remove} onClose={() => setRemoving(false)} />
    </div>
  );
}
