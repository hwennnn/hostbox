// Finds the pages: every Markdown file in docs/, with README.md and SETUP.md.
import fs from 'node:fs';
import path from 'node:path';

export type Section = 'start' | 'guide' | 'beyond' | 'how-to' | 'reference' | 'measurements' | 'more';

export interface Doc {
  /** Path from the root of the repository. */
  file: string;
  /** Path on the site, with no base path: "/" or "/guide/01-one-machines-life/". */
  url: string;
  title: string;
  /** What the sidebar calls it: the map's name for it, or its title. */
  label: string;
  section: Section;
  /** What the map says the page is for, in one line under its title. */
  about?: string;
  /** The number of a chapter of the guide. */
  chapter?: number;
  /** Minutes to read, when the page's first lines say so. */
  minutes?: number;
  text: string;
}

export interface Library {
  root: string;
  /** The map first, and then every page in reading order. */
  docs: Doc[];
  byFile: Map<string, Doc>;
}

export const MAP = 'docs/README.md';
export const TUTORIAL = 'docs/tutorial.md';
export const SECTIONS: [Section, string][] = [
  ['start', 'Hostbox manual'],
  ['how-to', 'Operations and development'],
  ['reference', 'Reference'],
  ['measurements', 'Measurements'],
  ['guide', 'Systems tutorial'],
  ['beyond', 'Beyond one host'],
  ['more', 'More'],
];
const START = new Map([
  ['docs/quickstart.md', 'Quickstart'],
  ['SETUP.md', 'Install and connect'],
  ['docs/machines.md', 'Run commands and keep files'],
  ['docs/clients.md', 'Python and TypeScript'],
  ['README.md', 'Project overview'],
]);

export function urlOf(file: string): string {
  const name = file
    .replace(/^docs\//, '')
    .replace(/\.md$/, '')
    .toLowerCase();
  if (file === MAP) return '/';
  return `/${file.startsWith('docs/') ? name.replace(/\/readme$/, '') : name}/`;
}

function chapterOf(file: string): number | undefined {
  const number = /^docs\/guide\/(\d+)-/.exec(file);
  return number ? Number(number[1]) : undefined;
}

function sectionOf(file: string): Section {
  if (file === TUTORIAL) return 'guide';
  if (START.has(file)) return 'start';
  if (file.startsWith('docs/how-to/')) return 'how-to';
  // What is in the guide's folder and is no chapter, like the glossary, is there to look things up in.
  if (file.startsWith('docs/guide/')) return chapterOf(file) === undefined ? 'reference' : 'guide';
  if (file.startsWith('docs/spec/') || file.startsWith('docs/reference/')) return 'reference';
  if (file.startsWith('docs/perf/') || file.startsWith('docs/slo')) return 'measurements';
  return 'more';
}

export function plain(markdown: string): string {
  return markdown.replace(/\[([^\]]*)\]\([^)]*\)/g, '$1').replace(/[`*]/g, '');
}

export function firstSentence(text: string): string {
  return plain(/^(?!#|\s*$|\[!)(.+?[.!?])(?=\s|$)/m.exec(text)?.[1] ?? '');
}

function markdownFiles(folder: string): string[] {
  return fs
    .readdirSync(folder, { withFileTypes: true })
    .flatMap((entry) => {
      const full = path.join(folder, entry.name);
      if (entry.isDirectory()) return markdownFiles(full);
      return entry.name.endsWith('.md') ? [full] : [];
    })
    .sort();
}

interface Mapped {
  label: string;
  about?: string;
}

/** Each page the map links to, in its order, with the name and the line its table gives it. */
function readMap(text: string): { pages: Map<string, Mapped>; beyond: number } {
  const pages = new Map<string, Mapped>();
  let beyond = Infinity;
  let inside = false;
  for (const line of text.split('\n')) {
    if (/^#{1,3} /.test(line)) inside = line.startsWith('### ');
    const row = /^\| \[[^\]]+\]\([^)]+\) \| ([^|]+) \|/.exec(line);
    for (const [, label, target] of line.matchAll(/\[([^\]]+)\]\(([^)#\s]+\.md)\)/g)) {
      const file = path.posix.normalize(path.posix.join('docs', target));
      const before = pages.get(file);
      // The last row that names a page is the one in its own section.
      pages.set(file, { label: before?.label ?? plain(label), about: row ? plain(row[1]) : before?.about });
      if (row && inside) beyond = Math.min(beyond, chapterOf(file) ?? Infinity);
    }
  }
  return { pages, beyond };
}

const HIDE = '<!-- site: not published -->';
const SHOW = '<!-- site: published again -->';
export const NOT_PUBLISHED = '*This part is not published.*';

/**
 * The text without what stands between a HIDE and a SHOW line, and one line in its place. Every reader of a page's text
 * gets it from here: the page, the search, the links, and the scan. Line numbers stay those of the file.
 */
export function published(file: string, text: string): string {
  let fence = '';
  let hiddenFrom = 0;
  const lines = text.split('\n').map((line, index) => {
    // The site already has a mark. Keep the repository-relative icon out of every export.
    if (file === 'README.md' && index === 0 && line === '<img src="website/app/icon.svg" width="72" height="72" alt="">') return '';
    const fail = (why: string) => new Error(`${file}:${index + 1}: ${why}`);
    const mark = /^ {0,3}(`{3,}|~{3,})(.*)$/.exec(line);
    if (mark && !fence) fence = mark[1];
    else if (mark && mark[1].startsWith(fence) && !mark[2].trim()) fence = '';
    if (!fence && /<!--\s*site:/i.test(line)) {
      if (line === HIDE) {
        if (hiddenFrom) throw fail(`a part that is not published is open since line ${hiddenFrom}`);
        hiddenFrom = index + 1;
        return NOT_PUBLISHED;
      }
      if (line !== SHOW) throw fail(`write ${HIDE} or ${SHOW}, alone on its line`);
      if (!hiddenFrom) throw fail(`${SHOW} ends nothing`);
      hiddenFrom = 0;
      return '';
    }
    return hiddenFrom ? '' : line;
  });
  if (hiddenFrom) throw new Error(`${file}:${hiddenFrom}: ${HIDE} has no ${SHOW} after it`);
  return lines.join('\n');
}

