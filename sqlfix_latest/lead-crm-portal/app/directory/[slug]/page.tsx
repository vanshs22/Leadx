import Link from "next/link";
import { notFound } from "next/navigation";
import { PublicPage } from "@/components/public/PublicPage";
import { areaSlug, loadAreas } from "@/lib/areas";

type Props = { params: Promise<{ slug: string }> };
const find = async (params: Props["params"]) => { const { slug } = await params; return (await loadAreas()).find((a) => areaSlug(a) === slug); };

export async function generateMetadata({ params }: Props) {
  const a = await find(params);
  return a ? { title: `${a.leads} ${a.trade} businesses in ${a.city}, ${a.state} | Acelune`, alternates: { canonical: `/directory/${areaSlug(a)}` } } : { title: "Not found" };
}

export default async function AreaPage({ params }: Props) {
  const a = await find(params);
  if (!a) notFound();
  return (
    <PublicPage>
      <h1 className="page-title">{a.trade} in {a.city}, {a.state}</h1>
      <p className="mt-3 text-ink-muted">We have found {a.leads.toLocaleString("en-US")} businesses of this kind here. The number changes as we search again.</p>
      <p className="mt-6 flex flex-wrap gap-3"><Link className="btn-primary" href="/signup">Get their contact details</Link><Link className="btn-ghost" href="/directory">Other towns</Link></p>
    </PublicPage>
  );
}
