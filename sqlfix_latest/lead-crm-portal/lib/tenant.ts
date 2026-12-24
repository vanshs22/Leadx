/**
 * Active workspace (tenant) — stored in localStorage, not NEXT_PUBLIC_*.
 */
const KEY = "lead_crm_tenant_id";
const NAME_KEY = "lead_crm_tenant_name";
const USER_KEY = "lead_crm_tenant_user_id";

export function getTenantId(): string {
  if (typeof window === "undefined") return "";
  return localStorage.getItem(KEY) || "";
}

export function getTenantUserId(): string {
  if (typeof window === "undefined") return "";
  return localStorage.getItem(USER_KEY) || "";
}

export function getTenantName(): string {
  if (typeof window === "undefined") return "";
  return localStorage.getItem(NAME_KEY) || "";
}

export function setTenant(id: string, name?: string, userId?: string) {
  if (typeof window === "undefined") return;
  localStorage.setItem(KEY, id);
  if (name) localStorage.setItem(NAME_KEY, name);
  if (userId) localStorage.setItem(USER_KEY, userId);
}

export function clearTenant() {
  if (typeof window === "undefined") return;
  localStorage.removeItem(KEY);
  localStorage.removeItem(NAME_KEY);
  localStorage.removeItem(USER_KEY);
}

/**
 * Accept only a tenant-scoped membership projection. Platform-admin context is
 * deliberately not a client-owner shortcut; it must use the admin boundary.
 */
export function isClientWorkspaceProjection(value: unknown): value is { tenant_id: string; tenant_name?: string; role?: string; support_view?: boolean } {
  if (!value || typeof value !== "object") return false;
  const row = value as Record<string, unknown>;
  const tenantId = typeof row.tenant_id === "string" ? row.tenant_id.trim() : "";
  const scope = String(row.scope || row.actor_scope || row.principal_type || "").toLowerCase();
  if (!tenantId || row.platform_admin === true || scope === "platform" || scope === "platform_admin") return false;
  const role = String(row.role || "").toLowerCase();
  return !role || ["owner", "admin", "member", "viewer"].includes(role);
}

/** Hook-friendly: read tenant; empty means user must pick workspace */
export function useTenantId(): string {
  if (typeof window === "undefined") return "";
  return getTenantId();
}
