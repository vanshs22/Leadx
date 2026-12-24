import type { Metadata } from "next";

export const metadata: Metadata = {
  title: "Free sample leads",
  description: "Try Acelune free: preview scored, verified local-business leads for your vertical and city before you buy.",
  alternates: { canonical: "/sample" },
  openGraph: { url: "/sample", title: "Free sample leads | Acelune" },
};

export default function SampleLayout({ children }: { children: React.ReactNode }) {
  return children;
}
