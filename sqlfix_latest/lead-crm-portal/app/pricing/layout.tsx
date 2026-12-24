import type { Metadata } from "next";

export const metadata: Metadata = {
  title: "Pricing",
  description: "Simple Acelune pricing: start free, then scale verified leads, enrichment and outreach as your team grows.",
  alternates: { canonical: "/pricing" },
  openGraph: { url: "/pricing", title: "Acelune Pricing" },
};

export default function PricingLayout({ children }: { children: React.ReactNode }) {
  return children;
}
