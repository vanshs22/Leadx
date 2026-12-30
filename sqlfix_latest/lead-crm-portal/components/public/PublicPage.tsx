import Link from "next/link";
import { ThemeToggle } from "@/components/theme/ThemeProvider";
import { Logo } from "@/components/ui/Logo";

/** Header and footer of the small public pages. */
export function PublicPage({ children }: { children: React.ReactNode }) {
  return (
    <div className="min-h-screen bg-surface text-ink">
      <header className="border-b border-line bg-surface-2">
        <div className="mx-auto flex max-w-5xl items-center justify-between gap-4 px-5 py-4 sm:px-8">
          <Link href="/" className="flex items-center gap-2.5" aria-label="Acelune home"><Logo /><span className="brand-wordmark">Acelune</span></Link>
          <div className="flex items-center gap-2">
            <ThemeToggle />
            <Link href="/pricing" className="btn-ghost btn-sm hidden sm:inline-flex">Pricing</Link>
            <Link href="/signup" className="btn-primary btn-sm">Start free</Link>
          </div>
        </div>
      </header>
      <main className="mx-auto max-w-3xl px-5 py-12 sm:px-8">{children}</main>
      <footer className="border-t border-line px-5 py-6 sm:px-8">
        <nav className="mx-auto flex max-w-5xl flex-wrap gap-4 text-xs text-ink-faint" aria-label="Footer">
          {[["Count businesses", "/count"], ["Website check", "/site-check"], ["Help", "/help"], ["Compare", "/compare"], ["Status", "/status"], ["Contact", "/contact"], ["Privacy", "/privacy"], ["Terms", "/terms"]].map(([label, href]) => <Link key={href} href={href} className="hover:text-ink">{label}</Link>)}
        </nav>
      </footer>
    </div>
  );
}
