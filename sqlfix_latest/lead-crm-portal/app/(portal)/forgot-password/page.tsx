"use client";

import { useState } from "react";
import { requestPasswordReset } from "@/lib/auth";
import { Logo } from "@/components/ui/Logo";

export default function ForgotPasswordPage() {
  const [email, setEmail] = useState("");
  const [sent, setSent] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      await requestPasswordReset(email.trim());
      setSent(true);
    } catch (err: any) {
      setError(err?.message || "Could not send the reset email. Try again.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="auth-shell">
      <form onSubmit={onSubmit} className="auth-card space-y-5">
        <div>
          <Logo size={40} />
          <h1 className="auth-title">Reset your password</h1>
          <p className="auth-copy">Enter your account email and we&apos;ll send you a link to choose a new password.</p>
        </div>
        <div>
          <label htmlFor="forgot-email" className="field-label">Email</label>
          <input id="forgot-email" type="email" required autoComplete="email" className="input" value={email} onChange={(e) => setEmail(e.target.value)} />
        </div>
        {error ? <p role="alert" className="notice notice-danger">{error}</p> : null}
        {/* Same message whether or not the address has an account, so the form cannot be used to find out who is a customer. */}
        {sent ? <p role="status" className="notice notice-success">If an account exists for that email, a reset link is on its way. Check spam if it hasn&apos;t arrived in a few minutes.</p> : null}
        <button type="submit" disabled={busy} className="btn-primary w-full">{busy ? "Sending…" : sent ? "Send again" : "Send reset link"}</button>
        <div className="soft-divider" />
        <p className="text-center text-xs text-ink-faint"><a href="/login" className="link">Back to login</a></p>
      </form>
    </div>
  );
}
