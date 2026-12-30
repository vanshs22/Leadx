import type { MetadataRoute } from "next";

export default function robots(): MetadataRoute.Robots {
  const base = (process.env.NEXT_PUBLIC_APP_URL || "").replace(/\/$/, "");
  return {
    rules: [{ userAgent: "*", allow: ["/", "/pricing", "/privacy", "/terms", "/security", "/sample", "/count", "/site-check", "/help", "/industries/"], disallow: ["/admin", "/api", "/backend", "/dashboard", "/leads", "/audit/", "/today", "/pipeline", "/growth", "/import", "/intelligence", "/logs", "/notifications", "/onboarding", "/plays", "/replies", "/reports", "/revenue", "/search", "/sequences", "/settings", "/team", "/checkout", "/verify-email"] }],
    ...(base ? { sitemap: `${base}/sitemap.xml` } : {}),
  };
}
