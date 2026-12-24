/** What the public pages show about each plan. Numbers and prices come from GET /public/plans when it answers; app/core/plans.py is the source and tests/test_plans_match_portal.py keeps this copy equal. */
export type Plan = {
  key: string; name: string; price: number; annual: number; list: number; verified: number;
  label: string; features: string[]; cta: string; featured?: boolean; contact?: boolean;
};

export const PLANS: Plan[] = [
  { key: "free", name: "Free", price: 0, annual: 0, list: 100, verified: 10, label: "Try it with real leads",
    features: ["No card required", "Count any market for free"], cta: "Start free" },
  { key: "starter", name: "Starter", price: 29, annual: 23, list: 5000, verified: 100, label: "For buyers who mainly want lead lists",
    features: ["Everything in Free", "Websites read for owners and emails"], cta: "Start Starter" },
  { key: "growth", name: "Growth", price: 149, annual: 119, list: 25000, verified: 1500, label: "For teams with a steady sales motion",
    features: ["Everything in Starter", "Exclusive verified leads by territory", "Up to 5 client workspaces"], cta: "Choose Growth", featured: true },
  { key: "agency", name: "Agency", price: 399, annual: 319, list: 100000, verified: 6000, label: "For agencies that serve many clients",
    features: ["Everything in Growth", "Up to 25 client workspaces that share your leads", "Client reports with your brand"], cta: "Choose Agency" },
  { key: "managed", name: "Managed", price: 699, annual: 559, list: 25000, verified: 1000, label: "Our team runs the search for you",
    features: ["A person checks every verified request before it starts", "Exclusive verified leads by territory"], cta: "Talk to us", contact: true },
];

export const EVERY_PLAN = ["CRM and pipeline", "Unlimited teammates", "Email sequences from your own mailbox", "Duplicates and opt-outs removed", "CSV export", "HubSpot, Pipedrive, Close and GoHighLevel push", "Signed webhooks"];

export const count = (n: number) => n.toLocaleString("en-US");
