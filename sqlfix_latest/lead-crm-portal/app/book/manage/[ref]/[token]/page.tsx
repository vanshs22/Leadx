import { ManageBooking } from "@/components/public/BookingPage";

export const metadata = { title: "Your meeting | Acelune", robots: { index: false, follow: false }, referrer: "no-referrer" };

export default async function Page({ params, searchParams }: { params: Promise<{ ref: string; token: string }>; searchParams: Promise<{ confirm?: string }> }) {
  const { ref, token } = await params;
  return <ManageBooking refId={ref} token={token} confirm={(await searchParams).confirm} />;
}
