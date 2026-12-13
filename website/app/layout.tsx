import type { Metadata } from 'next';
import { Inter, JetBrains_Mono } from 'next/font/google';
import { Provider } from '@/components/provider';
import './global.css';

const inter = Inter({ subsets: ['latin'], variable: '--font-sans' });
const mono = JetBrains_Mono({ subsets: ['latin'], variable: '--font-mono' });

// Absolute site URL for Open Graph images: set by the docs workflow
// (actions/configure-pages), localhost in development.
const siteUrl = process.env.NEXT_PUBLIC_SITE_URL ?? 'http://localhost:3000';

export const metadata: Metadata = {
  metadataBase: new URL(siteUrl.endsWith('/') ? siteUrl : `${siteUrl}/`),
  title: {
    default: 'Akad — Data Contracts & Regulatory Rules for Batch Pipelines',
    template: '%s | Akad',
  },
  description:
    'A lightweight Python library and CLI for enforcing data contracts and regulatory rules on batch datasets—with clause-level traceability and zero infrastructure.',
};

export default function Layout({ children }: LayoutProps<'/'>) {
  return (
    <html lang="en" className={`${inter.variable} ${mono.variable} font-sans`} suppressHydrationWarning>
      <body className="flex min-h-screen flex-col">
        <Provider>{children}</Provider>
      </body>
    </html>
  );
}
