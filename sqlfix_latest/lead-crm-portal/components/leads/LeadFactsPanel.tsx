import type { FactContact, FactLabel, LeadFacts } from "@/lib/api";
import { CopyButton } from "@/components/ui/CopyButton";
import { Badge, Panel } from "@/components/ui/Primitives";

export const FACT_LABEL: Record<FactLabel, string> = {
  mailbox_confirmed: "Mailbox confirmed", found_on_website: "Found on website", public_listing: "Public listing", guess: "Guess", unknown: "Source unknown",
};
const FIELD: Record<string, string> = { email: "Email", phone: "Phone", owner_name: "Owner", address: "Address", hours: "Opening hours" };
const SITE: Record<string, string> = { online_booking: "Online booking", chat_widget: "Chat window", online_payments: "Online payments", tap_to_call: "Tap to call", has_contact_form: "Contact form", mobile_friendly: "Made for phones", runs_ads: "Runs ads" };
const REASON: Record<string, string> = {
  not_on_site: "not on the website", site_refused: "the website refused our request", site_unreachable: "the website did not answer",
  page_failed: "a page that may have it did not load", rejected_as_wrong: "found one, but it belongs to someone else",
};

function Page({ url }: { url?: string | null }) {
  if (!url) return null;
  let path = url;
  try { path = new URL(url).pathname; } catch { return null; }
  return <a className="link min-w-0 truncate text-xs" href={url} target="_blank" rel="noreferrer" title={url}>{path === "/" ? "homepage" : path}</a>;
}

function Contacts({ title, rows }: { title: string; rows: FactContact[] }) {
  if (!rows.length) return null;
  return (
    <div>
      <h3 className="label">{title}</h3>
      <ul className="mt-1.5 divide-y divide-line">
        {rows.map((c) => (
          <li key={c.value} className="flex flex-wrap items-center gap-x-2.5 gap-y-1 py-1.5 text-[0.8125rem]">
            <span className="min-w-0 break-all font-medium text-ink">{c.value}</span><CopyButton value={c.value} />
            {c.person ? <span className="text-ink-muted">{c.person}</span> : c.general ? <span className="text-ink-muted">Company inbox</span> : null}
            <Badge tone={c.label === "mailbox_confirmed" ? "success" : "neutral"}>{FACT_LABEL[c.label]}</Badge>
            {c.confidence != null ? <span className="text-xs tabular-nums text-ink-faint" title="How often a value from this kind of source is right">{Math.round(c.confidence * 100)}%</span> : null}
            {c.observed_at ? <span className="text-xs text-ink-faint">{new Date(c.observed_at).toLocaleDateString()}</span> : null}
            <Page url={c.page} />
          </li>
        ))}
      </ul>
    </div>
  );
}

/** Every contact, person and fact found for a lead, with its source page, and the reason for anything missing. */
export function LeadFactsPanel({ facts: f }: { facts: LeadFacts }) {
  const pages = `${f.pages.read} ${f.pages.read === 1 ? "page" : "pages"} read${f.pages.failed ? `, ${f.pages.failed} did not load` : ""}${f.pages.skipped ? `, ${f.pages.skipped} less relevant skipped` : ""}`;
  const when = f.checked_at ? ` Checked ${new Date(f.checked_at).toLocaleDateString()}.` : "";
  return (
    <Panel title="What we found" description={f.pages.read ? `${pages}.${when}` : `The website could not be read.${when}`} id="lead-facts">
      <div className="space-y-4">
        {f.unconfirmed ? <p className="text-[0.8125rem] text-ink-muted"><Badge tone="neutral">Unconfirmed</Badge> No email or phone here was seen on their own website or accepted by their mail server.</p> : null}
        <Contacts title="Emails" rows={f.emails} />
        <Contacts title="Phones" rows={f.phones} />
        {f.people.length ? (
          <div>
            <h3 className="label">People</h3>
            <ul className="mt-1.5 grid gap-x-6 sm:grid-cols-2">
              {f.people.map((p) => (
                <li key={p.name} className="min-w-0 border-t border-line py-1.5 text-[0.8125rem]">
                  <div className="truncate font-medium text-ink" title={p.name}>{p.name}</div>
                  <div className="flex min-w-0 flex-wrap items-center gap-x-2 text-ink-muted">{p.title ? <span className="min-w-0 truncate" title={p.title}>{p.title}</span> : null}{p.email ? <a className="link break-all" href={`mailto:${p.email}`}>{p.email}</a> : null}<Page url={p.page} /></div>
                </li>
              ))}
            </ul>
          </div>
        ) : null}
        {f.linkedin ? (
          <div>
            <h3 className="label">LinkedIn</h3>
            <p className="mt-1 text-[0.8125rem] text-ink-muted">
              <a className="link" href={f.linkedin.company_url} target="_blank" rel="noreferrer">Company page</a>
              {[f.linkedin.employees && `${f.linkedin.employees} employees`, f.linkedin.industry, f.linkedin.headquarters].filter(Boolean).map((x) => ` · ${x}`)}
            </p>
            {f.linkedin.about ? <p className="mt-1 text-[0.8125rem] text-ink-muted">{f.linkedin.about}</p> : null}
          </div>
        ) : null}
        {f.website && Object.keys(f.website).length ? (
          <div>
            <h3 className="label">Their website</h3>
            <ul className="mt-1 grid gap-x-6 text-[0.8125rem] text-ink-muted sm:grid-cols-2">
              {Object.entries(f.website).map(([k, v]) => <li key={k} className="flex justify-between gap-3 border-t border-line py-1"><span>{SITE[k] || k}</span><span className="text-ink">{typeof v === "string" ? v : v ? "Yes" : k === "online_booking" ? "Not seen" : "No"}</span></li>)}
            </ul>
          </div>
        ) : null}
        {f.services.length ? <div><h3 className="label">Services</h3><p className="mt-1 text-[0.8125rem] text-ink-muted">{f.services.join(", ")}</p></div> : null}
        {f.hours.length ? <div><h3 className="label">Opening hours</h3><p className="mt-1 text-[0.8125rem] tabular-nums text-ink-muted">{f.hours.join(", ")}</p></div> : null}
        {f.conflicts?.length ? (
          <div>
            <h3 className="label">Sources disagree</h3>
            <ul className="mt-1 space-y-0.5 text-[0.8125rem] text-ink-muted">{f.conflicts.map((c) => <li key={c.field}><span className="font-medium text-ink">{FIELD[c.field] || c.field}</span>: this lead has {c.kept}; the website says {c.other}</li>)}</ul>
          </div>
        ) : null}
        {f.gaps.length ? (
          <div>
            <h3 className="label">Not found</h3>
            <ul className="mt-1 space-y-0.5 text-[0.8125rem] text-ink-muted">{f.gaps.map((g) => <li key={g.field}><span className="font-medium text-ink">{FIELD[g.field] || g.field}</span>: {REASON[g.reason] || g.reason}</li>)}</ul>
          </div>
        ) : null}
      </div>
    </Panel>
  );
}
