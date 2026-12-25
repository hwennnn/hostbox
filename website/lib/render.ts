// Renders one Markdown file to HTML, with its contents list and the text that search looks through.
import type { Element, ElementContent, Root } from 'hast';
import type { Root as MdRoot } from 'mdast';
import GithubSlugger from 'github-slugger';
import { toHtml } from 'hast-util-to-html';
import { toString } from 'hast-util-to-string';
import rehypeRaw from 'rehype-raw';
import remarkGfm from 'remark-gfm';
import remarkParse from 'remark-parse';
import remarkRehype from 'remark-rehype';
import { rehypeCode } from 'fumadocs-core/mdx-plugins/rehype-code';
import { unified } from 'unified';
import { SKIP, visit } from 'unist-util-visit';
import { firstSentence, MAP, TUTORIAL, type Doc, type Library } from './docs.ts';
import { resolveLink } from './links.ts';
import { repoIsPrivate, repoUrl } from './site.mjs';

export interface Heading {
  id: string;
  text: string;
  html: string;
  depth: number;
}

export interface Passage {
  /** The heading the text is under, or undefined before the first one. */
  heading?: string;
  text: string;
}

export interface Rendered {
  /** The page as a tree, with an element for each part a component draws: cards, a callout, a console block. */
  tree: Root;
  html: string;
  /** The headings the contents list shows. */
  toc: Heading[];
  headings: Heading[];
  passages: Passage[];
}

export const PRIVATE_NOTE = 'In the source repository, which is private';
export const isPrivate = (href: string) => repoIsPrivate && (href === repoUrl || href.startsWith(`${repoUrl}/`));

/** The HTML a page may write by hand. GitHub drops any other tag with no word of it, so the build says so. */
const RAW = new Set(['details', 'summary', 'br', 'kbd', 'sub', 'sup']);

function h(tagName: string, properties: Element['properties'], ...children: ElementContent[]): Element {
  return { type: 'element', tagName, properties, children };
}
const text = (value: string): ElementContent => ({ type: 'text', value });

