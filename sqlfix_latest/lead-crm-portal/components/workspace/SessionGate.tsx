"use client";

import { useEffect, useState } from "react";
import { useRouter } from "next/navigation";
import { getApiBases, isLocalAuthProfile } from "@/lib/config";
import { getSessionFast, signOut } from "@/lib/auth";
import { getTenantId, getTenantUserId, setTenant, clearTenant, isClientWorkspaceProjection } from "@/lib/tenant";
import { beginTenantSwitch } from "@/lib/api";
import { disposeTenant } from "@/lib/crmRealtime";
import { SupportBanner, stopSupportView } from "@/components/workspace/SupportBanner";
import { Logo } from "@/components/ui/Logo";

const BOOTSTRAP_TIMEOUT_MS = 3500;

async function fetchWithTimeout(url: string, init: RequestInit, ms: number) {
  const ctrl = new AbortController();
  const timer = window.setTimeout(() => ctrl.abort(), ms);
  try {
    return await fetch(url, { ...init, signal: ctrl.signal, cache: "no-store" });
  } finally {
    window.clearTimeout(timer);
  }
}

export function SessionGate({ children }: { children: React.ReactNode }) {
  const router = useRouter();
  const [ready, setReady] = useState(false);
  const [error, setError] = useState("");
  const [detail, setDetail] = useState("");
  const [retryKey, setRetryKey] = useState(0);
  const [supportOf, setSupportOf] = useState("");
  const [supportEnded, setSupportEnded] = useState(false);

  useEffect(() => {
    let cancelled = false;
    async function resolve() {
      try {
        const session = await Promise.race([
          getSessionFast(),
          new Promise<never>((_, reject) => window.setTimeout(() => reject(new Error("Session restore timed out. Please retry.")), 3500)),
        ]);
        if (!session) {
          router.replace("/login");
          return;
        }
        // Acelune uses its own OTP verification flow. Do not allow an unconfirmed
        // account into a tenant workspace, even when Supabase returned a session.
        if (!isLocalAuthProfile() && !session.user.email_confirmed_at) {
          const email = encodeURIComponent(session.user.email || "");
          router.replace(`/verify-email?email=${email}`);
          return;
        }

        // localStorage is only a render hint. Every fresh portal runtime must
        // revalidate membership and tenant identity through /crm/me before
        // rendering workspace data; otherwise a revoked or changed tenant can
        // make the browser show stale terminal status after a restart.
        const cachedTenant = getTenantId();
        const cachedTenantUser = getTenantUserId();
        if (cachedTenant && cachedTenantUser !== session.user.id) {
          if (!cancelled) setReady(false);
          disposeTenant(cachedTenant);
          beginTenantSwitch(cachedTenant);
          clearTenant();
        } else if (cachedTenant) {
          if (!cancelled) setReady(false);
          beginTenantSwitch(cachedTenant);
        }

        // The backend session is held in HttpOnly cookies; no browser-readable
        // bearer token is attached to CRM requests.

    // Tenant identity is server-authoritative. Do not trust user_metadata or
    // app_metadata as an authorization shortcut; resolve membership through
    // /crm/me so workspace chrome cannot drift from backend access.
        const bases = getApiBases();

        // Codespaces can expose a stale same-origin /backend proxy while the
        // forwarded :8000 API is healthy. Race both targets instead of waiting
        // 3.5s on one and then trying the other (the old path caused ~6-7s login).
        const attempts = bases.map(async (base) => {
          const res = await fetchWithTimeout(`${base}/crm/me`, {
            credentials: "include", headers: { "Content-Type": "application/json" },
          }, BOOTSTRAP_TIMEOUT_MS);
          const raw = await res.text();
          let body: any = {};
          try { body = raw ? JSON.parse(raw) : {}; } catch { body = { raw }; }
          if (res.ok && isClientWorkspaceProjection(body)) {
            return { base, body };
          }
          const detail = body.detail || body.message || body.error || raw || res.statusText;
          throw new Error(`HTTP ${res.status}: ${detail}`);
        });

        let resolved: { base: string; body: any } | null = null;
        let lastError = "";
        try {
          resolved = await Promise.any(attempts);
        } catch (aggregate: any) {
          const errors = Array.isArray(aggregate?.errors) ? aggregate.errors : [];
          lastError = errors.map((e: any) => e?.message || String(e)).filter(Boolean).join(" | ");
        }

        if (resolved?.body && isClientWorkspaceProjection(resolved.body)) {
          const previousTenant = getTenantId();
          if (previousTenant && previousTenant !== resolved.body.tenant_id) {
            disposeTenant(previousTenant);
            beginTenantSwitch(previousTenant);
          }
          setTenant(resolved.body.tenant_id, resolved.body.tenant_name || "Workspace", session.user.id);
          setSupportOf(resolved.body.support_view ? resolved.body.tenant_name || "a customer" : "");
          window.dispatchEvent(new Event("leadx:tenant-ready"));
          if (!cancelled) setReady(true);
          return;
        }

        if (!cancelled && /support view has ended/i.test(lastError)) {
          setSupportEnded(true);
          setError("Your support view has ended.");
          return;
        }

        // A verified self-serve signup has no workspace yet: create its Free workspace and start onboarding.
        if (!cancelled && (lastError.includes("403") || /not a member/i.test(lastError))) {
          const csrf = document.cookie.split(";").map((x) => x.trim()).find((x) => x.startsWith("leadx_csrf="))?.slice("leadx_csrf=".length) || "";
          const created = await fetchWithTimeout(`${bases[0]}/auth/workspace`, {
            method: "POST", credentials: "include", headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf }, body: JSON.stringify({ ref: window.localStorage.getItem("leadx_ref") || undefined }),
          }, 8000).catch(() => null);
          const body = created ? await created.json().catch(() => ({})) : {};
          if (created?.ok && body.tenant_id) {
            window.location.replace(body.created ? "/onboarding" : window.location.pathname);
            return;
          }
          if (created?.status === 409) lastError = String(body.detail || body.error || lastError);
        }

        if (!cancelled) {
          setError(/pending team invite|places are taken/i.test(lastError) ? lastError : lastError.includes("403") || /not a member/i.test(lastError)
            ? "Your login is valid, but it is not linked to a client workspace."
            : "We couldn't connect your client workspace.");
          beginTenantSwitch(getTenantId());
          clearTenant();
        }
      } catch (e: any) {
        if (!cancelled) {
          setError(e?.message || "Unable to restore your session.");
          setDetail("The workspace service did not respond in time. Retry once; your credentials are not lost.");
        }
      }
    }
    resolve();
    return () => { cancelled = true; };
  }, [router, retryKey]);

  if (error) return (
    <div className="auth-shell">
      <div className="auth-card" role="alert">
        <Logo size={40} />
        <div className="eyebrow mt-5 text-brand-700 dark:text-brand-300">Workspace connection</div>
        <h1 className="auth-title !mt-1.5">Almost there</h1>
        <p className="auth-copy">{error}</p>
        <p className="mt-3 rounded-lg border border-line bg-surface-3/60 px-3 py-2 text-xs leading-5 text-ink-muted">{detail}</p>
        <div className="mt-6 flex flex-wrap justify-end gap-2">
          {supportEnded ? <button className="btn btn-secondary" onClick={() => void stopSupportView()}>Back to admin</button> : null}
          <button aria-label="Retry workspace session" className="btn btn-secondary" onClick={() => { setError(""); setDetail(""); setReady(false); setRetryKey((v) => v + 1); }}>Retry</button>
          <button aria-label="Sign out of workspace" className="btn-primary" onClick={async () => { const tid = getTenantId(); if (tid) disposeTenant(tid); beginTenantSwitch(tid); clearTenant(); await signOut().catch(() => {}); router.replace("/login"); }}>Sign out</button>
        </div>
      </div>
    </div>
  );

  if (!ready) return (
    <div className="auth-shell">
      <div className="auth-card !max-w-[340px]" role="status" aria-live="polite" aria-busy="true">
        <div className="flex items-center gap-3">
          <Logo size={40} />
          <div className="min-w-0">
            <p className="text-[0.875rem] font-semibold text-ink">Opening your workspace</p>
            <p className="mt-0.5 text-xs text-ink-muted">Securing your session…</p>
          </div>
        </div>
        <div className="mt-5 h-1 overflow-hidden rounded-full bg-surface-3"><div className="h-full w-1/2 animate-pulse rounded-full bg-brand-600 dark:bg-brand-300" /></div>
      </div>
    </div>
  );

  return <>{supportOf ? <SupportBanner name={supportOf} /> : null}{children}</>;
}
