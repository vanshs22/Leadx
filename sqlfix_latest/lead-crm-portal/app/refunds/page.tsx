import { LegalDoc } from "@/components/legal/LegalDoc";
import { DOCS } from "@/lib/legal";

export const metadata = { title: `${DOCS["refunds"].title} · Acelune`, description: DOCS["refunds"].summary };

export default function Page() {
  return <LegalDoc slug="refunds" />;
}
