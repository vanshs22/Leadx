/** @type {import('tailwindcss').Config} */
module.exports = {
  content: ["./app/**/*.{js,ts,jsx,tsx}", "./components/**/*.{js,ts,jsx,tsx}"],
  darkMode: "class",
  theme: {
    extend: {
      colors: {
        // LeadX "Survey": pine does the work, one survey-orange marker.
        // `brand` and `signal` keep their names so every page follows the theme.
        brand: {
          50: "#F0F5F1", 100: "#E0EBE3", 200: "#C3D8CA", 300: "#9BBFA8",
          400: "#6A9C80", 500: "#467D61", 600: "#33634B", 700: "#23493A",
          800: "#17362B", 900: "#0E241D",
        },
        signal: {
          50: "#FFF5ED", 100: "#FFE8D5", 200: "#FDCDA9", 300: "#FBAA72",
          400: "#F47B35", 500: "#DD5B12", 600: "#B9470D", 700: "#94370E",
          800: "#762E10", 900: "#431608",
        },
        accent: {
          50: "#FFF5ED", 100: "#FFE8D5", 200: "#FDCDA9", 300: "#FBAA72",
          400: "#F47B35", 500: "#DD5B12", 600: "#B9470D", 700: "#94370E",
          800: "#762E10", 900: "#431608",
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
        lg: "0.375rem",
        xl: "0.5rem",
        "2xl": "0.625rem",
        xl2: "0.5rem",
      },
    },
  },
  plugins: [],
};
