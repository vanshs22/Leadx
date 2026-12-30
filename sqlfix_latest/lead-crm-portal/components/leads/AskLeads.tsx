"use client";

import { useState } from "react";
import { crm, type AskAnswer } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";
import { Notice, Panel } from "@/components/ui/Primitives";

/** One question about each chosen business, answered only with a line its website really has. */
export function AskLeads({ ids }: { ids: string[] }) {
  const [question, setQuestion] = useState("");
  const [answers, setAnswers] = useState<AskAnswer[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  async function ask(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true); setError(""); setAnswers([]);
    try { setAnswers((await crm.askLeads(getTenantId(), question, ids.slice(0, 25))).answers); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "Could not ask."); }
    finally { setBusy(false); }
  }
  return <Panel title="Ask their website" description={ids.length > 25 ? "The first 25 chosen leads are asked." : "For example: do they offer emergency call-outs?"}>
    <form onSubmit={ask} className="flex flex-wrap gap-2">
      <input aria-label="Question about the business" className="input min-w-0 flex-1" value={question} minLength={4} maxLength={200} required onChange={(e) => setQuestion(e.target.value)} />
      <button type="submit" className="btn-primary" disabled={busy}>{busy ? "Reading…" : "Ask"}</button>
    </form>
    {error ? <Notice tone="danger">{error}</Notice> : null}
    {answers.length ? <ul className="mt-3 divide-y divide-line text-[0.8125rem]">
      {answers.map((a) => <li key={a.assignment_id} className="py-2">
        <span className="font-medium text-ink">{a.name || "Lead"}</span>: <span className="text-ink-muted">{a.answer}{a.why ? ` (${a.why})` : ""}</span>
        {a.quote ? <blockquote className="mt-1 border-l-2 border-line pl-2 text-xs text-ink-faint">{a.quote} {a.page ? <a className="link" href={a.page} target="_blank" rel="noreferrer">page</a> : null}</blockquote> : null}
      </li>)}
    </ul> : null}
  </Panel>;
}
