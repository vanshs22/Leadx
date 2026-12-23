"use client";

import { useEffect, useState } from "react";
import { crmTools } from "@/lib/api";
import { getTenantId } from "@/lib/tenant";
import { Badge, Panel } from "@/components/ui/Primitives";

type Timing = Awaited<ReturnType<typeof crmTools.whyNow>>["why_now"];
const plain = (value: string) => value.replace(/_/g, " ");

/** Dated, sourced reasons to contact this lead now. Shows nothing when there are none. */
export function WhyNow({ leadId }: { leadId?: string }) {
  const [timing, setTiming] = useState<Timing | null>(null);
  useEffect(() => {
    const tenantId = getTenantId();
    let current = true;
    setTiming(null);
    if (tenantId && leadId) crmTools.whyNow(tenantId, leadId).then((r) => { if (current) setTiming(r.why_now); }).catch(() => {});
    return () => { current = false; };
  }, [leadId]);

  if (!timing?.reasons?.length) return null;
  return (
    <Panel title="Why now" description={timing.angle ? `Suggested angle: ${plain(timing.angle)}` : undefined} actions={<Badge tone="brand">Timing {timing.timing_score}/100</Badge>} className="animate-fade-up">
      <ul className="space-y-3">
        {timing.reasons.map((reason) => (
          <li key={reason.text} className="text-[0.8125rem] leading-5 text-ink">
            {reason.text}
            <span className="block text-xs text-ink-faint">
              Source: {reason.source_url?.startsWith("https://") ? <a className="link" href={reason.source_url} target="_blank" rel="noreferrer">{plain(reason.source)}</a> : plain(reason.source)}
            </span>
          </li>
        ))}
      </ul>
    </Panel>
  );
}
