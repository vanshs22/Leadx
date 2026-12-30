import { BookingPage } from "@/components/public/BookingPage";

export const metadata = { title: "Book a meeting | Acelune", robots: { index: false, follow: false } };

export default async function Page({ params }: { params: Promise<{ typeId: string }> }) {
  return <BookingPage typeId={(await params).typeId} />;
}
