"use client";

import { useCallback, useEffect, useState } from "react";
import { getApiBase } from "@/lib/config";

type Info = { title: string; description: string; minutes: number; questions: string[]; color: string; location: string; company: string };

/** A visitor is not signed in: no cookies are sent, so nobody's session is involved. */
async function call<T>(path: string, body?: unknown): Promise<T> {
  const r = await fetch(`${getApiBase()}${path}`, { method: body === undefined ? "GET" : "POST", credentials: "omit", cache: "no-store",
    headers: body === undefined ? undefined : { "Content-Type": "application/json" }, body: body === undefined ? undefined : JSON.stringify(body) });
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof data.detail === "string" ? data.detail : typeof data.error === "string" ? data.error : r.status === 429 ? "Too many tries. Please wait an hour." : "That did not work. Please check the form.");
  return data as T;
}

const zone = () => Intl.DateTimeFormat().resolvedOptions().timeZone;
const iso = (d: Date) => d.toISOString().slice(0, 10);
const nice = (s: string) => new Date(s).toLocaleString(undefined, { weekday: "long", day: "numeric", month: "long", hour: "2-digit", minute: "2-digit" });

function Times({ typeId, chosen, onPick, refresh }: { typeId: string; chosen: string; onPick: (s: string) => void; refresh: number }) {
  const [week, setWeek] = useState(0);
  const [slots, setSlots] = useState<string[] | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let live = true;
    setSlots(null); setError("");
    call<{ slots: string[] }>(`/public/book/${typeId}/slots?first=${iso(new Date(Date.now() + week * 7 * 864e5))}&days=7`)
      .then((r) => { if (live) setSlots(r.slots); }).catch((e) => { if (live) setError(e.message); });
    return () => { live = false; };
  }, [typeId, week, refresh]);
  const days = (slots || []).reduce<Record<string, string[]>>((all, s) => { const k = new Date(s).toDateString(); return { ...all, [k]: [...(all[k] || []), s] }; }, {});
  return (
    <div>
      <div className="flex items-center justify-between gap-2">
        <button type="button" className="btn-ghost btn-sm" disabled={week === 0} onClick={() => setWeek(week - 1)}>Earlier</button>
        <span className="text-xs text-ink-muted">Times are in {zone()}</span>
        <button type="button" className="btn-ghost btn-sm" onClick={() => setWeek(week + 1)}>Later</button>
      </div>
      {error ? <p role="alert" className="mt-3 text-danger-600">{error}</p> : null}
      {slots === null && !error ? <p className="mt-3 text-ink-muted">Loading times…</p> : null}
      {slots && !slots.length ? <p className="mt-3 text-ink-muted">No free times in these seven days. Try later dates.</p> : null}
      {Object.entries(days).map(([day, rows]) => (
        <div key={day} className="mt-3">
          <h3 className="label">{new Date(day).toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "short" })}</h3>
          <div className="mt-1.5 flex flex-wrap gap-2">{rows.map((s) => <button key={s} type="button" aria-pressed={s === chosen} className={s === chosen ? "btn-primary btn-sm" : "btn-secondary btn-sm"} onClick={() => onPick(s)}>{new Date(s).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}</button>)}</div>
        </div>
      ))}
    </div>
  );
}

