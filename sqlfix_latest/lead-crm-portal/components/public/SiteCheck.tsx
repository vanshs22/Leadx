"use client";

import { useState } from "react";
import Link from "next/link";
import { getApiBase } from "@/lib/config";

type Result = { checked: boolean; url: string; found?: string[] };

export function SiteCheck() {
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [result, setResult] = useState<Result | null>(null);
  const [error, setError] = useState("");

  async function check(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setResult(null);
    setError("");
    try {
      const res = await fetch(`${getApiBase()}/public/site-check?${new URLSearchParams({ url: url.trim() })}`, { cache: "no-store" });
      if (res.ok) setResult(await res.json());
      else setError(res.status === 429 ? "Too many checks. Please try again in an hour." : res.status === 422 ? "Enter a website address, like example.com." : "The check did not work. Please try again.");
    } catch {
      setError("The check did not work. Please try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div>
      <form onSubmit={check} className="flex flex-wrap gap-2">
        <label className="sr-only" htmlFor="site">Website</label>
        <input id="site" className="input min-w-0 flex-1" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="example.com" required maxLength={200} />
        <button className="btn-primary" disabled={busy}>{busy ? "Checking..." : "Check"}</button>
      </form>
      <div role="status" className="mt-6">
        {error && <p className="text-ink-muted">{error}</p>}
        {result && !result.checked && <p className="text-ink-muted">We could not read {result.url}. It may block automated readers, so we make no claim about it.</p>}
        {result?.checked && (result.found?.length ? (
          <>
            <h2 className="section-title">What we saw on {result.url}</h2>
            <ul className="mt-3 list-disc space-y-1 pl-5 text-ink-muted">{result.found.map((f) => <li key={f}>{f}</li>)}</ul>
          </>
        ) : <p className="text-ink-muted">We saw none of the gaps we look for on {result.url}.</p>)}
      </div>
      <p className="mt-8 text-sm text-ink-muted">Want businesses near you with these gaps? <Link href="/signup" className="link">Start free</Link>.</p>
    </div>
  );
}
