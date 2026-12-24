"use client";

import { useState } from "react";
import Link from "next/link";
import { getApiBase } from "@/lib/config";
import { whenReady } from "@/lib/api";
import { Notice, StatCard, StatGrid } from "@/components/ui/Primitives";
import { COUNTRIES, PlaceFields, n } from "@/components/orders/Places";

type Count = { status: "counting" } | { status: "ready"; total: number; phone: number; email: number; website: number };

export function CountTool({ industry = "" }: { industry?: string }) {
  const [search, setSearch] = useState({ vertical: industry, country: "US", region: "", city: "" });
  const [found, setFound] = useState<{ title: string; count: Extract<Count, { status: "ready" }> } | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function look(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true); setError(""); setFound(null);
    const asked = { ...search };
    try {
      const count = await whenReady<Count>(async () => {
        const res = await fetch(`${getApiBase()}/public/count?${new URLSearchParams(asked)}`, { cache: "no-store" });
        if (res.status === 429) throw new Error("Many people are counting right now. Try again in a minute, or sign up free.");
        if (res.status === 422) throw new Error("We don't know that industry. Try a simpler word, for example dentist.");
        if (!res.ok) throw new Error("The count did not work. Try again in a minute.");
        return res.json();
      }, () => false);
      const place = [asked.city, asked.region, asked.country === "US" ? "" : COUNTRIES.find(([code]) => code === asked.country)?.[1]].filter(Boolean).join(", ") || "the United States";
      if (count) setFound({ title: `${asked.vertical} businesses in ${place}`, count });
    } catch (caught) { setError(caught instanceof Error ? caught.message : "The count did not work."); }
    finally { setBusy(false); }
  }

  return (
    <div className="space-y-5">
      <form onSubmit={look} className="card-pad grid gap-4 sm:grid-cols-2">
        <PlaceFields id="count" value={search} onChange={(part) => setSearch({ ...search, ...part })} />
        <button className="btn-primary sm:col-span-2" disabled={busy}>{busy ? "Counting, up to a minute the first time" : "Count them"}</button>
      </form>
      <div aria-live="polite" className="space-y-4">
        {error ? <Notice tone="warning">{error}</Notice> : null}
        {found ? <>
          <h2 className="section-title">{n(found.count.total)} {found.title}</h2>
          <StatGrid cols={3}>
            <StatCard label="List a phone" value={n(found.count.phone)} />
            <StatCard label="List a website" value={n(found.count.website)} />
            <StatCard label="List an email" value={n(found.count.email)} />
          </StatGrid>
          {found.count.total === 0 ? <Notice tone="warning">None found. Try a simpler word for the industry, or leave the city empty.</Notice> : null}
          <p className="text-sm text-ink-muted">Counted in open business data. Acelune reads the websites to find more emails and owners.</p>
          <Link href="/signup" className="btn-primary">Get the first 100 free</Link>
        </> : null}
      </div>
    </div>
  );
}
