"use client";

import dayGridPlugin from "@fullcalendar/daygrid";
import FullCalendar from "@fullcalendar/react";
import timeGridPlugin from "@fullcalendar/timegrid";
import { useRouter } from "next/navigation";
import { useCallback, useRef, useState } from "react";
import { MeetingTypes } from "@/components/calendar/MeetingTypes";
import { PageHeader, Panel } from "@/components/ui/Primitives";
import { ErrorState } from "@/components/ui/States";
import { crmCalendar, type CalendarItem } from "@/lib/api";
import { getApiBase } from "@/lib/config";
import { useLiveLoader } from "@/lib/live";
import { getTenantId } from "@/lib/tenant";

export default function CalendarPage() {
  const router = useRouter();
  const [items, setItems] = useState<CalendarItem[]>([]);
  const [picked, setPicked] = useState<CalendarItem | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [hook, setHook] = useState<{ url: string; secret: string } | null>(null);
  const [hookError, setHookError] = useState<unknown>(null);
  const range = useRef<{ since: string; until: string } | null>(null);

  const load = useCallback(async () => {
    try { setItems((await crmCalendar.list(getTenantId(), range.current || undefined)).items); setError(null); } catch (caught) { setError(caught); }
  }, []);
  useLiveLoader(load);

  async function act(ref: string, action: "cancel" | "no-show") {
    if (action === "cancel" && !window.confirm("Cancel this meeting and tell the guest?")) return;
    try { await crmCalendar.act(getTenantId(), ref, action); setPicked(null); await load(); } catch (caught) { setError(caught); }
  }
  async function connect() {
    setHookError(null);
    try {
      const r = await crmCalendar.webhook(getTenantId());
      setHook({ url: new URL(`${getApiBase()}${r.path}`, window.location.origin).href, secret: r.secret });
    } catch (caught) { setHookError(caught); }
  }
  const narrow = typeof window !== "undefined" && window.innerWidth < 640;

  return (
    <div className="page">
      <PageHeader eyebrow="Your time" title="Calendar" description="Booked calls and tasks with a date." />
      {error ? <ErrorState error={error} onRetry={() => void load()} /> : null}
      {picked ? (
        <Panel title={picked.title} description={new Date(picked.due_at).toLocaleString()}>
          <div className="flex flex-wrap gap-2">
            {picked.assignment_id ? <button type="button" className="btn-primary btn-sm" onClick={() => router.push(`/leads/${picked.assignment_id}`)}>Open lead</button> : null}
            {picked.ref ? <><button type="button" className="btn-secondary btn-sm" onClick={() => void act(picked.ref!, "no-show")}>Did not show</button><button type="button" className="btn-secondary btn-sm" onClick={() => void act(picked.ref!, "cancel")}>Cancel meeting</button></> : null}
            <button type="button" className="btn-ghost btn-sm" onClick={() => setPicked(null)}>Close</button>
          </div>
        </Panel>
      ) : null}
      <div className="card-pad calendar">
        <FullCalendar
          plugins={[dayGridPlugin, timeGridPlugin]}
          initialView={narrow ? "timeGridDay" : "timeGridWeek"}
          headerToolbar={{ left: "prev,next today", center: "title", right: "dayGridMonth,timeGridWeek,timeGridDay" }}
          firstDay={1} height="auto" nowIndicator scrollTime="08:00:00"
          datesSet={(e) => { range.current = { since: e.start.toISOString(), until: e.end.toISOString() }; void load(); }}
          events={items.map((i) => ({ id: i.id, title: i.lead ? `${i.title} · ${i.lead}` : i.title, start: i.due_at, end: i.ends_at || undefined }))}
          eventClick={(e) => setPicked(items.find((i) => i.id === e.event.id) || null)}
        />
      </div>
      <MeetingTypes />
      <Panel title="Connect Cal.com" description="Already on Cal.com? Its bookings appear here too.">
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
