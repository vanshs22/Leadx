"use client";
import { useParams } from "next/navigation";
import { useEffect, useState } from "react";
import { getApiBase } from "@/lib/config";
import { Icon } from "@/components/ui/Icon";
import { Logo } from "@/components/ui/Logo";

function AuditBrand() {
  return (
    <div className="flex items-center gap-2.5">
      <Logo />
      <span className="brand-wordmark">Acelune</span>
    </div>
  );
}

export default function AuditPage() {
  const { token } = useParams<{ token: string }>();
  const [d, setD] = useState<any>();
  const [e, setE] = useState("");
  useEffect(() => {
    fetch(`${getApiBase()}/crm/public/audits/${encodeURIComponent(token)}`)
      .then(async (r) => { if (!r.ok) throw new Error("Audit unavailable"); return r.json(); })
      .then((x) => setD(x.audit))
      .catch((x) => setE(x.message || "Audit unavailable"));
  }, [token]);

  if (e) {
    return (
      <main className="auth-shell">
        <section className="auth-card text-center" role="alert">
          <span className="mx-auto flex h-10 w-10 items-center justify-center rounded-full border border-rust-200 bg-rust-50 text-rust-700 dark:border-rust-400/25 dark:bg-rust-400/10 dark:text-rust-300"><Icon name="alert" size={18} /></span>
          <h1 className="auth-title">Audit unavailable</h1>
          <p className="auth-copy">{e}</p>
          <p className="mt-4 text-xs text-ink-faint">The link may have expired. Ask the agency that shared it for a fresh copy.</p>
        </section>
      </main>
    );
  }

  if (!d) {
    return (
      <main className="min-h-screen bg-surface text-ink">
        <div className="mx-auto max-w-4xl px-5 py-12 sm:px-8" aria-busy="true" aria-live="polite">
          <span className="sr-only">Loading audit…</span>
          <div className="skeleton h-4 w-40" />
          <div className="skeleton mt-4 h-9 w-2/3" />
          <div className="skeleton mt-3 h-4 w-1/2" />
          <div className="mt-8 grid gap-4 md:grid-cols-2">{[0, 1, 2, 3].map((i) => <div key={i} className="skeleton h-32 rounded-xl" />)}</div>
        </div>
      </main>
    );
  }

  const company = d.sections?.company || {};
  const needs: Array<{ text: string; seen?: string; url?: string }> = d.sections?.needs || [];
  const notes = Object.entries(d.sections || {}).filter((entry): entry is [string, string] => typeof entry[1] === "string");
  const brand = d.brand;
  return (
    <main className="min-h-screen bg-surface text-ink">
      <header className="border-b border-line bg-surface-2">
        <div className="mx-auto flex max-w-3xl items-center justify-between gap-4 px-5 py-4 sm:px-8">
          {brand ? (
            <div className="flex items-center gap-2.5">
              {/* eslint-disable-next-line @next/next/no-img-element -- the agency's own logo, any https host */}
              {brand.logo_url ? <img src={brand.logo_url} alt="" className="h-8 w-auto" /> : null}
              <span className="brand-wordmark" style={{ color: brand.primary }}>{brand.name}</span>
            </div>
          ) : <AuditBrand />}
          <span className="badge-neutral">Shared report</span>
        </div>
      </header>
      <div className="mx-auto max-w-3xl px-5 py-12 sm:px-8">
        <h1 className="font-display text-[2rem] font-semibold leading-tight tracking-[-0.03em] text-ink sm:text-[2.5rem]">{d.title || "Prospect report"}</h1>
        <p className="mt-2 text-sm text-ink-muted">{[company.city, company.state, company.website].filter(Boolean).join(" · ")}</p>
        <h2 className="section-title mt-10">What we found</h2>
        {needs.length ? (
          <ul className="mt-4 space-y-3">
            {needs.map((n) => (
              <li key={n.text} className="card-pad">
                <p className="text-sm font-medium text-ink">{n.text}</p>
                <p className="mt-1 text-xs text-ink-faint">
                  {n.seen ? `Seen ${new Date(n.seen).toLocaleDateString()}` : "Date not recorded"}
                  {n.url && /^https?:\/\//i.test(n.url) ? <> · <a className="link" href={n.url} target="_blank" rel="noopener noreferrer">Where we saw it</a></> : null}
                </p>
              </li>
            ))}
          </ul>
        ) : <p className="mt-3 text-sm text-ink-muted">No gaps were recorded for this business.</p>}
        {notes.map(([k, v]) => <section key={k} className="card-pad mt-4"><h2 className="label">{k.replace(/_/g, " ")}</h2><p className="mt-2 break-words text-sm leading-6 text-ink">{v}</p></section>)}
        <p className="mt-10 border-t border-line pt-5 text-xs text-ink-faint">{brand ? brand.footer || `Prepared by ${brand.name}` : "Prepared with Acelune"}</p>
      </div>
    </main>
  );
}
