import Link from "next/link";
import { PublicPage } from "@/components/public/PublicPage";
import { CountTool } from "@/components/public/CountTool";
import { INDUSTRIES } from "@/lib/industries";

export const metadata = {
  title: "How many businesses are there? Free counter | Acelune",
  description: "Count the open businesses of any kind in a city, state or country. Free, no signup.",
  alternates: { canonical: "/count" },
};

export default function CountPage() {
  return (
    <PublicPage>
      <h1 className="page-title">How many dentists are in Austin?</h1>
      <p className="mb-6 mt-3 text-ink-muted">Pick any kind of business and any place. Free, no signup.</p>
      <CountTool />
      <h2 className="section-title mt-10">By industry</h2>
      <ul className="mt-3 flex flex-wrap gap-2">{INDUSTRIES.map((i) => <li key={i.slug}><Link className="btn-ghost btn-sm" href={`/industries/${i.slug}`}>{i.name}</Link></li>)}</ul>
    </PublicPage>
  );
}
