"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { Notice, Panel } from "@/components/ui/Primitives";
import { crmCalendar, crmGrowth, type GrowthDraft, type GrowthIdeas, type Referral } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";

const why = (caught: unknown) => (caught instanceof Error ? caught.message : "Could not do that.");

/** One sentence, one look at what would be sent, one approval. */
function SayIt() {
  const [text, setText] = useState("");
  const [offer, setOffer] = useState("");
  const [draft, setDraft] = useState<GrowthDraft | null>(null);
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState<{ ok: boolean; text: string } | null>(null);

  async function run(work: () => Promise<void>) {
    setBusy(true); setNote(null);
    try { await work(); } catch (caught) { setNote({ ok: false, text: why(caught) }); } finally { setBusy(false); }
  }
  const preview = () => run(async () => { const d = await crmGrowth.say(getTenantId(), text); setDraft(d); setOffer(d.offer_category); });
  const approve = () => run(async () => {
    const r = await crmGrowth.approve(getTenantId(), { text, offer_category: offer });
    setDraft(null); setNote({ ok: true, text: `${r.name} is running. Pause it any time under Autopilot.` });
  });

  return (
    <Panel title="Say it once" description="Tell us who to reach. Check the emails, approve, and it runs by itself.">
      <form className="flex flex-wrap gap-2" onSubmit={(e) => { e.preventDefault(); void preview(); }}>
        <input className="input min-w-0 flex-1" aria-label="Who to reach" required minLength={5} maxLength={300} placeholder="100 roofers in Texas without online booking, write, book calls" value={text} onChange={(e) => { setText(e.target.value); setDraft(null); }} />
        <button type="submit" className="btn-secondary" disabled={busy}>Show the plan</button>
      </form>
      {draft ? (
        <div className="mt-4 space-y-3 text-[0.8125rem]">
          <p className="text-ink">Up to {draft.count} {draft.vertical} businesses in {[draft.city, draft.region].filter(Boolean).join(", ")}{draft.per_day ? `, at most ${draft.per_day} new emails a day` : ""}.</p>
          {draft.needs_offer ? (
            <div className="flex flex-wrap gap-2">
              <select className="select w-auto" aria-label="What you sell" value={offer} onChange={(e) => setOffer(e.target.value)}><option value="">What do you sell?</option>{Object.entries(draft.offers || {}).map(([k, v]) => <option key={k} value={k}>{v}</option>)}</select>
              <button type="button" className="btn-secondary" disabled={!offer || busy} onClick={() => void run(async () => setDraft(await crmGrowth.say(getTenantId(), text, offer)))}>Continue</button>
            </div>
          ) : (
            <>
              {draft.emails.map((m, i) => <div key={i} className="rounded-lg border border-line p-3"><p className="font-semibold text-ink">{i ? `After ${m.delay_days} days: ` : "First: "}{m.subject}</p><p className="mt-1 text-ink-muted">{m.body_html.replace(/<\/p>/g, " ").replace(/<[^>]+>/g, "")}</p></div>)}
              {draft.missing_profile?.length ? <Notice tone="warning">Add your sender name, postal address and what you sell under <Link className="link" href="/settings">Settings</Link> first.</Notice> : null}
              <button type="button" className="btn-primary" disabled={busy || Boolean(draft.missing_profile?.length) || !offer} onClick={() => void approve()}>Approve and start</button>
            </>
          )}
        </div>
      ) : null}
      {note ? <div className="mt-3"><Notice tone={note.ok ? "success" : "danger"}>{note.text}</Notice></div> : null}
    </Panel>
  );
}

