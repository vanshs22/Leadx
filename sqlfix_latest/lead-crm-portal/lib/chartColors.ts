/**
 * Mirrors the brand/signal/rust scales in tailwind.config.js. Recharts
 * renders SVG fill/stroke as literal attributes, which can't resolve
 * CSS custom properties the way Tailwind classes can — so chart color
 * gets its own small constant file instead of trying to read theme
 * variables at runtime. Keep in sync with tailwind.config.js by hand.
 */
export const chartColors = {
  brand: { 300: "#FBAA72", 400: "#F47B35", 500: "#DD5B12", 600: "#B9470D" },
  signal: { 300: "#9BBFA8", 400: "#6A9C80", 500: "#467D61", 600: "#33634B" },
  rust: { 300: "#D9CBA6", 400: "#C7AF72", 500: "#AD8F45", 600: "#8C7233" },
};

export function tierColor(tier: string, dark = false) {
  const t = (tier || "C").toUpperCase();
  if (t === "A") return dark ? chartColors.brand[400] : chartColors.brand[500];
  if (t === "B") return dark ? chartColors.signal[400] : chartColors.signal[500];
  return dark ? chartColors.rust[400] : chartColors.rust[500];
}

// Green steps for funnel stages, the last (closest to won) takes the accent.
export const funnelShades = [
  chartColors.signal[300],
  chartColors.signal[400],
  chartColors.signal[500],
  chartColors.signal[600],
  chartColors.brand[500],
];
