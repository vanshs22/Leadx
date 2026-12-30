"use client";

import Link from "next/link";
import { useCallback, useState } from "react";
import { PageHeader, Panel, StatusBadge } from "@/components/ui/Primitives";
import { EmptyState, ErrorState, LoadingRows } from "@/components/ui/States";
import { crmCalendar, type CalendarItem } from "@/lib/api";
import { getApiBase } from "@/lib/config";
import { useLiveLoader } from "@/lib/live";
import { getTenantId } from "@/lib/tenant";

const day = (iso: string) => new Date(iso).toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "long" });
const time = (iso: string) => new Date(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });

export default function CalendarPage() {
  const [items, setItems] = useState<CalendarItem[] | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [hook, setHook] = useState<{ url: string; secret: string } | null>(null);
  const [hookError, setHookError] = useState<unknown>(null);

  const load = useCallback(async () => {
    try { setItems((await crmCalendar.list(getTenantId())).items); setError(null); } catch (caught) { setError(caught); }
  }, []);
  useLiveLoader(load);

  async function connect() {
    setHookError(null);
    try {
      const r = await crmCalendar.webhook(getTenantId());
      setHook({ url: new URL(`${getApiBase()}${r.path}`, window.location.origin).href, secret: r.secret });
    } catch (caught) { setHookError(caught); }
  }

  const days = (items || []).reduce<Record<string, CalendarItem[]>>((all, item) => ({ ...all, [day(item.due_at)]: [...(all[day(item.due_at)] || []), item] }), {});

  return (
    <div className="page max-w-4xl">
      <PageHeader eyebrow="Your week" title="Calendar" description="Booked calls and tasks with a date." />
      {error ? <ErrorState error={error} onRetry={() => void load()} /> : null}
      {items === null && !error ? <div className="card"><LoadingRows rows={3} cols={3} /></div> : null}
      {items && !items.length ? <div className="card-pad"><EmptyState title="Nothing booked yet" hint="Calls booked through Cal.com and tasks with a date show here." /></div> : null}
      {Object.entries(days).map(([label, rows]) => (
        <Panel key={label} title={label} bodyClassName="p-0">
          <ul className="divide-y divide-line">
            {rows.map((item) => (
              <li key={item.id} className="flex flex-wrap items-center gap-3 px-5 py-3 text-[0.8125rem]">
                <span className="w-16 tabular-nums text-ink-muted">{time(item.due_at)}</span>
                <span className="min-w-0 flex-1 text-ink">{item.title}{item.lead ? <span className="text-ink-muted"> · {item.lead}</span> : null}</span>
                {item.booking ? <StatusBadge status="scheduled" label="Booked call" /> : null}
                {item.assignment_id ? <Link className="link" href={`/leads/${item.assignment_id}`}>Open lead</Link> : null}
              </li>
            ))}
          </ul>
        </Panel>
      ))}
      <Panel title="Connect Cal.com" description="Bookings then appear here, move the lead forward and stop the emails to that person.">
        {hook ? (
          <div className="space-y-3 text-[0.8125rem]">
            <p className="text-ink-muted">In Cal.com open Settings, Developer, Webhooks, New. Paste both values and choose booking created, rescheduled and cancelled.</p>
            <div><label className="field-label" htmlFor="cal-url">Subscriber URL</label><input id="cal-url" className="input font-mono text-xs" readOnly value={hook.url} onFocus={(e) => e.target.select()} /></div>
            <div><label className="field-label" htmlFor="cal-secret">Secret</label><input id="cal-secret" className="input font-mono text-xs" readOnly value={hook.secret} onFocus={(e) => e.target.select()} /></div>
          </div>
        ) : <button type="button" className="btn-secondary" onClick={() => void connect()}>Show my connection details</button>}
        {hookError ? <ErrorState error={hookError} /> : null}
      </Panel>
    </div>
  );
}
