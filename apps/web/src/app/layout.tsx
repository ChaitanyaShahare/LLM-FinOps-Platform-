import type { Metadata } from "next";
import "./globals.css";

export const metadata: Metadata = {
  title: "Enterprise LLM Token Optimisation Platform",
  description: "Provider-agnostic LLM FinOps for CFO, FinOps, Engineering & App Owners",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en">
      <body>{children}</body>
    </html>
  );
}
