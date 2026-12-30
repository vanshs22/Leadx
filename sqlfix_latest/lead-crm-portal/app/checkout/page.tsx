"use client";

import { clearVisibleInterval, setVisibleInterval } from "@/lib/live";
import Link from "next/link";
import { useEffect, useState } from "react";
import { PAY_LABELS, billing, type PayMethod } from "@/lib/api";
import { getSessionFast } from "@/lib/auth";
import { PLANS, count } from "@/lib/plans";
import { Icon } from "@/components/ui/Icon";
import { Logo } from "@/components/ui/Logo";

export default function CheckoutPage() {
  const [planKey, setPlanKey] = useState("growth");
  const [interval, setBillingInterval] = useState<"monthly" | "annual">("annual");
  const [signedIn, setSignedIn] = useState<boolean | null>(null);
  const [busy, setBusy] = useState<PayMethod | "one" | "">("");
  const [error, setError] = useState("");
  const [payUrl, setPayUrl] = useState("");  // Razorpay's page does not send the customer back, so it opens in a new tab and this page waits
  const [paid, setPaid] = useState(false);
  const [methods, setMethods] = useState<PayMethod[]>([]);

  useEffect(() => {
    const params = new URLSearchParams(window.location.search);
    setPlanKey(params.get("plan") || "growth");
    setBillingInterval(params.get("interval") === "monthly" ? "monthly" : "annual");
    getSessionFast().then((s) => { setSignedIn(!!s); if (s) billing.status().then((b) => setMethods(b.methods || [])).catch(() => {}); });
  }, []);

  useEffect(() => {
    if (!payUrl) return;
    const timer = setVisibleInterval(() => billing.status().then((s) => { if (s.subscribed && s.plan === planKey) { setPaid(true); setPayUrl(""); } }).catch(() => {}), 5000);
    return () => clearVisibleInterval(timer);
  }, [payUrl, planKey]);

  const plan = PLANS.find((x) => x.key === planKey) || PLANS.find((x) => x.key === "growth")!;
  const price = interval === "annual" ? plan.annual : plan.price;
  const yearlyTotal = price * 12;

  async function pay(method?: PayMethod) {
    setBusy(method || "one"); setError("");
    try {
      const result = await billing.createCheckout(planKey, interval, method);
      if (result.redirect_url && result.provider === "razorpay") { setPayUrl(result.redirect_url); setBusy(""); }
      else if (result.redirect_url) window.location.href = result.redirect_url;
      else if (result.free) window.location.href = "/dashboard";
      else throw new Error("Checkout session was not created.");
    } catch (e: any) {
      setError(e?.message || "Could not start checkout");
      setBusy("");
    }
  }

  if (paid || new URLSearchParams(typeof window !== "undefined" ? window.location.search : "").get("success") === "1") {
    return (
      <main className="auth-shell">
        <section className="auth-card max-w-lg text-center" role="status" aria-live="polite">
          <span className="mx-auto flex h-11 w-11 items-center justify-center rounded-full border border-emerald-200 bg-emerald-50 text-emerald-700 dark:border-emerald-400/25 dark:bg-emerald-400/10 dark:text-emerald-300"><Icon name="check" size={20} /></span>
          <h1 className="auth-title">Payment received</h1>
          <p className="auth-copy">Your workspace is being upgraded. The new plan is applied automatically once the payment is confirmed.</p>
          <Link href="/dashboard" className="btn-primary mt-6">Open workspace</Link>
        </section>
      </main>
    );
  }

  return (
    <main className="min-h-screen bg-surface text-ink">
      <header className="border-b border-line bg-surface-2">
        <div className="mx-auto flex max-w-6xl items-center justify-between gap-4 px-5 py-4 sm:px-8">
          <Link href="/pricing" className="flex items-center gap-2.5" aria-label="Acelune pricing"><Logo /><span className="brand-wordmark">Acelune</span></Link>
          <Link href="/pricing" className="btn-ghost btn-sm">Back to pricing</Link>
        </div>
      </header>
      <div className="mx-auto grid max-w-5xl gap-8 px-5 py-12 sm:px-8 lg:grid-cols-[minmax(0,1fr)_400px]">
        <section className="pt-2">
          <p className="eyebrow inline-flex items-center gap-1.5 text-brand-700 dark:text-brand-300"><Icon name="security" size={13} /> Secure checkout</p>
          <h1 className="mt-3 font-display text-[2rem] font-semibold leading-tight tracking-[-0.03em] text-ink sm:text-[2.5rem]">Upgrade your Acelune workspace.</h1>
          <p className="mt-4 max-w-xl text-base leading-7 text-ink-muted">One subscription covers finding leads, checking them, the CRM and email outreach. The payment provider handles your card details.</p>
          <div className="mt-8 grid gap-3 sm:grid-cols-2">
            <div className="card-pad">
              <p className="stat-label">Included</p>
              <p className="mt-2 text-sm font-semibold tabular-nums text-ink">{count(plan.list)} list, {count(plan.verified)} verified and {count(plan.proven)} proven leads / month</p>
            </div>
            <div className="card-pad">
              <p className="stat-label">Billing</p>
              <p className="mt-2 text-sm font-semibold text-ink">{interval === "annual" ? "Annual · 20% savings" : "Monthly · cancel anytime"}</p>
            </div>
          </div>
        </section>

        <section className="card self-start p-6" aria-label="Order summary">
          <div className="flex items-start justify-between gap-3">
            <div>
              <div className="flex items-center gap-2"><h2 className="section-title text-base">{plan.name}</h2>{planKey === "growth" ? <span className="badge-accent">Most popular</span> : null}</div>
              <p className="mt-1 text-xs text-ink-faint">Acelune subscription</p>
            </div>
            <Link href={`/checkout?plan=${planKey}&interval=${interval === "annual" ? "monthly" : "annual"}`} className="link text-xs">Switch {interval === "annual" ? "monthly" : "annual"}</Link>
          </div>
          <div className="mt-6 flex items-baseline gap-1"><span className="font-display text-[2.5rem] font-semibold leading-none tabular-nums tracking-[-0.03em]">${price}</span><span className="text-sm text-ink-muted">/mo</span></div>
          <p className="mt-2 text-xs tabular-nums text-ink-faint">{interval === "annual" ? `$${yearlyTotal} billed annually` : "Billed monthly"}</p>
          <div className="my-6 border-t border-line" />
          {payUrl ? (
            <div role="status" aria-live="polite">
              <a href={payUrl} target="_blank" rel="noopener noreferrer" className="btn-primary w-full py-2.5">Open the payment page</a>
              <p className="mt-3 text-center text-xs leading-5 text-ink-muted">It opens in a new tab and shows the exact amount in your currency. Come back here after paying. This page updates by itself.</p>
            </div>
          ) : signedIn ? (
            methods.length > 1 || methods[0] === "crypto" ? (
              <div className="space-y-2">
                {methods.map((m, i) => <button key={m} type="button" onClick={() => pay(m)} disabled={!!busy} className={`${i ? "btn-secondary" : "btn-primary"} w-full py-2.5`}>{busy === m ? "Opening secure checkout…" : `Pay with ${PAY_LABELS[m]}`}</button>)}
                {methods.includes("crypto") ? <p className="text-center text-xs leading-5 text-ink-muted">Crypto is one payment for {interval === "annual" ? "one year" : "one month"} and does not renew. Moving to a bigger plan starts it at once and ends the time left on the current one.</p> : null}
              </div>
            ) : <button type="button" onClick={() => pay(methods[0])} disabled={!!busy} className="btn-primary w-full py-2.5">{busy ? "Opening secure checkout…" : "Continue to secure payment"}</button>
          ) : (
            <Link href={`/login?next=${encodeURIComponent(`/checkout?plan=${planKey}&interval=${interval}`)}`} className="btn-primary w-full py-2.5">Sign in to continue</Link>
          )}
          {error && <div className="mt-3 notice notice-danger" role="alert">{error}</div>}
          <p className="mt-4 flex items-start justify-center gap-1.5 text-center text-[11px] leading-5 text-ink-faint"><Icon name="security" size={12} className="mt-1 shrink-0" />You pay on the payment provider&apos;s own page. Acelune does not store your full card number.</p>
        </section>
      </div>
    </main>
  );
}
