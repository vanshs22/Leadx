import { INDUSTRIES } from "@/lib/industries";
import type { MetadataRoute } from "next";

export default function sitemap(): MetadataRoute.Sitemap {
  const base = (process.env.NEXT_PUBLIC_APP_URL || "http://localhost:3000").replace(/\/$/, "");
  return ["", "/pricing", "/compare", "/sample", "/count", "/site-check", "/help", ...INDUSTRIES.map((i) => `/industries/${i.slug}`), "/contact", "/status", "/privacy", "/terms", "/dpa", "/security", "/cookies", "/acceptable-use", "/refunds", "/subprocessors", "/login", "/signup"]
    .map((p) => ({ url: `${base}${p}`, changeFrequency: "monthly" as const, priority: p === "" ? 1 : 0.5 }));
}
