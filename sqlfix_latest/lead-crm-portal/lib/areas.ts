/** Counts of saved businesses by trade and town, read on the server for the public pages. */
export type Area = { trade: string; city: string; state: string; leads: number };

export const areaSlug = (a: Area) => [a.trade, a.city, a.state].map((s) => s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "")).join("--");

export async function loadAreas(): Promise<Area[]> {
  const api = (process.env.API_UPSTREAM || "").replace(/\/$/, "");
  if (!api) return [];
  try {
    const r = await fetch(`${api}/public/areas`, { next: { revalidate: 3600 }, signal: AbortSignal.timeout(5000) });
    return r.ok ? (await r.json()).areas : [];
  } catch {
    return [];
  }
}
