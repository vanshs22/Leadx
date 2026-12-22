"use client";

import { Area, AreaChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";

type Point = { label: string; value: number };

/** Daily counts as one area. Colours come from tokens, so both themes follow. */
export function TrendArea({ data, name }: { data: Point[]; name: string }) {
  return (
    <>
      <div className="h-44 w-full" aria-hidden="true">
        <ResponsiveContainer width="100%" height="100%">
          <AreaChart data={data} margin={{ top: 8, right: 8, bottom: 0, left: 0 }}>
            <defs>
              <linearGradient id="trend-fill" x1="0" y1="0" x2="0" y2="1">
                <stop offset="0%" stopColor="rgb(var(--accent))" stopOpacity={0.32} />
                <stop offset="100%" stopColor="rgb(var(--accent))" stopOpacity={0} />
              </linearGradient>
            </defs>
            <CartesianGrid vertical={false} stroke="rgb(var(--line))" />
            <XAxis dataKey="label" tickLine={false} axisLine={false} tick={{ fill: "rgb(var(--ink-faint))", fontSize: 11 }} minTickGap={24} />
            <YAxis allowDecimals={false} tickLine={false} axisLine={false} width={32} tick={{ fill: "rgb(var(--ink-faint))", fontSize: 11 }} />
            <Tooltip
              cursor={{ stroke: "rgb(var(--ink-faint))", strokeWidth: 1 }}
              contentStyle={{ background: "rgb(var(--surface-3))", border: "1px solid rgb(var(--line-strong))", borderRadius: 10, fontSize: 12 }}
              labelStyle={{ color: "rgb(var(--ink-muted))" }}
              itemStyle={{ color: "rgb(var(--ink))" }}
            />
            <Area type="monotone" dataKey="value" name={name} stroke="rgb(var(--accent))" strokeWidth={2} fill="url(#trend-fill)" activeDot={{ r: 4, stroke: "rgb(var(--surface-2))", strokeWidth: 2 }} animationDuration={900} />
          </AreaChart>
        </ResponsiveContainer>
      </div>
      <table className="sr-only">
        <caption>{name} per day</caption>
        <tbody>{data.map((point, index) => <tr key={index}><th scope="row">{point.label}</th><td>{point.value}</td></tr>)}</tbody>
      </table>
    </>
  );
}
