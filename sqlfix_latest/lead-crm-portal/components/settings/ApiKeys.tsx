"use client";

import { useCallback, useEffect, useState } from "react";
import { crm } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";
import { getApiBase } from "@/lib/config";
import { Notice, Panel } from "@/components/ui/Primitives";

type Key = Awaited<ReturnType<typeof crm.apiKeys>>["keys"][number];

/** Keys for the customer's own programs and AI assistants. Owners and admins only; others see nothing. */
export function ApiKeys() {
  const [keys, setKeys] = useState<Key[] | null>(null);
  const [label, setLabel] = useState("");
  const [canWrite, setCanWrite] = useState(false);
  const [created, setCreated] = useState("");
  const [error, setError] = useState("");
  const load = useCallback(async () => { try { setKeys((await crm.apiKeys(getTenantId())).keys); } catch { setKeys(null); } }, []);
  useEffect(() => { void load(); }, [load]);
  if (keys === null) return null;
  const fail = (caught: unknown) => setError(caught instanceof Error ? caught.message : "Could not change the key.");
  return <Panel title="API keys" description="Use your leads from your own programs or an AI assistant. A key only reads unless you let it write.">
    {error ? <Notice tone="danger">{error}</Notice> : null}
    {created ? <Notice tone="warning" title="Copy this key now. It is not shown again."><code className="break-all">{created}</code></Notice> : null}
    <form className="mt-3 flex flex-wrap gap-2" onSubmit={async (e) => { e.preventDefault(); setError(""); try { setCreated((await crm.createApiKey(getTenantId(), label, canWrite)).key); setLabel(""); setCanWrite(false); await load(); } catch (caught) { fail(caught); } }}>
      <input aria-label="API key name" className="input max-w-xs" placeholder="Name, e.g. reporting" value={label} onChange={(e) => setLabel(e.target.value)} />
      <label className="flex items-center gap-2 text-sm text-ink-muted"><input type="checkbox" checked={canWrite} onChange={(e) => setCanWrite(e.target.checked)} />May order leads, change leads and add contacts</label>
      <button type="submit" className="btn-primary">Create key</button>
    </form>
    <ul className="mt-4 space-y-2 text-sm">
      {keys.filter((k) => !k.revoked_at).map((k) => <li key={k.id} className="flex items-center justify-between gap-3"><span>{k.label || "Unnamed"} <span className="text-xs text-ink-faint">{k.can_write ? "read and write · " : "read only · "}{k.last_used_at ? `last used ${new Date(k.last_used_at).toLocaleDateString()}` : "never used"}</span></span><button type="button" className="btn-ghost btn-sm" aria-label={`Remove key ${k.label || "Unnamed"}`} onClick={async () => { try { await crm.revokeApiKey(getTenantId(), k.id); setCreated(""); await load(); } catch (caught) { fail(caught); } }}>Remove</button></li>)}
    </ul>
    <p className="mt-4 break-all text-xs text-ink-faint">Leads: GET {getApiBase()}/v1/leads with header X-API-Key. AI assistant (MCP) address: {getApiBase()}/mcp with the key as a Bearer token.</p>
  </Panel>;
}
