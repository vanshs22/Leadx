import { PublicPage } from "@/components/public/PublicPage";
import { SiteCheck } from "@/components/public/SiteCheck";

export const metadata = {
  title: "Free website check | Acelune",
  description: "See if a business website has online booking, works on phones and tells search engines what it is. Free, no signup.",
  alternates: { canonical: "/site-check" },
};

export default function SiteCheckPage() {
  return (
    <PublicPage>
      <h1 className="page-title">Free website check</h1>
      <p className="mb-6 mt-3 text-ink-muted">Enter a business website. We read its home page and list what is missing. Free, no signup.</p>
      <SiteCheck />
    </PublicPage>
  );
}
