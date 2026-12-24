"use client";

/** Acelune 8.0: one private Broadcast channel per tenant/browser. */
import { useEffect, useRef, useState } from "react";
import { getSupabase } from "./supabaseClient";
import { getPortalPollingDeadlineMs, isLocalAuthProfile } from "./config";
import { getTenantId } from "./tenant";
import { invalidateApiCache } from "./api";

export type CrmRealtimeState = "connecting" | "connected" | "reconnecting" | "offline";
export const CRM_REALTIME_EVENT = "leadx:crm-change";
export const PROVIDER_ISOLATED_MODE_LABEL = "provider-isolated (not live)";
export type CrmChangeDetail = { table?: string; tables?: string[]; event?: string; tenantId?: string; revision?: number };

// A screen reloads this long after the first change. Keep it above the server's snapshot cache (1 s), or it reloads old data.
const REFRESH_SETTLE_MS = 1200;
// During a long run changes never stop: refresh at most this often, but keep refreshing.
const REFRESH_EVERY_MS = 2500;

const emittedRevisions = new Map<string, number>();

export function emitCrmChange(detail?: CrmChangeDetail, tenantId?: string) {
  if (typeof window === "undefined") return;
  const resolvedTenant = tenantId || detail?.tenantId || "";
  const revision = Number(detail?.revision);
  if (resolvedTenant && Number.isFinite(revision) && revision > 0) {
    const previous = emittedRevisions.get(resolvedTenant) || 0;
    if (revision <= previous) return;
    emittedRevisions.set(resolvedTenant, revision);
  }
  window.dispatchEvent(new CustomEvent(CRM_REALTIME_EVENT, { detail: { ...(detail || {}), ...(tenantId ? { tenantId } : {}) } }));
}

type Manager = {
  tenantId: string;
  channel: any | null;
  state: CrmRealtimeState;
  retry: number;
  reconnectTimer?: number;
  recoveryDeadline?: number;
  refreshTimer?: number;
  disposed: boolean;
  listeners: Set<() => void>;
  stateListeners: Set<(state: CrmRealtimeState) => void>;
  connecting: boolean;
  lastRevision: number;
  pendingRevision: number;
  pendingDetail?: CrmChangeDetail;
  pendingTables: Set<string>;
  lastRefresh: number;
};
const managers = new Map<string, Manager>();

function publishState(manager: Manager, state: CrmRealtimeState) {
  if (manager.disposed) return;
  manager.state = state;
  manager.stateListeners.forEach((listener) => listener(state));
}

function scheduleRefresh(manager: Manager, detail?: CrmChangeDetail) {
  if (typeof window === "undefined" || manager.disposed) return;
  const revision = Number(detail?.revision);
  if (Number.isFinite(revision) && revision > 0) {
    if (revision <= manager.lastRevision) return;
    if (revision >= manager.pendingRevision) {
      manager.pendingRevision = revision;
      manager.pendingDetail = detail;
    }
  } else if (!manager.pendingDetail || detail?.event === "reconcile") {
    manager.pendingDetail = detail;
  }
  // One refresh covers every table that changed meanwhile, so no screen misses its own.
  if (detail?.table) manager.pendingTables.add(detail.table);
  // Never restart a running timer: a steady stream of changes would postpone the refresh forever.
  if (manager.refreshTimer) return;
  const wait = detail?.event === "reconcile" ? 100 : Math.max(REFRESH_SETTLE_MS, manager.lastRefresh + REFRESH_EVERY_MS - Date.now());
  manager.refreshTimer = window.setTimeout(() => {
    manager.refreshTimer = undefined;
    if (manager.disposed) return;
    const refreshDetail = { ...manager.pendingDetail, tables: [...manager.pendingTables] };
    manager.pendingDetail = undefined;
    manager.pendingTables.clear();
    manager.lastRefresh = Date.now();
    if (manager.pendingRevision > manager.lastRevision) {
      manager.lastRevision = manager.pendingRevision;
      manager.pendingRevision = 0;
    }
    // A push event invalidates only this tenant's short-lived GET snapshot.
    // Mounted screens then fetch their authoritative data; inflight GET
    // de-duplication means several widgets still use one request. Broadcast
    // payloads never become projection state, so late events cannot overwrite
    // the newer API result.
    invalidateApiCache(`/crm/${encodeURIComponent(manager.tenantId)}/`, manager.tenantId);
    emitCrmChange(refreshDetail, manager.tenantId);
    manager.listeners.forEach((listener) => listener());
  }, wait);
}

