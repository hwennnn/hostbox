import path from 'node:path';
import type * as PageTree from 'fumadocs-core/page-tree';
import { createElement } from 'react';
import { ReadMark } from '@/components/progress';
import { MAP, readLibrary, SECTIONS, type Library } from './docs.ts';
import { render, type Rendered } from './render.ts';

const root = path.resolve(process.cwd(), '..');
const built = process.env.NODE_ENV === 'production';
let kept: Library | undefined;

/** A build reads the files once. The dev server reads them on every request, so an edit shows on reload. */
export function library(): Library {
  if (!built || !kept) kept = readLibrary(root);
  return kept;
}

const rendered = new Map<string, Promise<Rendered>>();
/** Next adds the configured base path to Fumadocs links and cards. */
export function renderDoc(file: string): Promise<Rendered> {
  if (!built) return render(library(), file);
  let page = rendered.get(file);
  if (!page) rendered.set(file, (page = render(library(), file)));
  return page;
}

/** Fumadocs finds the page you are on by an address with no slash at its end. A link gets the slash back. */
export const treeUrl = (url: string) => url.replace(/(.)\/$/, '$1');

export function pageTree(): PageTree.Root {
  const { docs } = library();
  const children: PageTree.Node[] = [];
  for (const [section, name] of SECTIONS) {
    const pages = docs.filter((doc) => doc.section === section && doc.file !== MAP);
    if (pages.length === 0) continue;
    children.push({
      type: 'folder',
      name,
      defaultOpen: section === 'start',
      children: pages.map((doc) => ({
        type: 'page',
        name: doc.label,
        url: treeUrl(doc.url),
        icon: doc.chapter !== undefined ? createElement(ReadMark, { url: doc.url }) : undefined,
      })),
    });
  }
  return { name: 'hostbox', children };
}
