import { toJsx } from 'fumadocs-core/utils/hast-to-jsx';
import type { Root } from 'hast';
import { Accordion, Accordions } from 'fumadocs-ui/components/accordion';
import { Callout } from 'fumadocs-ui/components/callout';
import { CodeBlock, Pre } from 'fumadocs-ui/components/codeblock';
import { Card, Cards } from 'fumadocs-ui/components/card';
import { Step, Steps } from 'fumadocs-ui/components/steps';
import { Tab, Tabs } from 'fumadocs-ui/components/tabs';
import defaultMdxComponents from 'fumadocs-ui/mdx';
import type { HTMLAttributes, ReactNode } from 'react';
import { ConsoleBlock, Heading, Sample } from './console';
import { Mermaid } from './mermaid';

/** Fumadocs' own parts, for each element lib/render.ts makes: its code block, table, heading, link, card, and callout. */
const components = {
  ...defaultMdxComponents,
  ...Object.fromEntries((['h1', 'h2', 'h3', 'h4', 'h5', 'h6'] as const).map((as) => [
    as, (props: HTMLAttributes<HTMLHeadingElement>) => <Heading {...props} as={as} />,
  ])),
  pre: Sample,
  steps: Steps,
  step: Step,
  tabs: ({ labels, children }: { labels: string; children: ReactNode }) => <Tabs items={labels.split('|')}>{children}</Tabs>,
  tab: Tab,
  cards: Cards,
  card: Card,
  callout: Callout,
  diagram: Mermaid,
  'console-block': ConsoleBlock,
  transcript: ({ children }: { children: ReactNode }) => <CodeBlock allowCopy={false}><Pre>{children}</Pre></CodeBlock>,
  fold: ({ title, children }: { title: string; children: ReactNode }) => (
    <Accordions>
      <Accordion title={title}>{children}</Accordion>
    </Accordions>
  ),
};

export function Markdown({ tree }: { tree: Root }) {
  return toJsx(tree, { components: components as never });
}
