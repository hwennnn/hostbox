import { DocsLayout } from 'fumadocs-ui/layouts/docs';
import type { ReactNode } from 'react';
import { baseOptions } from '@/lib/layout.shared';
import { pageTree } from '@/lib/library';

export default function Layout({ children }: { children: ReactNode }) {
  return (
    <DocsLayout tree={pageTree()} {...baseOptions()} sidebar={{ prefetch: false }}>
      {children}
    </DocsLayout>
  );
}
