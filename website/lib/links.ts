// Turns a link in a Markdown file into a link on the site or to the repository, or refuses it.
import fs from 'node:fs';
import path from 'node:path';
import GithubSlugger from 'github-slugger';
import remarkGfm from 'remark-gfm';
import remarkParse from 'remark-parse';
import { unified } from 'unified';
import { SKIP, visit } from 'unist-util-visit';
import type { Library } from './docs.ts';
import { repoRef, repoUrl } from './site.mjs';

export class BrokenLink extends Error {}

const anchorCache = new Map<string, Set<string>>();

/** The anchors GitHub gives a Markdown file: one for each heading, numbered when repeated. */
export function anchorsOf(text: string): Set<string> {
  const known = anchorCache.get(text);
  if (known) return known;
  const slugger = new GithubSlugger();
  const anchors = new Set<string>();
  visit(unified().use(remarkParse).use(remarkGfm).parse(text), 'heading', (node) => {
    let words = '';
    visit(node, (child) => {
      if (child.type === 'text' || child.type === 'inlineCode') words += child.value;
    });
    anchors.add(slugger.slug(words));
  });
  anchorCache.set(text, anchors);
  return anchors;
}

export interface Target {
  href: string;
  /** Set for a page of this site. */
  internal: boolean;
}

export function resolveLink(library: Library, from: string, link: string, base = ''): Target {
  if (/^[a-z][a-z0-9+.-]*:/i.test(link)) return { href: link, internal: false };
  if (link.startsWith('/')) throw new BrokenLink(`${from}: "${link}" is absolute; write it relative to the file`);

  const [target, anchor] = link.split('#', 2) as [string, string | undefined];
  const file = target ? path.posix.normalize(path.posix.join(path.posix.dirname(from), decodeURI(target))) : from;
  const full = path.join(library.root, file);
  if (file.startsWith('..') || !fs.existsSync(full)) throw new BrokenLink(`${from}: "${link}" is not in the repository`);
  const hash = anchor ? `#${anchor}` : '';
  const doc = library.byFile.get(file);

  if (anchor && file.endsWith('.md')) {
    const anchors = anchorsOf(doc?.text ?? fs.readFileSync(full, 'utf8'));
    if (!anchors.has(decodeURIComponent(anchor))) throw new BrokenLink(`${from}: "${link}" names no heading of ${file}`);
  }
  if (doc) return { href: target ? `${base}${doc.url}${hash}` : hash, internal: true };
  const kind = fs.statSync(full).isDirectory() ? 'tree' : 'blob';
  return { href: `${repoUrl}/${kind}/${repoRef}/${encodeURI(file.replace(/\/$/, ''))}${hash}`, internal: false };
}

/** Edit only parsed destinations in the filtered source. Examples and code fences stay verbatim. */
export function standalone(library: Library, doc: Library['docs'][number], base: string) {
  const tree = unified().use(remarkParse).use(remarkGfm).parse(doc.text);
  const edits: [number, number, string][] = [];
  visit(tree, (node) => {
    if (!node.position) return;
    const start = node.position.start.offset!;
    const end = node.position.end.offset!;
    if (node.type === 'image' || node.type === 'imageReference' ||
        (node.type === 'link' && node.children.every((c) => c.type === 'image' || c.type === 'imageReference'))) {
      edits.push([start, end, '']);
      return SKIP;
    }
    if (node.type !== 'link' && node.type !== 'definition') return;
    if (/^[a-z][a-z0-9+.-]*:/i.test(node.url)) return;
    const target = resolveLink(library, doc.file, node.url, base);
    const raw = doc.text.slice(start, end);
    const afterLabel = node.type === 'definition' ? raw.indexOf(']:') + 2 : (node.children.at(-1)?.position?.end.offset ?? start) - start;
    const at = raw.indexOf(node.url, afterLabel);
    if (!node.url || at < 0) throw new Error(`Cannot rewrite link in ${doc.file} at line ${node.position.start.line}`);
    const href = target.href.startsWith('#') ? base + doc.url + target.href : target.href;
    edits.push([start + at, start + at + node.url.length, href]);
  });
  let result = doc.text;
  for (const [start, end, value] of edits.reverse()) result = result.slice(0, start) + value + result.slice(end);
  return result;
}
