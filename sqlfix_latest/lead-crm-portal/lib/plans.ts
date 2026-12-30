/** What the public pages show about each plan. Numbers and prices come from GET /public/plans when it answers; app/core/plans.py is the source and tests/test_plans_match_portal.py keeps this copy equal. */
export type Plan = {
  key: string; name: string; price: number; annual: number; list: number; verified: number; proven: number;
  label: string; features: string[]; cta: string; featured?: boolean; contact?: boolean;
};

export const PLANS: Plan[] = [
  { key: "free", name: "Free", price: 0, annual: 0, list: 100, verified: 10, proven: 3, label: "Try it with real leads",
    features: ["No card required", "Count any market for free"], cta: "Start free" },
  { key: "starter", name: "Direct", price: 19, annual: 15, list: 5000, verified: 25, proven: 3, label: "For buyers who mainly want lead lists",
    features: ["Name, phone, website and address as found", "Export to your own tools"], cta: "Start Direct" },
  { key: "growth", name: "Enriched", price: 79, annual: 63, list: 5000, verified: 1000, proven: 10, label: "For teams that call and email",
    features: ["Websites read for owners and checked emails", "Exclusive verified leads by territory", "Up to 5 client workspaces"], cta: "Choose Enriched" },
  { key: "proven", name: "Proven", price: 249, annual: 199, list: 10000, verified: 1000, proven: 400, label: "Only businesses that show they need you",
    features: ["Everything in Enriched", "Each proven lead shows why, where we saw it and when"], cta: "Choose Proven", featured: true },
  { key: "agency", name: "Agency", price: 699, annual: 559, list: 50000, verified: 4000, proven: 1500, label: "For agencies that serve many clients",
    features: ["Everything in Proven", "Up to 25 client workspaces that share your leads", "Client reports with your brand"], cta: "Choose Agency" },
  { key: "managed", name: "Managed", price: 999, annual: 799, list: 10000, verified: 1000, proven: 400, label: "Our team runs the search for you",
    features: ["A person checks every verified request before it starts", "Exclusive verified leads by territory"], cta: "Talk to us", contact: true },
];

/** One payment, bought on the Billing page. app/core/plans.py LEAD_PACKS is the source. */
export const PACKS: { key: string; name: string; usd: number }[] = [
  { key: "list_5000", name: "5,000 list leads", usd: 25 },
  { key: "verified_100", name: "100 verified leads", usd: 15 },
  { key: "verified_500", name: "500 verified leads", usd: 65 },
  { key: "proven_100", name: "100 proven leads", usd: 99 },
  { key: "proven_500", name: "500 proven leads", usd: 399 },
];

export const EVERY_PLAN = ["CRM and pipeline", "Unlimited teammates", "Email sequences from your own mailbox", "Duplicates and opt-outs removed", "CSV export", "HubSpot, Pipedrive, Close and GoHighLevel push", "Signed webhooks"];

export const count = (n: number) => n.toLocaleString("en-US");
