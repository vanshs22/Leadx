import Link from "next/link";
import { Icon } from "@/components/ui/Icon";
import { ThemeToggle } from "@/components/theme/ThemeProvider";
import { Logo } from "@/components/ui/Logo";
import { TEST_RESULT } from "@/lib/config";

export const metadata = {
  title: "Acelune vs Apollo, Clay, Instantly, HighLevel and others",
  description: "How Acelune compares on price model, contact quality and what is included.",
  alternates: { canonical: "/compare" },
};

type Source = { label: string; href: string };
const rivals: Array<{ name: string; kind: string; charge: string; report: string; ahead: string; differ: string; sources: Source[] }> = [
  {
    name: "Apollo",
    kind: "B2B contact database and sales platform",
    charge: "Per seat: $49, $79 or $119 a month per user on annual billing, plus a credit allowance.",
    report: "Users and independent reviews report email bounce rates of roughly 15 to 35%, and weaker coverage outside the US.",
    ahead: "Far more people and direct emails, especially at larger companies.",
    differ: "Acelune has no per-seat fee, lets you order only leads that have a phone or email, and credits dead contacts back. It is built for local and small businesses, which person databases cover thinly.",
    sources: [
      { label: "Apollo pricing summary (Databar, 2026)", href: "https://databar.ai/blog/article/apollo-pricing-2026" },
      { label: "Apollo review (Cleverly, 2026)", href: "https://cleverly.co/blog/apollo-io-review" },
    ],
  },
  {
    name: "Outscraper",
    kind: "Google Maps scraper",
    charge: "$3 per 1,000 Maps records; email finding and verification are billed separately, about $9 per 1,000 together.",
    report: "One hands-on test found emails for 8 of 20 businesses. No native CRM sync.",
    ahead: "A very low price per record when a raw list is all you need.",
    differ: "Acelune includes email, phone and owner finding, verification, scoring and a CRM in the plan price.",
    sources: [
      { label: "Outscraper pricing page", href: "https://outscraper.com/pricing/" },
      { label: "Outscraper alternatives (Prospeo)", href: "https://prospeo.io/s/outscraper-alternatives" },
      { label: "Outscraper review (zplatform, 2026)", href: "https://zplatform.ai/ai-reviews/outscraper-google-maps-scraper-review/" },
    ],
  },
  {
    name: "Clay",
    kind: "Waterfall enrichment workspace",
    charge: "Free, then $185 a month (Launch) and $495 a month (Growth), or $167 and $446 on annual billing, metered by two allowances: actions and data credits.",
    report: "Costs climb as credit expansions are added on top of the base plan.",
    ahead: "More data sources to choose from, and very flexible workflows.",
    differ: "Acelune runs its own discovery and enrichment waterfall and counts delivered leads, so the monthly cost is the plan price.",
    sources: [
      { label: "Clay pricing page", href: "https://www.clay.com/pricing" },
      { label: "Clay data enrichment (SMARTe, 2026)", href: "https://www.smarte.pro/blog/clay-data-enrichment" },
    ],
  },
  {
    name: "Instantly",
    kind: "Cold email sending platform",
    charge: "Sending plans at $47, $107 or $358 a month; lead data and the CRM are separate subscriptions.",
    report: "Reviewers note the full stack often costs several times the headline sending price.",
    ahead: "Email warm-up and sending at high volume.",
    differ: "Acelune includes lead discovery, the CRM and sequences in one subscription. Sending uses your own mailbox or email provider.",
    sources: [
      { label: "Instantly pricing page", href: "https://instantly.ai/pricing" },
    ],
  },
  {
    name: "HighLevel",
    kind: "All-in-one CRM and marketing platform for agencies",
    charge: "Premium Prospecting is listed at $29 a month; the free tier includes 5 premium reports a month.",
    report: "Its prospecting article describes audit reports and AI lead discovery by area and niche. It does not describe searching by a need such as no website or no online booking.",
    ahead: "Funnels, websites, text messaging and client accounts in one place, and website and local search audits.",
    differ: "Acelune searches for the need itself and shows where and when each one was seen.",
    sources: [{ label: "HighLevel: free and premium prospecting", href: "https://help.gohighlevel.com/support/solutions/articles/155000005458-free-vs-premium-prospecting-in-highlevel" }],
  },
  {
    name: "Vendasta",
    kind: "White-label platform for agencies",
    charge: "A monthly minimum starting at $99, $499 or $999, spent on the products you deploy. The two higher levels need a one-year contract.",
    report: "Its pricing page lists 10, 25 or 50 Snapshot Reports a month and does not list a lead-finding feature.",
    ahead: "Many products an agency can resell under its own brand.",
    differ: "Acelune starts with finding the businesses that need your service.",
    sources: [{ label: "Vendasta pricing page", href: "https://www.vendasta.com/pricing/?tier=starter-tier" }],
  },
  {
    name: "n8n templates",
    kind: "Do-it-yourself lead workflows",
    charge: "The template is often free; you run n8n and pay for the AI and data services it calls.",
    report: "The templates we read take businesses from a map search, ask an AI to score them and write an email, and send it.",
    ahead: "Cheap to start, and you can change any step yourself.",
    differ: "Acelune uses many sources, removes duplicates, checks contacts, shows a dated reason to get in touch, and handles replies, unsubscribes and limits.",
    sources: [
      { label: "Example template 1", href: "https://n8n.io/workflows/8269-automate-b2b-lead-generation-and-email-campaigns-with-google-maps-sendgrid-and-ai/" },
      { label: "Example template 2", href: "https://n8n.io/workflows/5811-find-leads-on-google-maps-and-reach-out-automatically-gpt-4-airtable-gmail/" },
    ],
  },
];

