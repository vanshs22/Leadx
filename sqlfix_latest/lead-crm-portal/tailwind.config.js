/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ["./app/**/*.{js,ts,jsx,tsx}", "./components/**/*.{js,ts,jsx,tsx}"],
  darkMode: "class",
  theme: {
    extend: {
      colors: {
        // Neutral ink does the work, violet marks selection.
        // `brand` and `signal` keep their names so every page follows the theme.
        brand: {
          50: "#F5F5F4", 100: "#E9E9E7", 200: "#D4D4D2", 300: "#B8B8BE",
          400: "#85858E", 500: "#5F5F66", 600: "#45454B", 700: "#2B2B2F",
          800: "#1D1D20", 900: "#121214",
        },
        signal: {
          50: "#F2F0FF", 100: "#E6E1FF", 200: "#CFC5FF", 300: "#B3A2FF",
          400: "#8B6EFF", 500: "#7A58F6", 600: "#6A46E8", 700: "#5735C4",
          800: "#442A99", 900: "#22144D",
        },
        accent: {
          50: "#F2F0FF", 100: "#E6E1FF", 200: "#CFC5FF", 300: "#B3A2FF",
          400: "#8B6EFF", 500: "#7A58F6", 600: "#6A46E8", 700: "#5735C4",
          800: "#442A99", 900: "#22144D",
        },
        // Danger scale (legacy name).
        rust: {
          50: "#FDF2F2", 100: "#FBE0E0", 200: "#F5BFBF", 300: "#EC9393",
          400: "#DF6363", 500: "#C93C3C", 600: "#AD2B2B", 700: "#8E2323",
          800: "#6D1D1D", 900: "#471515",
        },
        surface: {
          DEFAULT: "rgb(var(--surface) / <alpha-value>)",
          2: "rgb(var(--surface-2) / <alpha-value>)",
          3: "rgb(var(--surface-3) / <alpha-value>)",
        },
        ink: {
          DEFAULT: "rgb(var(--ink) / <alpha-value>)",
          muted: "rgb(var(--ink-muted) / <alpha-value>)",
          faint: "rgb(var(--ink-faint) / <alpha-value>)",
        },
        line: {
          DEFAULT: "rgb(var(--line) / <alpha-value>)",
          strong: "rgb(var(--line-strong) / <alpha-value>)",
        },
      },
      fontFamily: {
        display: ["var(--font-display)", "ui-sans-serif", "system-ui", "sans-serif"],
        sans: ["var(--font-sans)", "ui-sans-serif", "system-ui", "-apple-system", "Segoe UI", "Roboto", "Helvetica Neue", "Arial", "sans-serif"],
        mono: ["var(--font-mono)", "ui-monospace", "SFMono-Regular", "Menlo", "monospace"],
      },
      fontSize: {
        "2xs": ["0.6875rem", { lineHeight: "1rem" }],
      },
      boxShadow: {
        card: "0 0 #0000",
        lift: "0 12px 32px -8px rgb(var(--shadow-color) / .18), 0 2px 6px rgb(var(--shadow-color) / .06)",
        glow: "0 0 0 1px rgb(var(--brand) / .18)",
      },
      borderRadius: {
        lg: "0.625rem",
        xl: "1rem",
        "2xl": "1.25rem",
        xl2: "1rem",
      },
    },
  },
  plugins: [],
};
