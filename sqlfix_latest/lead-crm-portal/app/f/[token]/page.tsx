import { EnquiryForm } from "@/components/public/EnquiryForm";

export const metadata = { title: "Send a message", robots: { index: false, follow: false } };

export default async function Page({ params, searchParams }: { params: Promise<{ token: string }>; searchParams: Promise<{ chat?: string }> }) {
  return <EnquiryForm token={(await params).token} chat={(await searchParams).chat === "1"} />;
}
