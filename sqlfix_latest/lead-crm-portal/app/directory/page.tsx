import Link from "next/link";
import { PublicPage } from "@/components/public/PublicPage";
import { areaSlug, loadAreas } from "@/lib/areas";

export const metadata = { title: "Local businesses by trade and town | Acelune", description: "How many businesses of each trade we have found in each town.", alternates: { canonical: "/directory" } };

export default async function DirectoryPage() {
  const areas = await loadAreas();
  return (
    <PublicPage>
      <h1 className="page-title">Businesses by trade and town</h1>
      <p className="mb-6 mt-3 text-ink-muted">Towns where we have found at least 20 businesses of a kind.</p>
      {areas.length ? (
        <ul className="grid gap-2 sm:grid-cols-2">{areas.map((a) => <li key={areaSlug(a)}><Link className="link" href={`/directory/${areaSlug(a)}`}>{a.trade} in {a.city}, {a.state}</Link> <span className="tabular-nums text-ink-muted">{a.leads.toLocaleString("en-US")}</span></li>)}</ul>
      ) : <p className="text-ink-muted">No town has 20 yet. Count any trade and place with the <Link className="link" href="/count">free counter</Link>.</p>}
    </PublicPage>
  );
}
