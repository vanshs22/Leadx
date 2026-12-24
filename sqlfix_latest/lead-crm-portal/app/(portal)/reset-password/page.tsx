"use client";

import { useState } from "react";
import { useRouter } from "next/navigation";
import { updatePassword } from "@/lib/auth";
import { Logo } from "@/components/ui/Logo";

const MIN_LENGTH = 8;

export default function ResetPasswordPage() {
  const router = useRouter();
  const [password, setPassword] = useState("");
  const [confirm, setConfirm] = useState("");
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  async function onSubmit(e: React.FormEvent) {
    e.preventDefault();
    setError("");
    if (password.length < MIN_LENGTH) return setError(`Use at least ${MIN_LENGTH} characters.`);
    if (password !== confirm) return setError("The two passwords don't match.");
    setBusy(true);
    try {
      await updatePassword(password);
      router.replace("/login?reset=1");
    } catch (err: any) {
      setError(err?.message || "Could not update the password.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="auth-shell">
      <form onSubmit={onSubmit} className="auth-card space-y-5">
        <div>
          <Logo size={40} />
          <h1 className="auth-title">Choose a new password</h1>
          <p className="auth-copy">After saving you&apos;ll sign in again with the new password.</p>
        </div>
        <div>
          <label htmlFor="reset-password" className="field-label">New password</label>
          <input id="reset-password" type="password" required minLength={MIN_LENGTH} autoComplete="new-password" className="input" value={password} onChange={(e) => setPassword(e.target.value)} />
        </div>
        <div>
          <label htmlFor="reset-confirm" className="field-label">Confirm new password</label>
          <input id="reset-confirm" type="password" required minLength={MIN_LENGTH} autoComplete="new-password" className="input" value={confirm} onChange={(e) => setConfirm(e.target.value)} />
        </div>
        {error ? <p role="alert" className="notice notice-danger">{error} {error.includes("expired") ? <a href="/forgot-password" className="link">Request a new link</a> : null}</p> : null}
        <button type="submit" disabled={busy} className="btn-primary w-full">{busy ? "Saving…" : "Save new password"}</button>
        <div className="soft-divider" />
        <p className="text-center text-xs text-ink-faint"><a href="/login" className="link">Back to login</a></p>
      </form>
    </div>
  );
}
