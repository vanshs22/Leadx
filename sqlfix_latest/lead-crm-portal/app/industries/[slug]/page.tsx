import Link from "next/link";
import { notFound } from "next/navigation";
import { PublicPage } from "@/components/public/PublicPage";
import { CountTool } from "@/components/public/CountTool";
import { INDUSTRIES } from "@/lib/industries";

type Props = { params: Promise<{ slug: string }> };
const find = (slug: string) => INDUSTRIES.find((i) => i.slug === slug);

export const dynamicParams = false;
export const generateStaticParams = () => INDUSTRIES.map(({ slug }) => ({ slug }));

export async function generateMetadata({ params }: Props) {
  const { slug } = await params;
  const name = find(slug)?.name || "Businesses";
  return { title: `${name}: count them and get leads | Acelune`, description: `See how many ${name.toLowerCase()} are open in any city, state or country, and how many list a phone, website or email.`, alternates: { canonical: `/industries/${slug}` } };
}

export default async function IndustryPage({ params }: Props) {
  const industry = find((await params).slug);
  if (!industry) notFound();
  return (
    <PublicPage>
      <h1 className="page-title">Leads: {industry.name.toLowerCase()}</h1>
      <p className="mb-6 mt-3 text-ink-muted">See how many are open where you sell. Then get them as a list with phone, website and email where they publish one, without duplicates.</p>
      <CountTool industry={industry.term} />
      <p className="mt-8 text-sm text-ink-muted">Want to see real rows first? <Link className="link" href={`/sample?industry=${encodeURIComponent(industry.term)}`}>Open a free sample</Link>.</p>
    </PublicPage>
  );
}
