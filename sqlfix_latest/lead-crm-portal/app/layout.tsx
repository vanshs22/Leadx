import type { Metadata, Viewport } from "next";
// Self-hosted variable fonts: no runtime request to a font CDN, works offline in Docker builds.
import "@fontsource-variable/geist/index.css";
import "@fontsource-variable/jetbrains-mono/index.css";
import "./globals.css";
import { ThemeProvider } from "@/components/theme/ThemeProvider";
import { RememberRef } from "@/components/public/RememberRef";

export const dynamic = "force-dynamic";

const siteUrl = process.env.NEXT_PUBLIC_APP_URL || "http://localhost:3000";
const description = "High-signal lead intelligence and revenue workspace";

export const metadata: Metadata = {
  metadataBase: new URL(siteUrl),
  title: { default: "Acelune — Revenue Intelligence", template: "%s | Acelune" },
  description,
  openGraph: { type: "website", siteName: "Acelune", title: "Acelune — Revenue Intelligence", description },
  twitter: { card: "summary_large_image", title: "Acelune — Revenue Intelligence", description },
};

export const viewport: Viewport = {
  themeColor: [
    { media: "(prefers-color-scheme: light)", color: "#F0EFE8" },
    { media: "(prefers-color-scheme: dark)", color: "#040405" },
  ],
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className="dark" suppressHydrationWarning>
      <body
        className="font-sans antialiased"
        style={{
          "--font-sans": '"Geist Variable", ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
          "--font-display": '"Geist Variable", ui-sans-serif, system-ui, -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif',
          "--font-mono": '"JetBrains Mono Variable", "JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace',
        } as React.CSSProperties}
      >
        <RememberRef />
        <ThemeProvider>{children}</ThemeProvider>
      </body>
    </html>
  );
}
