"use client";

import { useCallback, useState } from "react";
import { Panel, StatusBadge } from "@/components/ui/Primitives";
import { ErrorState } from "@/components/ui/States";
import { crmAutopilot, type Campaign, type NeedResult } from "@/lib/api";
import { useLiveLoader } from "@/lib/live";
import { getTenantId } from "@/lib/tenant";

const NEEDS: Record<string, string> = {
  no_website: "No website", no_online_booking: "No online booking", slow_or_broken_site: "Slow or broken site", missing_page_basics: "Missing page basics",
  ads_without_capture: "Ads with no form", new_business: "Just opened", new_website: "New website", permit_or_expansion: "New permit",
  hiring_front_desk: "Hiring front desk", hiring_marketing: "Hiring marketing", hiring_sales: "Hiring sales", hiring: "Hiring",
  review_drop: "Rating slipping", negative_reviews_unanswered: "Unanswered reviews", tools_in_use: "Uses certain tools",
};

/** The campaigns that send by themselves, a way to stop them, and what each need has achieved. */
export function Autopilot() {
  const [campaigns, setCampaigns] = useState<Campaign[]>([]);
  const [needs, setNeeds] = useState<NeedResult[]>([]);
  const [error, setError] = useState<unknown>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(async () => {
    try {
      const [c, r] = await Promise.all([crmAutopilot.campaigns(getTenantId()), crmAutopilot.results(getTenantId())]);
      setCampaigns(c.campaigns); setNeeds(r.needs); setError(null);
    } catch (caught) { setError(caught); }
  }, []);
  useLiveLoader(load);

  const running = campaigns.filter((c) => c.status === "active");
  async function stop() {
    setBusy(true);
    try { for (const c of running) await crmAutopilot.pause(getTenantId(), c.id); await load(); }
    catch (caught) { setError(caught); } finally { setBusy(false); }
  }

  if (!error && !campaigns.length) return null;
  return (
    <Panel id="growth-autopilot" title="Autopilot" description="Campaigns that find, write and follow up by themselves." bodyClassName="p-0"
      actions={running.length ? <button type="button" className="btn-danger btn-sm" disabled={busy} onClick={() => void stop()}>{busy ? "Stopping…" : "Stop all sending"}</button> : undefined}>
      {error ? <div className="p-5"><ErrorState error={error} onRetry={() => void load()} /></div> : null}
      <ul className="divide-y divide-line">
        {campaigns.map((c) => <li key={c.id} className="flex items-center justify-between gap-3 px-5 py-3 text-[0.8125rem]"><span className="text-ink">{c.name}</span><StatusBadge status={c.status} /></li>)}
      </ul>
      {needs.length ? (
        <div className="overflow-x-auto border-t border-line">
          <table className="data-table">
            <caption className="sr-only">Results for each need</caption>
            <thead><tr><th scope="col">Need</th><th scope="col">Emailed</th><th scope="col">Replied</th><th scope="col">Interested</th><th scope="col">Calls</th><th scope="col">Won</th></tr></thead>
            <tbody>{needs.map((n) => <tr key={n.need}><td>{NEEDS[n.need] || n.need}</td><td className="tabular-nums">{n.sent}</td><td className="tabular-nums">{n.replied}</td><td className="tabular-nums">{n.positive}</td><td className="tabular-nums">{n.calls}</td><td className="tabular-nums">{n.won}</td></tr>)}</tbody>
          </table>
        </div>
      ) : null}
    </Panel>
  );
}
