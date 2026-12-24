"use client";

import { admin } from "@/lib/admin";
import { getTenantId, clearTenant } from "@/lib/tenant";
import { beginTenantSwitch } from "@/lib/api";
import { disposeTenant } from "@/lib/crmRealtime";

export async function stopSupportView() {
  await admin.stopSupportView();
  const tenant = getTenantId();
  if (tenant) disposeTenant(tenant);
  beginTenantSwitch(tenant);
  clearTenant();
  window.location.assign("/admin/tenants");
}

export function SupportBanner({ name }: { name: string }) {
  return (
    <div role="status" className="sticky top-0 z-50 flex flex-wrap items-center justify-center gap-3 border-b border-line bg-ink px-4 py-2 text-sm text-surface">
      <span>Support view of {name}. Read-only.</span>
      <button type="button" className="font-semibold underline" onClick={() => void stopSupportView()}>Stop viewing</button>
    </div>
  );
}
