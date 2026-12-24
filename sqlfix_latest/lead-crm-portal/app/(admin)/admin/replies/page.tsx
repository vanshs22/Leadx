"use client";
import { useCallback, useEffect, useState } from "react";
import { adminExtras, type UnmatchedReply } from "@/lib/admin";
import { DataTable, FilterBar, PageHeader } from "@/components/ui/Primitives";
import { DataState, EmptyState } from "@/components/ui/States";
const CATEGORY_STYLE: Record<string, string> = { positive: "bg-signal-50 text-signal-700 dark:bg-signal-500/15 dark:text-signal-300", negative: "bg-rust-50 text-rust-700 dark:bg-rust-900/30 dark:text-rust-300", opt_out: "bg-surface-3 text-ink-faint", question: "bg-brand-50 text-brand-700 dark:bg-brand-500/15 dark:text-brand-300", unclassified: "bg-surface-3 text-ink-muted" }; const CATEGORIES = ["", "positive", "question", "negative", "opt_out", "unclassified"];
function HeldReplies() {
  const [held, setHeld] = useState<UnmatchedReply[]>([]), [busy, setBusy] = useState(""), [error, setError] = useState("");
  const load = useCallback(async () => { try { setHeld((await adminExtras.unmatchedReplies()).replies || []); setError(""); } catch { setError("Held replies could not be loaded."); } }, []);
  useEffect(() => { void load(); }, [load]);
  async function resolve(id: string, tenantId: string | null) {
    setBusy(id);
    try { await adminExtras.resolveReply(id, tenantId); await load(); } catch { setError("That reply could not be handled. Try again."); } finally { setBusy(""); }
  }
  if (!held.length && !error) return null;
  return <section className="card space-y-3 p-4" aria-label="Replies that need a client">
    <div><h2 className="text-sm font-semibold text-ink">Which client is this reply for?</h2><p className="text-xs text-ink-muted">More than one client emailed this address, so Acelune did not guess.</p></div>
    {error ? <p role="alert" className="text-sm text-rust-600 dark:text-rust-300">{error}</p> : null}
    <ul className="divide-y divide-line">{held.map((r) => <li key={r.id} className="space-y-2 py-3">
      <p className="text-sm text-ink"><strong>{r.from_email}</strong> · {r.subject || "No subject"}</p>
      <p className="whitespace-pre-wrap text-xs text-ink-muted">{(r.body_text || "").slice(0, 400)}</p>
      <div className="flex flex-wrap gap-2">{r.candidates.map((c) => <button key={c.id} type="button" className="btn-secondary" disabled={busy === r.id} onClick={() => void resolve(r.id, c.id)}>{c.name}</button>)}
        <button type="button" className="btn-ghost" disabled={busy === r.id} onClick={() => void resolve(r.id, null)}>Dismiss</button></div>
    </li>)}</ul>
  </section>;
}

export default function AdminRepliesPage() { const [replies, setReplies] = useState<any[]>([]), [category, setCategory] = useState(""), [ownOnly, setOwnOnly] = useState(false), [note, setNote] = useState(""), [error, setError] = useState<unknown>(null), [loading, setLoading] = useState(true); const load = useCallback(async () => { setLoading(true); setError(null); try { const d: any = await adminExtras.replies({ category: category || undefined, operator_only: ownOnly || undefined }); setReplies(d.replies || []); setNote(d.note || ""); } catch (caught) { setError(caught); } finally { setLoading(false); } }, [category, ownOnly]); useEffect(() => { void load(); }, [load]); return <div className="page space-y-5"><PageHeader eyebrow="Admin inbox" title="Replies" description={ownOnly ? "Responses to our own outbound prospecting." : "Inbound across every client — positives first."} actions={<button className="btn-secondary" onClick={() => void load()} disabled={loading}>Refresh</button>} /><HeldReplies /><FilterBar onClear={() => { setCategory(""); setOwnOnly(false); }}><div className="flex flex-wrap gap-2">{CATEGORIES.map((c) => <button type="button" key={c || "all"} onClick={() => setCategory(c)} className={category === c ? "pill bg-signal-600 text-white" : "pill border border-line bg-surface-2 text-ink-muted"}>{c || "All"}</button>)}</div><label className="ml-auto flex items-center gap-2 text-xs text-ink-muted"><input type="checkbox" checked={ownOnly} onChange={(e) => setOwnOnly(e.target.checked)} />Ours only</label></FilterBar>{note === "operator_tenant_not_created" ? <p className="text-sm text-ink-muted">The internal workspace is not created yet. Set it up on the Prospecting page.</p> : null}<DataState loading={loading} error={error} onRetry={() => void load()} isEmpty={!replies.length} empty={<EmptyState title="No replies match this filter" />}><DataTable caption="Inbound replies"><thead><tr><th>Category</th><th>From</th><th>Subject</th><th>Received</th><th>Message</th></tr></thead><tbody>{replies.map((r) => <tr key={r.id}><td><span className={`pill ${CATEGORY_STYLE[r.category] || CATEGORY_STYLE.unclassified}`}>{r.category || "unclassified"}</span></td><td>{r.from_email}{r.tenant_name ? <span className="block text-[11px] text-ink-faint">{r.tenant_name}</span> : null}</td><td>{r.subject || "—"}</td><td className="whitespace-nowrap text-xs">{r.received_at ? new Date(r.received_at).toLocaleString() : "Date unavailable"}</td><td className="max-w-[420px] whitespace-pre-wrap text-xs text-ink-muted">{(r.body_text || "").slice(0, 600)}</td></tr>)}</tbody></DataTable></DataState></div>; }
