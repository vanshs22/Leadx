/**
 * Mirrors the brand/signal/rust scales in tailwind.config.js. Recharts
 * renders SVG fill/stroke as literal attributes, which can't resolve
 * CSS custom properties the way Tailwind classes can — so chart color
 * gets its own small constant file instead of trying to read theme
 * variables at runtime. Keep in sync with tailwind.config.js by hand.
 */
export const chartColors = {
  brand: { 300: "#B3A2FF", 400: "#8B6EFF", 500: "#7A58F6", 600: "#6A46E8" },
  signal: { 300: "#6FB39A", 400: "#3E8E72", 500: "#2A6E57", 600: "#285A49" },
  rust: { 300: "#F7DE8A", 400: "#F2CD46", 500: "#D9B22C", 600: "#B08F1E" },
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