const included = [
  "Proven leads show the need, the date and where it was seen, and are held 60 days against others who sell the same thing",
  "Every page of map results, then suburbs and nearby towns, past the ~120-result cap of a single search",
  "Directories, OpenStreetMap, Overture and the open web merged and de-duplicated",
  "Email, phone and social profiles from the business's own site, and the owner's name when it is public",
  "Email and phone checks, shown on each lead; dead contacts credited back",
  "An API and an AI-assistant (MCP) connection to your own leads",
  "Scoring with the reason behind each score",
  "CRM, pipeline, sequences, replies and CSV export",
  "Booking pages and a calendar that refuses double bookings",
  "Lead routing rules and an enquiry form for your own website",
  "Unlimited teammates on every plan",
  TEST_RESULT,
];

export default function ComparePage() {
  return (
    <main className="min-h-screen bg-surface text-ink">
      <header className="border-b border-line bg-surface-2">
        <div className="mx-auto flex max-w-6xl items-center justify-between gap-4 px-5 py-4 sm:px-8">
          <Link href="/" className="flex items-center gap-2.5" aria-label="Acelune home">
            <Logo />
            <span className="brand-wordmark">Acelune</span>
          </Link>
          <div className="flex items-center gap-2">
            <ThemeToggle />
            <Link href="/pricing" className="btn-ghost btn-sm hidden sm:inline-flex">Pricing</Link>
            <Link href="/signup" className="btn-primary btn-sm">Start free</Link>
          </div>
        </div>
      </header>

      <section className="mx-auto max-w-6xl px-5 pb-20 pt-12 sm:px-8 sm:pt-16">
        <div className="max-w-3xl">
          <p className="eyebrow text-brand-700 dark:text-brand-300">Compare</p>
          <h1 className="mt-4 font-display text-[2.25rem] font-semibold leading-[1.08] tracking-[-0.032em] text-ink sm:text-[3rem]">How Acelune compares</h1>
          <p className="mt-5 text-base leading-7 text-ink-muted">Each tool below is good at something. This page shows how each one charges, what its users report, and where it is ahead of us and how Acelune is different, with the source for every number. Prices were checked in December 2026 and change often; check the vendor&apos;s own page before you buy.</p>
        </div>

        <div className="mt-10 grid gap-4 md:grid-cols-2">
          {rivals.map((r) => (
            <article key={r.name} aria-label={`Acelune vs ${r.name}`} className="flex flex-col rounded-xl border border-line bg-surface-2 p-6 shadow-card">
              <h2 className="section-title text-base">Acelune vs {r.name}</h2>
              <p className="mt-1 text-[0.8125rem] text-ink-faint">{r.kind}</p>
              <dl className="mt-5 space-y-4 text-[0.875rem] leading-6">
                <div><dt className="font-semibold text-ink">How they charge</dt><dd className="text-ink-muted">{r.charge}</dd></div>
                <div><dt className="font-semibold text-ink">What users report</dt><dd className="text-ink-muted">{r.report}</dd></div>
                <div><dt className="font-semibold text-ink">Where it is ahead</dt><dd className="text-ink-muted">{r.ahead}</dd></div>
                <div><dt className="font-semibold text-ink">How Acelune differs</dt><dd className="text-ink-muted">{r.differ}</dd></div>
              </dl>
              <ul className="mt-auto space-y-1 pt-5 text-xs text-ink-faint">
                {r.sources.map((s) => <li key={s.href}><a href={s.href} className="link" rel="noopener noreferrer" target="_blank">{s.label}</a></li>)}
              </ul>
            </article>
          ))}
        </div>

        <div className="mt-12 rounded-xl border border-line bg-surface-2 p-6 shadow-card">
          <h2 className="section-title text-base">Included in every Acelune plan</h2>
          <ul className="mt-4 grid gap-2.5 text-[0.875rem] text-ink-muted sm:grid-cols-2">
            {included.map((line) => (
              <li key={line} className="flex gap-2"><Icon name="check" size={15} className="mt-1 shrink-0 text-brand-600 dark:text-brand-300" /><span>{line}</span></li>
            ))}
          </ul>
          <div className="mt-6 flex flex-wrap gap-3">
            <Link href="/signup" className="btn-primary">Start free, no card</Link>
            <Link href="/pricing" className="btn-secondary">See pricing</Link>
          </div>
        </div>
      </section>

      <footer className="border-t border-line px-5 py-6 sm:px-8">
        <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-3 text-xs text-ink-faint">
          <span>Acelune</span>
          <nav className="flex gap-4" aria-label="Legal"><Link href="/privacy" className="hover:text-ink">Privacy</Link><Link href="/terms" className="hover:text-ink">Terms</Link><Link href="/security" className="hover:text-ink">Security</Link></nav>
        </div>
      </footer>
    </main>
  );
}