export function BookingPage({ typeId }: { typeId: string }) {
  const [info, setInfo] = useState<Info | null>(null);
  const [error, setError] = useState("");
  const [start, setStart] = useState("");
  const [form, setForm] = useState<{ name: string; email: string; website: string; answers: Record<string, string> }>({ name: "", email: "", website: "", answers: {} });
  const [done, setDone] = useState<{ ref?: string; token?: string; join_url?: string | null; pending?: boolean } | null>(null);
  const [busy, setBusy] = useState(false);
  const [refresh, setRefresh] = useState(0);
  useEffect(() => { call<Info>(`/public/book/${typeId}`).then(setInfo).catch((e) => setError(e.message)); }, [typeId]);

  async function book(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true); setError("");
    try { setDone(await call(`/public/book/${typeId}`, { ...form, start, timezone: zone() })); }
    catch (caught) { setError((caught as Error).message); setStart(""); setRefresh((n) => n + 1); }
    finally { setBusy(false); }
  }

  if (!info) return <main className="page max-w-2xl"><p role="status">{error || "Loading…"}</p></main>;
  return (
    <main className="page max-w-2xl">
      <header className="border-t-4 pt-4" style={{ borderColor: info.color }}>
        <p className="label">{info.company}</p>
        <h1 className="page-title">{info.title}</h1>
        <p className="mt-1 text-ink-muted">{info.minutes} minutes{info.location ? ` · ${info.location}` : ""}</p>
        {info.description ? <p className="mt-2 text-ink-muted">{info.description}</p> : null}
      </header>
      {done?.pending ? (
        <div className="card-pad mt-4" role="status">
          <h2 className="section-title">One more step: check your mail</h2>
          <p className="mt-1">We sent a link to {form.email}. Press Confirm within 30 minutes to keep {nice(start)}.</p>
        </div>
      ) : done ? (
        <div className="card-pad mt-4" role="status">
          <h2 className="section-title">You are booked</h2>
          <p className="mt-1">{nice(start)}. A confirmation is on its way to {form.email}.</p>
          {done.join_url ? <p className="mt-1"><a className="link" href={done.join_url}>Video link</a></p> : null}
          <p className="mt-2 flex flex-wrap gap-4"><a className="link" href={`${getApiBase()}/public/booking/${done.ref}/${done.token}/invite.ics`}>Add to calendar</a><a className="link" href={`/book/manage/${done.ref}/${done.token}`}>Change or cancel</a></p>
        </div>
      ) : (
        <>
          <div className="card-pad mt-4"><Times typeId={typeId} chosen={start} onPick={setStart} refresh={refresh} /></div>
          {error ? <p role="alert" className="mt-3 text-danger-600">{error}</p> : null}
          {start ? (
            <form onSubmit={book} className="card-pad mt-4 space-y-3">
              <h2 className="section-title">{nice(start)}</h2>
              <label className="block"><span className="field-label">Your name</span><input className="input" required maxLength={120} autoComplete="name" value={form.name} onChange={(e) => setForm({ ...form, name: e.target.value })} /></label>
              <label className="block"><span className="field-label">Email</span><input className="input" type="email" required autoComplete="email" value={form.email} onChange={(e) => setForm({ ...form, email: e.target.value })} /></label>
              {info.questions.map((q) => <label key={q} className="block"><span className="field-label">{q}</span><input className="input" maxLength={500} value={form.answers[q] || ""} onChange={(e) => setForm({ ...form, answers: { ...form.answers, [q]: e.target.value } })} /></label>)}
              <input type="text" name="website" tabIndex={-1} autoComplete="off" aria-hidden="true" className="hidden" value={form.website} onChange={(e) => setForm({ ...form, website: e.target.value })} />
              <p className="text-xs text-ink-muted">Your details go to {info.company || "the host"} to arrange this meeting. <a className="link" href="/privacy">Privacy</a></p>
              <button type="submit" className="btn-primary" disabled={busy}>{busy ? "Booking…" : "Book this time"}</button>
            </form>
          ) : null}
        </>
      )}
    </main>
  );
}

export function ManageBooking({ refId, token, confirm }: { refId: string; token: string; confirm?: string }) {
  const [data, setData] = useState<{ type_id: string; title: string; start: string; status: string } | null>(null);
  const [error, setError] = useState("");
  const [moving, setMoving] = useState(false);
  const [start, setStart] = useState("");
  const load = useCallback(() => call<NonNullable<typeof data>>(`/public/booking/${refId}/${token}`).then(setData).catch((e) => setError(e.message)), [refId, token]);
  useEffect(() => { void load(); }, [load]);
  async function act(path: string, body: unknown) {
    setError("");
    try { await call(`/public/booking/${refId}/${token}/${path}`, body); setMoving(false); setStart(""); await load(); }
    catch (caught) { setError((caught as Error).message); }
  }
  if (!data) return <main className="page max-w-2xl"><p role="status">{error || "Loading…"}</p></main>;
  return (
    <main className="page max-w-2xl">
      <h1 className="page-title">{data.title}</h1>
      <p className="mt-2 text-ink-muted" role="status">{data.status === "confirmed" ? `Booked for ${nice(data.start)}.` : data.status === "pending" ? `${nice(data.start)} is held for you, not yet booked.` : "This meeting is cancelled."}</p>
      {error ? <p role="alert" className="mt-3 text-danger-600">{error}</p> : null}
      {data.status === "confirmed" ? (
        <div className="mt-4 flex gap-2">
          <button type="button" className="btn-secondary" onClick={() => setMoving(!moving)}>Change the time</button>
          <button type="button" className="btn-ghost" onClick={() => { if (window.confirm("Cancel this meeting?")) void act("cancel", {}); }}>Cancel the meeting</button>
        </div>
      ) : data.status === "pending" && !error.startsWith("This hold has ended") ? (
        confirm ? <button type="button" className="btn-primary mt-4" onClick={() => void act("confirm", { code: confirm })}>Confirm this meeting</button>
          : <p className="mt-4">Use the link in your confirmation mail.</p>
      ) : <p className="mt-4"><a className="link" href={`/book/${data.type_id}`}>Book another time</a></p>}
      {moving ? (
        <div className="card-pad mt-4">
          <Times typeId={data.type_id} chosen={start} onPick={setStart} refresh={0} />
          {start ? <button type="button" className="btn-primary mt-4" onClick={() => void act("reschedule", { start })}>Move to {nice(start)}</button> : null}
        </div>
      ) : null}
    </main>
  );
}
