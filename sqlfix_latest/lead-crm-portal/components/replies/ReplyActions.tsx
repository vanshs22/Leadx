"use client";

import { useState } from "react";
import { crmExtras, crmWork } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";

/** Answer, snooze, hand over or close one reply. Nothing is sent until Send is pressed. */
export function ReplyActions({ reply, team, canAnswer, onChange }: { reply: any; team: string[]; canAnswer: boolean; onChange: () => void }) {
  const [open, setOpen] = useState(false);
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const [advice, setAdvice] = useState<string[]>([]);
  const meta = reply.metadata || {};

  async function run(work: () => Promise<unknown>) {
    setBusy(true); setNote("");
    try { await work(); onChange(); }
    catch (caught) { setNote(caught instanceof Error ? caught.message : "Could not do that."); }
    finally { setBusy(false); }
  }
  const set = (body: { snooze_days?: number; assigned_to?: string; done?: boolean }) => run(() => crmWork.setReply(getTenantId(), reply.id, body));
  async function check() {
    try { const r = await crmExtras.emailLint(getTenantId(), "", text.replace(/\n/g, "<br>")); setAdvice(r.body?.issues.map((i) => i.message) || []); }
    catch { setAdvice([]); }
  }

  return (
    <div className="mt-2 space-y-2">
      <div className="flex flex-wrap items-center gap-2">
        {canAnswer && !meta.answered_at ? <button type="button" className="btn-secondary btn-sm" aria-expanded={open} onClick={() => setOpen(!open)}>Reply</button> : null}
        {meta.answered_at ? <span className="text-xs text-ink-muted">Answered {new Date(meta.answered_at).toLocaleDateString()}</span> : null}
        <button type="button" className="btn-ghost btn-sm" disabled={busy} onClick={() => void set({ done: !meta.done })}>{meta.done ? "Reopen" : "Done"}</button>
        {!meta.done ? <button type="button" className="btn-ghost btn-sm" disabled={busy} onClick={() => void set({ snooze_days: meta.snoozed_until ? 0 : 3 })}>{meta.snoozed_until ? "Unsnooze" : "Snooze 3 days"}</button> : null}
        {team.length > 1 ? (
          <select className="select h-8 w-auto text-xs" aria-label="Who handles this reply" value={meta.assigned_to || ""} disabled={busy} onChange={(e) => void set({ assigned_to: e.target.value })}>
            <option value="">No owner</option>{team.map((t) => <option key={t}>{t}</option>)}
          </select>
        ) : null}
      </div>
      {open && !meta.answered_at ? (
        <form className="space-y-2" onSubmit={(e) => { e.preventDefault(); void run(() => crmWork.answerReply(getTenantId(), reply.id, text)); }}>
          <textarea className="textarea min-h-[90px]" aria-label="Your reply" required maxLength={5000} value={text} onChange={(e) => setText(e.target.value)} onBlur={() => void check()} />
          {advice.length ? <ul className="list-disc pl-5 text-xs text-ink-muted">{advice.map((a) => <li key={a}>{a}</li>)}</ul> : null}
          <button type="submit" className="btn-primary btn-sm" disabled={busy || !text.trim()}>{busy ? "Sending…" : "Send"}</button>
        </form>
      ) : null}
      {note ? <p role="alert" className="text-xs text-rust-700 dark:text-rust-300">{note}</p> : null}
    </div>
  );
}
