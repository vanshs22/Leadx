import Link from "next/link";
import { PublicPage } from "@/components/public/PublicPage";

export const metadata = { title: "Help | Acelune", description: "Answers about leads, quality, automatic delivery, email and billing.", alternates: { canonical: "/help" } };

const ANSWERS: Array<[string, string]> = [
  ["How do I get my first leads?", "Sign up, confirm your email, and say what you sell, to whom and where. Acelune shows how many businesses exist and delivers the free ones. No one has to approve it."],
  ["What is the difference between a list lead and a verified lead?", "A list lead is an open business from public business data, with duplicates and opt-outs removed. For a verified lead we also read the website, look for the owner, check the email and score the business against your target. Each kind has its own monthly number."],
  ["Where do the leads come from?", "From open business data, public registers, public directories, public search results and the businesses' own websites. We follow the rules websites publish for automated readers and do not get around logins or captchas."],
  ["What if a lead is wrong?", "Report it from the lead. A bounced email, a closed business, a wrong number or a duplicate reported within 14 days of delivery gives the lead back to your monthly number, up to a monthly limit."],
  ["Can other customers get the same lead?", "Yes, within limits. At most 3 customers who sell the same kind of thing ever get a business, at most 3 new customers in any 90 days, with at least 14 days between them. You get the ones sold least first. On plans with exclusive territories, no one who sells what you sell gets your verified leads."],
  ["What happens when an area runs out?", "Acelune says so and shows how many exist. It offers places nearby and related industries, and orders nothing until you choose."],
  ["Can I get new leads every week by themselves?", "Yes. Open Automatic leads, pick a target, how many and how often. You can have several targets, and pause or remove each one."],
  ["How do I send emails?", "Connect your own mailbox under Integrations. Sequences go out from it, stop when someone replies, and leave out everyone who opted out."],
  ["Can I take my data with me?", "Yes. Export leads as CSV, or push them to HubSpot, Pipedrive, Close or GoHighLevel."],
  ["How do I cancel?", "Open Billing and cancel. The plan stays until the end of the paid period."],
  ["My business is on a list. How do I get removed?", "Write to us from the contact page with the business name and the email or phone. We remove it and keep it out of future lists."],
];

export default function HelpPage() {
  return (
    <PublicPage>
      <h1 className="page-title">Help</h1>
      <dl className="mt-8 space-y-7">
        {ANSWERS.map(([question, answer]) => <div key={question}><dt className="font-semibold text-ink">{question}</dt><dd className="mt-1.5 leading-7 text-ink-muted">{answer}</dd></div>)}
      </dl>
      <p className="mt-10 text-ink-muted">Something else? <Link className="link" href="/contact">Write to us</Link>.</p>
    </PublicPage>
  );
}
