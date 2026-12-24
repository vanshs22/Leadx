"use client";

import { useState } from "react";
import { Icon } from "@/components/ui/Icon";
import { Notice } from "@/components/ui/Primitives";
import { crmOrders, whenReady, type BulkSearch, type MorePlaces } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";

export const n = (value: number | null | undefined) => Number(value || 0).toLocaleString("en-US");
export const COUNTRIES = [
  ["US", "United States"], ["GB", "United Kingdom"], ["IN", "India"], ["CA", "Canada"], ["AU", "Australia"], ["IE", "Ireland"], ["NZ", "New Zealand"],
  ["DE", "Germany"], ["FR", "France"], ["ES", "Spain"], ["IT", "Italy"], ["NL", "Netherlands"], ["BE", "Belgium"], ["CH", "Switzerland"], ["AT", "Austria"],
  ["SE", "Sweden"], ["NO", "Norway"], ["DK", "Denmark"], ["FI", "Finland"], ["PL", "Poland"], ["PT", "Portugal"], ["MX", "Mexico"], ["BR", "Brazil"],
  ["AE", "United Arab Emirates"], ["SG", "Singapore"], ["ZA", "South Africa"],
] as const;
const STATES = "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY".split(" ");

/** Industry, country, state and city: the same four questions wherever leads are ordered. */
export function PlaceFields({ id, value, onChange }: { id: string; value: BulkSearch; onChange: (part: Partial<BulkSearch>) => void }) {
  return (
    <>
      <div>
        <label className="field-label" htmlFor={`${id}-industry`}>Industry</label>
        <input id={`${id}-industry`} className="input" required minLength={2} maxLength={80} placeholder="dentist" list={`${id}-industries`} value={value.vertical} onChange={(e) => onChange({ vertical: e.target.value })} />
        <datalist id={`${id}-industries`}>{["dentist", "lawyer", "roofing", "plumber", "hvac", "real estate agent", "gym", "restaurant", "beauty salon", "accountant", "auto repair", "veterinarian"].map((x) => <option key={x} value={x} />)}</datalist>
      </div>
      <div>
        <label className="field-label" htmlFor={`${id}-country`}>Country</label>
        <select id={`${id}-country`} className="select" value={value.country} onChange={(e) => onChange({ country: e.target.value, region: "" })}>{COUNTRIES.map(([code, name]) => <option key={code} value={code}>{name}</option>)}</select>
      </div>
      {value.country === "US" ? (
        <div>
          <label className="field-label" htmlFor={`${id}-state`}>State</label>
          <select id={`${id}-state`} className="select" value={value.region} onChange={(e) => onChange({ region: e.target.value })}><option value="">All states</option>{STATES.map((x) => <option key={x}>{x}</option>)}</select>
        </div>
      ) : null}
      <div>
        <label className="field-label" htmlFor={`${id}-city`}>City (optional)</label>
        <input id={`${id}-city`} className="input" maxLength={80} value={value.city} onChange={(e) => onChange({ city: e.target.value })} />
      </div>
    </>
  );
}

/** Honest shortage: when a search has too few businesses, offer places close by and related industries. Nothing is ordered without a click. */
export function MorePlacesPanel({ search, onPick }: { search: BulkSearch; onPick: (part: Partial<BulkSearch>) => void }) {
  const [found, setFound] = useState<Extract<MorePlaces, { status: "ready" }> | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function look() {
    setBusy(true); setError("");
    try { setFound(await whenReady(() => crmOrders.morePlaces(getTenantId(), search), () => false)); }
    catch (caught) { setError(caught instanceof Error ? caught.message : "Could not look for more places."); }
    finally { setBusy(false); }
  }

  if (!found) return (
    <div className="space-y-2">
      {error ? <Notice tone="danger">{error}</Notice> : null}
      <button type="button" className="btn-secondary btn-sm" disabled={busy} aria-busy={busy} onClick={() => void look()}><Icon name="search" size={14} />{busy ? "Looking, up to a minute…" : "Show more places and related industries"}</button>
    </div>
  );
  if (!found.nearby.length && !found.related.length) return <p className="text-[0.8125rem] text-ink-muted">Nothing similar close by. Try a larger area.</p>;
  return (
    <div className="space-y-3">
      {found.nearby.length ? <div><div className="field-label">Close by</div><div className="flex flex-wrap gap-2">{found.nearby.map((p) => (
        <button key={`${p.city}-${p.region}`} type="button" className="btn-secondary btn-sm" onClick={() => onPick({ ...search, city: p.city || "", region: search.country === "US" ? p.region || "" : search.city ? "" : p.region || "" })}>
          {[p.city, p.region].filter(Boolean).join(", ")} <span className="tabular-nums text-ink-muted">{n(p.total)}</span></button>))}</div></div> : null}
      {found.related.length ? <div><div className="field-label">Related industries in the same place</div><div className="flex flex-wrap gap-2">{found.related.map((r) => (
        <button key={r.vertical} type="button" className="btn-secondary btn-sm capitalize" onClick={() => onPick({ ...search, vertical: r.vertical })}>{r.vertical} <span className="tabular-nums text-ink-muted">{n(r.total)}</span></button>))}</div></div> : null}
    </div>
  );
}
