import { ManageBooking } from "@/components/public/BookingPage";

export const metadata = { title: "Your meeting | Acelune", robots: { index: false, follow: false }, referrer: "no-referrer" };

export default async function Page({ params }: { params: Promise<{ ref: string; token: string }> }) {
  const { ref, token } = await params;
  return <ManageBooking refId={ref} token={token} />;
}