/** The quote a piece of shell leaves open, or nothing. */
function openQuote(shell: string): string {
  let quote = '';
  for (const [mark] of shell.matchAll(/\\.|["']/g)) {
    if (!quote && mark.length === 1) quote = mark;
    else if (mark === quote) quote = '';
  }
  return quote;
}

/** Marks what was typed in a console block, so that the page can dim what was printed. */
export function consoleLines(code: string): { typed: boolean; prompt: string; line: string }[] {
  const prompt = /^# /.test(code) ? '# ' : '$ ';
  let open = false;
  /** The line that ends a here-document or a function, while inside one. Its lines are input too. */
  let until = '';
  /** The quote left open, which may hold a here-document: `sh -c 'cat <<E`, and its last line is then `E'`. */
  let quote = '';
  let ambiguous = false;
  const lines = code.split('\n').map((line) => {
    const starts = !until && !quote && line.startsWith(prompt);
    if (until) {
      const rest = line.replace(/^(\t+| {2})/, '');
      if (rest === until) until = '';
      else if (quote && rest.startsWith(until + quote)) until = quote = '';
      return { typed: true, prompt: '', line };
    }
    if (quote) {
      quote = openQuote(quote + line);
      return { typed: true, prompt: '', line };
    }
    const typed = starts || open;
    if (typed) {
      open = line.endsWith('\\');
      const here = /(?<!<)<<-?\s*(["']?)(\w+)\1/.exec(line);
      until = here?.[2] ?? (line.endsWith('() {') ? '}' : '');
      quote = openQuote(here ? line.slice(0, here.index) : line);
      // In echo "<<END" the quote closes on this line. A quoted guest script
      // with a real heredoc leaves the quote open until the body ends.
      if (here && quote && line.slice(here.index + here[0].length).includes(quote)) ambiguous = true;
    }
    return { typed, prompt: starts ? prompt : '', line: starts ? line.slice(2) : line };
  });
  // An unfinished construct may have swallowed output or another prompt.
  return ambiguous || until || quote || open ? [] : lines;
}

/**
 * Fumadocs' own two themes. Where one of their colours is too faint on the ground of a code block to meet WCAG AA,
 * the next darker or lighter step of the same GitHub colour stands in. test/colors.test.mjs measures every one.
 */
export const CODE_THEMES = { light: 'github-light', dark: 'github-dark' };
export const CODE_COLORS: Record<string, Record<string, string>> = {
  'github-light': { '#6a737d': '#586069', '#d73a49': '#b31d28', '#e36209': '#a04100', '#22863a': '#176f2c' },
  'github-dark': { '#6a737d': '#959da5' },
};
const highlight = unified().use(rehypeCode, { themes: CODE_THEMES, colorReplacements: CODE_COLORS });

/** A console block: each line that was typed is marked, so that Copy takes the commands and the page dims the output. */
function consoleBlock(code: string): Element {
  const lines = consoleLines(code);
  // Unknown prompts would copy output. Mixed shell prompts would silently drop commands.
  const mixed = lines.some(({ typed, line }) => !typed && /^[$#] /.test(line));
  if (mixed || !lines.some((line) => line.typed)) return h('transcript', {}, h('code', {}, text(code)));
  const children = lines.flatMap(({ typed, prompt, line }, index): ElementContent[] => {
    const parts = typed ? [h('span', { className: ['prompt'] }, text(prompt)), h('span', { className: ['typed'] }, text(line))] : [text(line)];
    return [h('span', { className: ['line'] }, ...parts), ...(index === lines.length - 1 ? [] : [text('\n')])];
  });
  return h('console-block', {}, h('code', {}, ...children));
}

/** The kinds of note GitHub draws, as the kinds of callout the site has. */
const NOTES: Record<string, string> = { note: 'info', tip: 'idea', important: 'info', warning: 'warning', caution: 'error' };

/** A quote that opens with `[!WARNING]`, or with a bold **Note:** or **Warning:**, is a callout of that kind. */
function callout(quote: Element) {
  const first = quote.children.find((child): child is Element => child.type === 'element');
  const start = first?.tagName === 'p' ? first.children[0] : undefined;
  if (!first || !start) return;
  const become = (type: string) => Object.assign(quote, { tagName: 'callout', properties: { type } });
  if (start.type === 'text') {
    const mark = /^\[!(\w+)\]\s*/.exec(start.value);
    const type = mark && NOTES[mark[1].toLowerCase()];
    if (!type) return;
    start.value = start.value.slice(mark[0].length);
    if (!toString(first).trim()) quote.children = quote.children.filter((child) => child !== first);
    return void become(type);
  }
  const type = start.type === 'element' && start.tagName === 'strong' && NOTES[toString(start).replace(/[:.]$/, '').toLowerCase()];
  if (type) become(type);
}

/** Badges are images from other hosts. The site asks no other host for anything, so they go. */
function dropRemoteImages(tree: Root) {
  const remote = (node: ElementContent): boolean =>
    node.type === 'element' &&
    ((node.tagName === 'img' && /^https?:/.test(String(node.properties.src))) ||
      (node.tagName === 'a' && node.children.length > 0 && node.children.every(remote)));
  visit(tree, 'element', (node) => {
    node.children = node.children.filter((child) => !remote(child));
  });
  tree.children = tree.children.filter(
    (node) => !(node.type === 'element' && node.tagName === 'p' && toString(node).trim() === '' && !node.children.some((c) => c.type === 'element')),
  );
}

function passagesOf(tree: Root): Passage[] {
  const passages: Passage[] = [{ text: '' }];
  const add = (node: Root | Element) => {
    for (const child of node.children) {
      if (child.type !== 'element') continue;
      if (/^h[1-6]$/.test(child.tagName)) passages.push({ heading: String(child.properties.id), text: '' });
      else if (child.tagName === 'details') add(child);
      else if (child.tagName === 'table') {
        visit(child, 'element', (row) => {
          if (row.tagName !== 'tr') return;
          const cells = row.children.filter((cell) => cell.type === 'element').map((cell) => toString(cell));
          passages.push({ heading: passages[passages.length - 1].heading, text: cells.filter(Boolean).join(' · ') });
        });
      } else passages.push({ heading: passages[passages.length - 1].heading, text: toString(child) });
    }
  };
  add(tree);
  return passages
    .map((passage) => ({ ...passage, text: passage.text.replace(/\s+/g, ' ').trim() }))
    .filter((passage) => passage.text);
}

/**
 * The map's tables become cards, one for each page, which a phone can show.
 * A page the map does not list yet joins its section, so a new chapter can appear in the tutorial index.
 */
function cards(tree: Root, library: Library, base: string) {
  const listed = new Set<string>();
  const last = new Map<string, Element>();
  const card = (doc: Doc | undefined, href: string | undefined, title: string, note: ElementContent[]) =>
    h('card', { href, title }, ...note, ...(doc?.minutes ? [h('span', { className: ['minutes'] }, text(`${doc.minutes} min`))] : []));

  visit(tree, 'element', (node, index, parent) => {
    if (node.tagName !== 'table' || !parent || index === undefined) return;
    const list = h('cards', {});
    visit(node, 'element', (tr) => {
      const cells = tr.children.filter((cell): cell is Element => cell.type === 'element' && cell.tagName === 'td');
      if (tr.tagName !== 'tr' || cells.length < 2) return;
      let href: string | undefined;
      visit(cells[0], 'element', (link) => {
        if (link.tagName === 'a') href = String(link.properties.href);
      });
      const doc = library.docs.find((d) => `${base}${d.url}` === href);
      if (doc) {
        listed.add(doc.file);
        last.set(doc.section, list);
      }
      const note = cells.slice(1).flatMap((cell, at) => (at === 0 ? cell.children : [h('span', { className: ['needs'] }, ...cell.children)]));
      list.children.push(card(doc, href, toString(cells[0]), note));
    });
    parent.children[index] = list;
    return SKIP;
  });
  for (const doc of library.docs) {
    if (doc.file === MAP || doc.file === TUTORIAL || listed.has(doc.file)) continue;
    last.get(doc.section)?.children.push(card(doc, `${base}${doc.url}`, doc.label, [text(firstSentence(doc.text))]));
  }
}

/** Keep the original numbered anchors. Steps supplies the visible numbers. */
function setupSteps(tree: Root) {
  const nodes = tree.children.filter((n): n is Element => n.type === 'element');
  // Leave introductory sections outside Steps. Start at any number so a bad first step still fails validation.
  const first = nodes.findIndex((n) => n.tagName === 'h2' && /^\d+[.)]/.test(toString(n)));
  if (first < 0) return;
  const steps = h('steps', {});
  let step: Element | undefined;
  for (let i = first; i < nodes.length; i++) {
    const node = nodes[i];
    if (node.tagName === 'h2') {
      const title = node.children[0];
      if (title?.type !== 'text' || !title.value.startsWith(`${steps.children.length + 1}. `)) return;
      step = h('step', {}, node);
      steps.children.push(step);
      continue;
    }
    // Consecutive "On <distribution>:" paragraphs and shell samples are alternatives.
    const labels: string[] = [];
    const tabs = h('tabs', {});
    while (nodes[i]?.tagName === 'p' && nodes[i + 1]?.tagName === 'pre') {
      const label = /^On ((?:Ubuntu|Debian|Rocky Linux) [^,:]+(?:, or [^,:]+)*).*:$/.exec(toString(nodes[i]))?.[1];
      if (!label) break;
      labels.push(label);
      tabs.children.push(h('tab', { value: label }, nodes[i], nodes[i + 1]));
      i += 2;
    }
    if (labels.length) {
      tabs.properties.labels = labels.join('|');
      step?.children.push(...(labels.length === 1 ? [node, nodes[i - 1]] : [tabs]));
      i--;
    } else step?.children.push(node);
  }
  for (const node of nodes.slice(first)) {
    const title = node.children[0];
    if (node.tagName === 'h2' && title.type === 'text') title.value = title.value.replace(/^\d+\. /, '');
  }
  tree.children = [...nodes.slice(0, first), steps];
}

export async function render(library: Library, file: string, base = ''): Promise<Rendered> {
  const doc = library.byFile.get(file);
  if (!doc) throw new Error(`${file} is not a page`);

  const markdown = unified().use(remarkParse).use(remarkGfm).parse(doc.text) as MdRoot;
  visit(markdown, 'html', (node) => {
    for (const [, tag] of node.value.matchAll(/<\/?([a-zA-Z][\w-]*)/g)) {
      if (!RAW.has(tag.toLowerCase())) {
        throw new Error(`${file}:${node.position?.start.line}: <${tag}> is read as HTML and vanishes; put it in backticks`);
      }
    }
  });

  const processor = unified().use(remarkRehype, { allowDangerousHtml: true }).use(rehypeRaw);
  const tree = (await processor.run(markdown)) as Root;
  dropRemoteImages(tree);

  const slugger = new GithubSlugger();
  const headings: Heading[] = [];
  visit(tree, 'element', (node) => {
    const level = /^h([1-6])$/.exec(node.tagName);
    if (level) {
      const id = slugger.slug(toString(node));
      node.properties.id = id;
      const depth = Number(level[1]);
      if (depth > 1) headings.push({ id, depth, text: toString(node), html: toHtml(withoutLinks(node.children)) });
    }
    if (node.tagName === 'a' && node.properties.href !== undefined) {
      const { href, internal } = resolveLink(library, file, String(node.properties.href), base);
      node.properties.href = href;
      if (!internal) node.properties.rel = ['noreferrer'];
      if (isPrivate(href)) Object.assign(node.properties, { className: ['source'], title: PRIVATE_NOTE });
    }
    if (node.tagName === 'img') throw new Error(`${file}: the site cannot show an image of the repository yet: ${node.properties.src}`);
  });
  tree.children = tree.children.filter((node) => !(node.type === 'element' && node.tagName === 'h1'));
  const passages = passagesOf(tree);
  if (file === 'SETUP.md') setupSteps(tree);
  if (file === MAP || file === TUTORIAL) cards(tree, library, base);

  visit(tree, 'element', (node, index, parent) => {
    if (!parent || index === undefined) return;
    if ((node.tagName === 'card' || node.tagName === 'a') && isPrivate(String(node.properties.href))) {
      const card = node.tagName === 'card';
      node.properties.className = ['source'];
      node.children.push(h('span', { className: [card ? 'block mt-1 font-medium' : 'sr-only'] }, text(' Private repository')));
    }
    // Fumadocs makes a heading a link to itself, and a link cannot hold another.
    if (/^h[2-6]$/.test(node.tagName)) node.children = withoutLinks(node.children);
    if (node.tagName === 'blockquote') callout(node);
    if (node.tagName === 'details') {
      const summary = node.children.find((child): child is Element => child.type === 'element' && child.tagName === 'summary');
      if (summary) Object.assign(node, { tagName: 'fold', properties: { title: toString(summary).trim() }, children: node.children.filter((child) => child !== summary) });
    }
    if (node.tagName === 'pre') {
      const inner = node.children[0] as Element;
      const language = String((inner.properties.className as string[] | undefined)?.[0] ?? '').replace('language-', '');
      const code = toString(inner).replace(/\n$/, '');
      if (language === 'mermaid') parent.children[index] = h('diagram', { chart: code });
      else if (language === 'console') parent.children[index] = consoleBlock(code);
      return SKIP;
    }
  });
  await highlight.run(tree);
  return { tree, html: toHtml(tree), toc: headings.filter(({ depth }) => depth <= 3), headings, passages };
}

function withoutLinks(children: ElementContent[]): ElementContent[] {
  return children.flatMap((child) => (child.type === 'element' && child.tagName === 'a' ? withoutLinks(child.children) : [child]));
}
