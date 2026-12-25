import type { BaseLayoutProps } from 'fumadocs-ui/layouts/shared';
import { Mark } from '@/components/mark';
import { name } from './site.mjs';

/** What the front page and the docs share: the name, and the two places a reader starts from. */
export function baseOptions(): BaseLayoutProps {
  return {
    nav: {
      title: (
        <span className="inline-flex items-center gap-2 font-semibold tracking-tight">
          <Mark />
          {name}
        </span>
      ),
    },
    links: [
      { text: 'Manual', url: '/' },
      { text: 'Quickstart', url: '/quickstart' },
      { text: 'Systems tutorial', url: '/tutorial' },
    ],
  };
}
