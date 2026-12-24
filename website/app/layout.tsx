import '@fontsource-variable/inter/wght-italic.css';
import '@fontsource-variable/inter/wght.css';
import './global.css';
import type { Metadata } from 'next';
import type { ReactNode } from 'react';
import { Provider } from '@/components/provider';
import { name } from '@/lib/site.mjs';

export const metadata: Metadata = {
  title: { default: name, template: `%s · ${name}` },
  robots: { index: false, follow: false },
  referrer: 'no-referrer',
};

export default function Layout({ children }: { children: ReactNode }) {
  return (
    <html lang="en" suppressHydrationWarning>
      <body className="flex flex-col min-h-screen">
        <Provider>{children}</Provider>
      </body>
    </html>
  );
}