export function readLibrary(root: string): Library {
  const files = [
    ...markdownFiles(path.join(root, 'docs')).map((f) => path.relative(root, f).split(path.sep).join('/')),
    'README.md',
    'SETUP.md',
  ];
  const read = (file: string) => published(file, fs.readFileSync(path.join(root, file), 'utf8'));
  // Both indexes live in docs/, so the same relative link rules apply.
  const { pages, beyond } = readMap([MAP, TUTORIAL].filter(file => files.includes(file)).map(read).join('\n'));
  const order = [...pages.keys()];
  const sections = SECTIONS.map(([id]) => id);

  const docs = files.map((file): Doc => {
    const text = read(file);
    const heading = /^# (.+)$/m.exec(text);
    if (!heading) throw new Error(`${file} has no "# " title`);
    const title = plain(heading[1]).trim();
    const chapter = chapterOf(file);
    const section = chapter !== undefined && chapter >= beyond ? 'beyond' : sectionOf(file);
    const minutes = /\babout (\d+) minutes\b/.exec(text.slice(0, 1200));
    return {
      file,
      url: urlOf(file),
      title,
      // A chapter is known by its number and title, which the map can shorten and a new one may not be in.
      label: START.get(file) ?? (file.startsWith('docs/guide/') ? title : (pages.get(file)?.label ?? title)),
      // The front page says what hostbox is, as the README does.
      about: file === MAP ? firstSentence(read('README.md')) : pages.get(file)?.about,
      chapter,
      section,
      minutes: chapter !== undefined && minutes ? Number(minutes[1]) : undefined,
      text,
    };
  });

  const rank = (doc: Doc) => (order.includes(doc.file) ? order.indexOf(doc.file) : order.length);
  docs.sort((a, b) => {
    if (a.file === MAP || b.file === MAP) return a.file === MAP ? -1 : 1;
    if (a.section !== b.section) return sections.indexOf(a.section) - sections.indexOf(b.section);
    if (a.file === TUTORIAL || b.file === TUTORIAL) return a.file === TUTORIAL ? -1 : 1;
    if (a.section === 'start') return [...START.keys()].indexOf(a.file) - [...START.keys()].indexOf(b.file);
    const byName = a.file.localeCompare(b.file, 'en', { numeric: true });
    return a.chapter !== undefined ? byName : rank(a) - rank(b) || byName;
  });

  const byUrl = new Map<string, string>();
  for (const doc of docs) {
    const other = byUrl.get(doc.url);
    if (other) throw new Error(`${doc.file} and ${other} would both be ${doc.url}`);
    byUrl.set(doc.url, doc.file);
  }
  return { root, docs, byFile: new Map(docs.map((doc) => [doc.file, doc])) };
}
