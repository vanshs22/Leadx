"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";
import { NotificationBell } from "@/components/layout/NotificationBell";
import { ThemeToggle } from "@/components/theme/ThemeProvider";
import { getTenantName, clearTenant } from "@/lib/tenant";
import { signOut } from "@/lib/auth";
import { Icon, type IconName } from "@/components/ui/Icon";
import { Logo } from "@/components/ui/Logo";

const GROUPS = [
  { title: "Home", items: [["/dashboard", "Overview", "home"], ["/today", "Today", "clock"], ["/calendar", "Calendar", "calendar"], ["/approvals", "Approvals", "check"], ["/helpers", "Helpers", "brain"]] },
  { title: "Find", items: [["/search", "Discover", "search"], ["/orders", "Order leads", "plus"], ["/automatic", "Automatic leads", "refresh"], ["/intelligence", "Intelligence", "brain"], ["/growth", "Growth", "growth"]] },
  { title: "CRM", items: [["/leads", "Leads", "leads"], ["/companies", "Accounts", "clients"], ["/contacts", "Contacts", "team"], ["/duplicates", "Duplicates", "health"], ["/deals", "Deals", "deal"], ["/pipeline", "Lead lifecycle", "pipeline"]] },
  { title: "Engage", items: [["/sequences", "Sequences", "sequence"], ["/automations", "Automations", "automation"], ["/plays", "Plays", "growth"], ["/compose", "Write email", "compose"], ["/replies", "Replies", "reply"], ["/activities", "Activity", "activity"]] },
  { title: "Measure", items: [["/reports", "Reports", "report"], ["/revenue", "Revenue", "revenue"], ["/reports/deals", "Deal revenue", "deal"], ["/fetching", "Fetching", "health"], ["/logs", "Logs", "job"]] },
  { title: "Settings", items: [["/team", "Team", "team"], ["/settings/integrations", "Integrations", "integration"], ["/settings/routing", "Routing and fields", "settings"], ["/settings/billing", "Billing", "billing"], ["/settings", "Workspace settings", "settings"], ["/docs", "Help", "report"]] },
] as const;

function isActive(path: string | null, href: string) {
  if (!path) return false;
  if (path === href) return true;
  // Parent routes stay highlighted on their detail pages, but sibling routes
  // with their own nav entry (e.g. /reports/deals, /settings/billing) win.
  if (href === "/reports" || href === "/settings") return false;
  return path.startsWith(href + "/");
}

export function Sidebar() {
  const path = usePathname();
  const router = useRouter();
  const [open, setOpen] = useState(false);
  const [tenantName, setTenantName] = useState("Workspace");
  useEffect(() => setOpen(false), [path]);
  useEffect(() => { setTenantName(getTenantName() || "Workspace"); }, []);
  useEffect(() => {
    if (!open) return;
    const onKey = (event: KeyboardEvent) => { if (event.key === "Escape") setOpen(false); };
    document.addEventListener("keydown", onKey);
    const previous = document.body.style.overflow;
    document.body.style.overflow = "hidden";
    return () => { document.removeEventListener("keydown", onKey); document.body.style.overflow = previous; };
  }, [open]);
  async function handleSignOut() { try { clearTenant(); await signOut(); } catch {} router.replace("/login"); }

  return <>
    <div className="fixed inset-x-0 top-0 z-40 flex h-12 items-center gap-2.5 border-b border-line bg-surface-2 px-3 md:hidden">
      <button type="button" aria-label="Open navigation" aria-expanded={open} aria-controls="client-navigation" onClick={() => setOpen(true)} className="icon-button h-8 w-8"><Icon name="menu" size={17} /></button>
      <Logo /><span className="brand-wordmark">Acelune</span><span className="ml-auto"><NotificationBell /></span>
    </div>
    {open && <button type="button" aria-label="Close navigation" onClick={() => setOpen(false)} className="fixed inset-0 z-40 bg-[rgb(10_15_25/.4)] md:hidden" />}
    <aside id="client-navigation" aria-label="Client workspace navigation" className={`workspace-rail fixed inset-y-0 left-0 z-50 flex h-screen w-[244px] shrink-0 flex-col border-r border-[rgb(var(--sidebar-border))] transition-[transform,visibility] md:sticky md:top-0 md:z-auto md:translate-x-0 ${open ? "translate-x-0" : "-translate-x-full max-md:invisible"}`}>
      <Link href="/dashboard" className="flex h-14 items-center gap-2.5 px-4" onClick={() => setOpen(false)}>
        <Logo />
        <span className="min-w-0"><span className="brand-wordmark block leading-tight">Acelune</span><span className="block truncate text-xs text-ink-faint">{tenantName}</span></span>
      </Link>
      <nav aria-label="Workspace sections" className="nav-slide min-h-0 flex-1 overflow-y-auto px-3 py-4">
        {GROUPS.map((group, index) => (
          <details key={group.title} className="nav-group" open={index === 0 || group.items.some(([href]) => isActive(path, href))}>
            <summary className="nav-section">{group.title}<Icon name="chevron" size={12} className="nav-chevron" /></summary>
            <div className="space-y-px pb-3">
              {group.items.map(([href, label, icon]) => {
                const active = isActive(path, href);
                return <Link key={href} href={href} aria-current={active ? "page" : undefined} onClick={() => setOpen(false)} className={active ? "sidebar-link-active" : "sidebar-link"}><Icon name={icon as IconName} size={16} className={active ? "opacity-100" : "opacity-70"} /><span>{label}</span></Link>;
              })}
            </div>
          </details>
        ))}
      </nav>
      <div className="space-y-1 border-t border-line p-3">
        <ThemeToggle className="w-full" />
        <button aria-label="Sign out" type="button" onClick={handleSignOut} className="btn-ghost btn-sm w-full justify-start hover:text-rust-600"><Icon name="logout" size={14} />Sign out</button>
      </div>
    </aside>
  </>;
}
