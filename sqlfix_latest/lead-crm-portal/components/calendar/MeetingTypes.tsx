"use client";

import { useCallback, useEffect, useState } from "react";
import { Panel } from "@/components/ui/Primitives";
import { ErrorState } from "@/components/ui/States";
import { CopyButton } from "@/components/ui/CopyButton";
import { crmCalendar, type BookingSetup, type MeetingType } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";

const DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"];
const blank = () => ({ title: "Intro call", minutes: 30, buffer_minutes: 0, notice_hours: 4, days_ahead: 30, daily_limit: 8, mode: "round_robin", location: "", questions: "", hosts: "",
  timezone: Intl.DateTimeFormat().resolvedOptions().timeZone, from: "09:00", to: "17:00", days: [0, 1, 2, 3, 4], connection_id: "" });

export function MeetingTypes() {
  const [data, setData] = useState<BookingSetup | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [form, setForm] = useState<ReturnType<typeof blank> | null>(null);
  const load = useCallback(async () => {
    try { setData(await crmCalendar.types(getTenantId())); setError(null); } catch (caught) { setError(caught); }
  }, []);
  useEffect(() => { void load(); }, [load]);
  const link = (path: string) => (typeof window === "undefined" ? path : new URL(path, window.location.origin).href);

  async function save(e: React.FormEvent) {
    e.preventDefault();
    if (!form) return;
    const hosts = form.hosts.split(",").map((x) => x.trim()).filter(Boolean).map((email) => ({ email, connection_id: form.connection_id || null }));
    try {
      const { from, to, days, connection_id: _calendar, questions, ...rest } = form;
      await crmCalendar.addType(getTenantId(), { ...rest, hosts, questions: questions.split("\n").map((x) => x.trim()).filter(Boolean), hours: Object.fromEntries(days.map((d) => [String(d), [[from, to]]])) });
      setForm(null); await load();
    } catch (caught) { setError(caught); }
  }
  async function replaceFeed() {
    if (!window.confirm("Make a new calendar address? Calendars using the old one stop updating.")) return;
    try { await crmCalendar.replaceLink(getTenantId(), "feed"); await load(); } catch (caught) { setError(caught); }
  }
  async function toggle(t: MeetingType) {
    try { await crmCalendar.setType(getTenantId(), t.id, { active: !t.active }); await load(); } catch (caught) { setError(caught); }
  }
  const text = (key: "title" | "hosts" | "location" | "timezone" | "from" | "to", label: string, extra: React.InputHTMLAttributes<HTMLInputElement> = {}) => form && (
    <label className="block"><span className="field-label">{label}</span><input className="input" value={form[key]} onChange={(e) => setForm({ ...form, [key]: e.target.value })} {...extra} /></label>);
  const number = (key: "minutes" | "buffer_minutes" | "notice_hours" | "days_ahead" | "daily_limit", label: string, min: number, max: number) => form && (
    <label className="block"><span className="field-label">{label}</span><input className="input" type="number" min={min} max={max} value={form[key]} onChange={(e) => setForm({ ...form, [key]: Number(e.target.value) })} /></label>);

  return (
    <Panel title="Booking pages" description="Send the link to a lead. A booking moves them forward and stops their emails.">
      {error ? <ErrorState error={error} onRetry={() => void load()} /> : null}
      <ul className="divide-y divide-line text-[0.8125rem]">
        {(data?.items || []).map((t) => (
          <li key={t.id} className="flex flex-wrap items-center gap-3 py-2.5">
            <span className="min-w-0 flex-1 text-ink">{t.title} <span className="text-ink-muted">· {t.minutes} min{t.active ? "" : " · off"}</span></span>
            {t.active ? <><a className="link" href={t.path} target="_blank" rel="noreferrer">Open</a><CopyButton value={link(t.path)} label="Copy link" /><CopyButton value={`<iframe src="${link(t.path)}" width="100%" height="720" style="border:0"></iframe>`} label="Copy website code" /></> : null}
            <button type="button" className="btn-ghost btn-sm" onClick={() => void toggle(t)}>{t.active ? "Switch off" : "Switch on"}</button>
          </li>
        ))}
      </ul>
      {data?.calendars.map((c) => c.error ? <p key={c.id} className="text-xs text-danger-600">{c.name}: {c.error}</p> : null)}
      {form ? (
        <form onSubmit={save} className="mt-3 grid gap-3 sm:grid-cols-2">
          {text("title", "Name", { required: true, minLength: 2 })}
          {text("hosts", "Who takes the calls (emails, comma separated)", { required: true })}
          {number("minutes", "Length in minutes", 10, 240)}
          {number("buffer_minutes", "Gap around meetings", 0, 120)}
          {number("notice_hours", "Shortest notice in hours", 0, 336)}
          {number("days_ahead", "Bookable days ahead", 1, 180)}
          {number("daily_limit", "Most per day each", 1, 50)}
          {text("timezone", "Your time zone")}
          {text("from", "From", { type: "time" })}
          {text("to", "To", { type: "time" })}
          <fieldset className="sm:col-span-2"><legend className="field-label">Days</legend><div className="flex flex-wrap gap-3 text-[0.8125rem]">
            {DAYS.map((d, i) => <label key={d} className="flex items-center gap-1.5"><input type="checkbox" checked={form.days.includes(i)} onChange={() => setForm({ ...form, days: form.days.includes(i) ? form.days.filter((x) => x !== i) : [...form.days, i] })} />{d.slice(0, 3)}</label>)}
          </div></fieldset>
          <label className="block"><span className="field-label">With several people</span><select className="input" value={form.mode} onChange={(e) => setForm({ ...form, mode: e.target.value })}>
            <option value="round_robin">Take turns (the lead's owner first)</option><option value="everyone">Everyone attends</option><option value="first">Always the first person</option></select></label>
          <label className="block"><span className="field-label">Calendar to check and write</span><select className="input" value={form.connection_id} onChange={(e) => setForm({ ...form, connection_id: e.target.value })}>
            <option value="">All connected (one person only)</option>{data?.calendars.map((c) => <option key={c.id} value={c.id}>{c.name}</option>)}</select></label>
          {text("location", "Where (meet, teams, a phone number or an address)")}
          <label className="block sm:col-span-2"><span className="field-label">Questions to ask, one a line</span><textarea className="input" rows={2} value={form.questions} onChange={(e) => setForm({ ...form, questions: e.target.value })} /></label>
          <div className="flex gap-2 sm:col-span-2"><button type="submit" className="btn-primary">Create page</button><button type="button" className="btn-ghost" onClick={() => setForm(null)}>Cancel</button></div>
        </form>
      ) : <button type="button" className="btn-secondary mt-3" onClick={() => setForm(blank())}>New booking page</button>}
      {data ? <p className="mt-4 text-xs text-ink-muted">See these bookings in any calendar program: <CopyButton value={link(`/backend${data.feed_path}`)} label="Copy calendar address" /> <button type="button" className="btn-ghost btn-sm" onClick={() => void replaceFeed()}>Make a new address</button>. To block your busy times, <a className="link" href="/settings/integrations">connect a calendar</a>.</p> : null}
    </Panel>
  );
}