async function removeChannel(manager: Manager) {
  const channel = manager.channel;
  manager.channel = null;
  if (!channel) return;
  try { await getSupabase().removeChannel(channel); } catch {}
}

async function connect(manager: Manager) {
  if (manager.disposed || manager.connecting) return;
  manager.connecting = true;
  publishState(manager, manager.retry ? "reconnecting" : "connecting");
  if (isLocalAuthProfile()) {
    manager.connecting = false;
    publishState(manager, "offline");
    return;
  }
  await removeChannel(manager);
  if (manager.disposed) { manager.connecting = false; return; }

  const sb = getSupabase();
  // No argument: the client's accessToken callback (supabaseClient.ts) supplies and renews the token.
  try { await sb.realtime.setAuth(); } catch {}
  const channel = sb.channel(`crm:${manager.tenantId}`, {
    // Private Broadcast is authorized by the browser Supabase session. The API
    // session remains authoritative for business data; this channel carries
    // tenant-scoped invalidation-only events and never projection payloads.
    config: { private: true, broadcast: { self: false, ack: false } },
  });
  manager.channel = channel;

  channel.on("broadcast", { event: "crm_change" }, (payload: any) => {
    const detail = payload?.payload || {};
    scheduleRefresh(manager, {
      table: typeof detail.table === "string" ? detail.table : undefined,
      event: typeof detail.event === "string" ? detail.event : undefined,
      revision: Number.isFinite(Number(detail.revision)) ? Number(detail.revision) : undefined,
    });
  });

  channel.subscribe((status: string) => {
    if (manager.disposed || manager.channel !== channel) return;
    if (status === "SUBSCRIBED") {
      const recovered = manager.retry > 0 || manager.state === "reconnecting";
      manager.connecting = false;
      manager.retry = 0;
      manager.recoveryDeadline = undefined;
      publishState(manager, "connected");
      // Broadcast is an invalidation signal. A reconnect may have missed any
      // number of changes, so force one authoritative reconciliation after
      // the channel is live again.
      if (recovered) scheduleRefresh(manager, { event: "reconcile" });
      return;
    }
    if (status === "CHANNEL_ERROR" || status === "TIMED_OUT" || status === "CLOSED") {
      manager.connecting = false;
      if (manager.reconnectTimer) window.clearTimeout(manager.reconnectTimer);
      manager.recoveryDeadline ??= Date.now() + getPortalPollingDeadlineMs();
      if (Date.now() >= manager.recoveryDeadline) { // stop hammering a dead server; resume() starts a new window
        manager.recoveryDeadline = undefined;
        publishState(manager, "offline");
        return;
      }
      publishState(manager, "reconnecting");
      const delay = Math.min(30000, 1000 * 2 ** Math.min(manager.retry, 5));
      manager.retry += 1;
      manager.reconnectTimer = window.setTimeout(() => {
        manager.reconnectTimer = undefined;
        void connect(manager);
      }, delay);
    }
  });
}

function acquireManager(tenantId: string, onChange?: () => void, onState?: (state: CrmRealtimeState) => void) {
  let manager = managers.get(tenantId);
  if (!manager) {
    manager = { tenantId, channel: null, state: "connecting", retry: 0, disposed: false, listeners: new Set(), stateListeners: new Set(), connecting: false, lastRevision: 0, pendingRevision: 0, pendingTables: new Set(), lastRefresh: 0 };
    managers.set(tenantId, manager);
    void connect(manager);
  }
  if (onChange) manager.listeners.add(onChange);
  if (onState) { manager.stateListeners.add(onState); onState(manager.state); }
}

