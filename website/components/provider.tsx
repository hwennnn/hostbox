'use client';
import { RootProvider } from 'fumadocs-ui/provider/next';
import type { ReactNode } from 'react';
import Search from './search';

// Light for everybody, whatever the computer is set to, until the reader picks dark with the switch. The key is this
// site's own: "theme" held what earlier visits stored, and every other site under the same address writes it too.
// Fumadocs also changes the theme when somebody presses D, which nobody expects while reading.
const theme = { defaultTheme: 'light', enableSystem: false, storageKey: 'hostbox-theme', hotKey: false } as const;

export function Provider({ children }: { children: ReactNode }) {
  return <RootProvider theme={theme} search={{ SearchDialog: Search }}>{children}</RootProvider>;
}
