"use client";

import { useEffect, useState } from "react";
import { getApiBase } from "@/lib/config";

const STEPS = [
  { name: "message", ask: "Hello. How can we help?", type: "text", max: 2000 },
  { name: "name", ask: "What is your name?", type: "text", max: 120 },
  { name: "email", ask: "Which email should we answer to?", type: "email", max: 200 },
];

/** The form a customer puts on their own website, or the same thing asked one question at a time. No cookie, no session. */
export function EnquiryForm({ token, chat = false }: { token: string; chat?: boolean }) {
  const [business, setBusiness] = useState<string | null>(null);
  const [gone, setGone] = useState(false);
  const [done, setDone] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const url = `${getApiBase()}/public/form/${encodeURIComponent(token)}`;

  useEffect(() => {
    fetch(url, { credentials: "omit", cache: "no-store" }).then(async (r) => (r.ok ? setBusiness((await r.json()).business) : setGone(true))).catch(() => setGone(true));
  }, [url]);

  const [answers, setAnswers] = useState<Record<string, string>>({});
  const step = STEPS[Object.keys(answers).length];

  function answer(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const next = { ...answers, [step.name]: String(new FormData(e.currentTarget).get(step.name)) };
    e.currentTarget.reset();
    if (Object.keys(next).length < STEPS.length) setAnswers(next);
    else void post(next);
  }

  function send(e: React.FormEvent<HTMLFormElement>) {
    e.preventDefault();
    void post(Object.fromEntries(new FormData(e.currentTarget)));
  }

  async function post(body: Record<string, unknown>) {
    setBusy(true); setError("");
    try {
      const r = await fetch(url, { method: "POST", credentials: "omit", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      if (r.ok) setDone(true);
      else setError(r.status === 429 ? "Too many messages from here. Try again later." : r.status === 422 ? "Check the email address and message." : "The message was not sent. Try again.");
    } catch { setError("The message was not sent. Try again."); }
    finally { setBusy(false); }
  }

  if (gone) return <p className="p-6 text-ink-muted">This form is not available.</p>;
  if (done) return <p role="status" className="p-6 text-ink">Thank you. Your message was sent.</p>;
  if (chat) return (
    <main className="mx-auto max-w-md p-4">
      <h1 className="section-title">Chat with {business || "us"}</h1>
      <div aria-live="polite" className="my-3 space-y-2 text-sm">
        {STEPS.slice(0, Object.keys(answers).length + 1).map((s) => <div key={s.name} className="space-y-2"><p className="mr-8 rounded-lg border border-line p-2 text-ink">{s.ask}</p>{answers[s.name] ? <p className="ml-8 whitespace-pre-wrap rounded-lg border border-line p-2 text-right text-ink-muted">{answers[s.name]}</p> : null}</div>)}
      </div>
      <form onSubmit={answer} className="flex gap-2">
        <input key={step.name} className="input min-w-0 flex-1" name={step.name} type={step.type} aria-label={step.ask} required maxLength={step.max} autoFocus />
        <button type="submit" className="btn-primary" disabled={busy}>Send</button>
      </form>
      {error ? <p role="alert" className="notice notice-danger mt-2 text-xs">{error}</p> : null}
    </main>
  );
  return (
    <main className="mx-auto max-w-md p-4">
      <h1 className="section-title">Send {business || "us"} a message</h1>
      <form onSubmit={send} className="mt-3 space-y-3">
        <input className="input" name="name" aria-label="Your name" placeholder="Your name" required maxLength={120} />
        <input className="input" name="email" type="email" aria-label="Email" placeholder="Email" required maxLength={200} />
        <input className="input" name="phone" type="tel" aria-label="Phone (optional)" placeholder="Phone (optional)" maxLength={40} />
        <textarea className="textarea min-h-[100px]" name="message" aria-label="Message" placeholder="How can we help?" required maxLength={2000} />
        <input name="website" tabIndex={-1} autoComplete="off" aria-hidden="true" className="hidden" />
        {error ? <p role="alert" className="notice notice-danger text-xs">{error}</p> : null}
        <button type="submit" className="btn-primary w-full" disabled={busy}>{busy ? "Sending…" : "Send"}</button>
      </form>
    </main>
  );
}