export function disposeTenant(tenantId: string) {
  const manager = managers.get(tenantId);
  if (!manager) return;
  manager.disposed = true;
  if (manager.reconnectTimer) window.clearTimeout(manager.reconnectTimer);
  if (manager.refreshTimer) window.clearTimeout(manager.refreshTimer);
  manager.listeners.clear();
  manager.stateListeners.clear();
  managers.delete(tenantId);
  emittedRevisions.delete(tenantId);
  void removeChannel(manager);
}

function releaseManager(tenantId: string, onChange?: () => void, onState?: (state: CrmRealtimeState) => void) {
  const manager = managers.get(tenantId);
  if (!manager) return;
  if (onChange) manager.listeners.delete(onChange);
  if (onState) manager.stateListeners.delete(onState);
  if (manager.listeners.size || manager.stateListeners.size) return;
  manager.disposed = true;
  if (manager.reconnectTimer) window.clearTimeout(manager.reconnectTimer);
  if (manager.refreshTimer) window.clearTimeout(manager.refreshTimer);
  managers.delete(tenantId);
  emittedRevisions.delete(tenantId);
  void removeChannel(manager);
}

export function useCrmRealtime(onChange?: (() => void), tenantIdOverride?: string): CrmRealtimeState {
  const tenantId = tenantIdOverride || getTenantId();
  const [state, setState] = useState<CrmRealtimeState>(tenantId ? "connecting" : "offline");
  const onChangeRef = useRef(onChange);
  onChangeRef.current = onChange;

  useEffect(() => {
    if (!tenantId) { setState("offline"); return; }
    const handleChange = () => onChangeRef.current?.();
    const handleState = (next: CrmRealtimeState) => setState(next);
    acquireManager(tenantId, handleChange, handleState);
    const onVisibility = () => {
      if (document.visibilityState !== "visible") return;
      const manager = managers.get(tenantId);
      if (!manager) return;
      // Reconcile even when the socket still reports connected: a hidden tab
      // can miss Broadcast delivery while suspended by the browser.
      scheduleRefresh(manager, { event: "reconcile" });
      if (manager.state !== "connected" && !manager.connecting) void connect(manager);
    };
    const resume = () => {
      const manager = managers.get(tenantId);
      if (manager?.state === "offline" && !manager.connecting) void connect(manager);
    };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("online", resume);
    window.addEventListener("pointerdown", resume, { passive: true });
    return () => {
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("online", resume);
      window.removeEventListener("pointerdown", resume);
      releaseManager(tenantId, handleChange, handleState);
    };
  }, [tenantId]);
  return state;
}

export function useCrmChange(onChange: (detail?: CrmChangeDetail) => void, options?: { tables?: string[]; tenantId?: string }) {
  const cb = useRef(onChange);
  const tablesRef = useRef(options?.tables);
  const tenantRef = useRef(options?.tenantId);
  cb.current = onChange;
  tablesRef.current = options?.tables;
  tenantRef.current = options?.tenantId;
  useEffect(() => {
    const handler = (event: Event) => {
      const detail = (event as CustomEvent).detail as CrmChangeDetail | undefined;
      const currentTenant = tenantRef.current || getTenantId();
      // Browser events are hints only. A tenant marker is used solely to keep
      // one mounted workspace from reacting to another workspace's channel.
      if (detail?.tenantId && currentTenant && detail.tenantId !== currentTenant) return;
      const allowed = tablesRef.current;
      if (allowed?.length && detail?.event === "reconcile") {
        cb.current(detail);
        return;
      }
      const changed = detail?.tables?.length ? detail.tables : detail?.table ? [detail.table] : [];
      if (allowed?.length && !changed.some((table) => allowed.includes(table))) return;
      cb.current(detail);
    };
    window.addEventListener(CRM_REALTIME_EVENT, handler);
    return () => window.removeEventListener(CRM_REALTIME_EVENT, handler);
  }, []);
}
