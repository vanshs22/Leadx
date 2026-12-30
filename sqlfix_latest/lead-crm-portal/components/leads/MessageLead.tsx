"use client";

import { useState } from "react";
import { Notice, Panel } from "@/components/ui/Primitives";
import { crmWork } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";

/** One text, WhatsApp or call at a time, through the customer's own Twilio. */
export function MessageLead({ assignmentId, onSent }: { assignmentId: string; onSent?: () => void }) {
  const [channel, setChannel] = useState<"sms" | "whatsapp" | "call">("sms");
  const [body, setBody] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<{ ok: boolean; text: string } | null>(null);
  async function send(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true); setResult(null);
    try { const r = await crmWork.message(getTenantId(), assignmentId, { channel, body }); setResult({ ok: true, text: r.title }); setBody(""); onSent?.(); }
    catch (caught) { setResult({ ok: false, text: caught instanceof Error ? caught.message : "Could not send." }); }
    finally { setBusy(false); }
  }
  return (
    <Panel title="Text or call" description="Uses your Twilio account. Text only people who agreed to hear from you.">
      <form onSubmit={send} className="space-y-2">
        <select className="input" aria-label="Channel" value={channel} onChange={(e) => setChannel(e.target.value as "sms" | "whatsapp" | "call")}><option value="sms">Text message</option><option value="whatsapp">WhatsApp</option><option value="call">Call (rings your phone first)</option></select>
        {channel !== "call" ? <textarea className="input" aria-label="Message" rows={3} maxLength={1000} required value={body} onChange={(e) => setBody(e.target.value)} /> : null}
        <button type="submit" className="btn-secondary btn-sm" disabled={busy}>{busy ? "Working…" : channel === "call" ? "Start call" : "Send"}</button>
        {result ? <Notice tone={result.ok ? "success" : "danger"}>{result.text}</Notice> : null}
      </form>
    </Panel>
  );
}