export function GrowthTools() {
  const [ideas, setIdeas] = useState<GrowthIdeas | null>(null);
  const [form, setForm] = useState("");
  const [referral, setReferral] = useState<Referral | null>(null);
  const [copied, setCopied] = useState("");
  const loadForm = (tid: string) => crmGrowth.form(tid).then((r) => setForm(r.url.startsWith("http") ? r.url : `${window.location.origin}${r.path}`)).catch(() => {});
  async function replaceForm() {
    if (!window.confirm("Make a new form link? The code on your website stops working until you paste the new one.")) return;
    try { await crmCalendar.replaceLink(getTenantId(), "form"); await loadForm(getTenantId()); setCopied(""); } catch (caught) { window.alert((caught as Error).message); }
  }
  useEffect(() => {
    const tid = getTenantId();
    crmGrowth.ideas(tid).then(setIdeas).catch(() => {});
    void loadForm(tid);
    crmGrowth.referral(tid).then((r) => setReferral({ ...r, url: r.url.startsWith("http") ? r.url : `${window.location.origin}${r.path}` })).catch(() => {});
  }, []);
  const snippet = `<iframe src="${form}" title="Contact us" style="width:100%;max-width:420px;height:520px;border:0"></iframe>`;
  // A corner button that opens the chat, in plain HTML so their site needs no script.
  const chat = `<details style="position:fixed;right:16px;bottom:16px;z-index:9999;text-align:right"><summary style="display:inline-block;cursor:pointer;background:#111;color:#fff;padding:12px 18px;border-radius:999px">Chat with us</summary><iframe src="${form}?chat=1" title="Chat with us" style="width:340px;max-width:90vw;height:460px;border:1px solid #ddd;border-radius:12px;background:#fff"></iframe></details>`;
  const copy = (what: string, value: string) => void navigator.clipboard.writeText(value).then(() => setCopied(what)).catch(() => {});

  return (
    <>
      <SayIt />
      {ideas?.like_wins.length || ideas?.win_back.length ? (
        <div className="grid gap-4 lg:grid-cols-2">
          {ideas.like_wins.length ? (
            <Panel title="More like your wins" description="Where you have won before, and what is new there.">
              <ul className="divide-y divide-line text-[0.8125rem]">{ideas.like_wins.map((x) => <li key={`${x.trade}-${x.state}`} className="flex items-center justify-between gap-3 py-2"><span className="text-ink">{x.trade} in {x.state} <span className="text-ink-muted">· {x.wins} won · {x.new_this_month} new this month</span></span><Link className="btn-secondary btn-sm" href={`/orders?q=${encodeURIComponent(`${x.trade} in ${x.state}`)}`}>Order more</Link></li>)}</ul>
            </Panel>
          ) : null}
          {ideas.win_back.length ? (
            <Panel title="Worth another try" description="Lost or silent leads. Open one to write or call again.">
              <ul className="max-h-72 divide-y divide-line overflow-auto text-[0.8125rem]">{ideas.win_back.map((x) => <li key={x.assignment_id} className="flex justify-between gap-3 py-2"><Link className="link" href={`/leads/${x.assignment_id}`}>{x.name}</Link><span className="text-ink-muted">{x.why}</span></li>)}</ul>
            </Panel>
          ) : null}
        </div>
      ) : null}
      <div className="grid gap-4 lg:grid-cols-2">
        {form ? (
          <Panel title="A contact form and chat for your website" description="Messages arrive in your contacts and notifications.">
            <p className="break-all font-mono text-xs text-ink-muted">{snippet}</p>
            <div className="mt-3 flex flex-wrap gap-2"><button type="button" className="btn-secondary btn-sm" onClick={() => copy("form", snippet)}>{copied === "form" ? "Copied" : "Copy form code"}</button><button type="button" className="btn-secondary btn-sm" onClick={() => copy("chat", chat)}>{copied === "chat" ? "Copied" : "Copy chat button code"}</button><a className="btn-ghost btn-sm" href={form} target="_blank" rel="noreferrer">Open the form</a><button type="button" className="btn-ghost btn-sm" onClick={() => void replaceForm()}>Make a new link</button></div>
          </Panel>
        ) : null}
        {referral && referral.reward > 0 ? (
          <Panel title="Bring another business" description={`You get ${referral.reward} verified leads once they have paid for two weeks.`}>
            <p className="break-all font-mono text-xs text-ink-muted">{referral.url}</p>
            <div className="mt-3 flex items-center gap-3 text-[0.8125rem] text-ink-muted"><button type="button" className="btn-secondary btn-sm" onClick={() => copy("ref", referral.url)}>{copied === "ref" ? "Copied" : "Copy link"}</button><span>{referral.signed_up} signed up, {referral.rewarded} rewarded</span></div>
          </Panel>
        ) : null}
      </div>
    </>
  );
}
