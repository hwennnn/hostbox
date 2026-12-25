// Reads the built site as a browser would, and fails on a link to nowhere, a request to another host,
// or a page that a search engine may index.
import fs from 'node:fs';
import { verifyNotices } from '../lib/notices.mjs';
import path from 'node:path';
import remarkGfm from 'remark-gfm';
import remarkParse from 'remark-parse';
import { unified } from 'unified';
import { visit } from 'unist-util-visit';
import { repoIsPrivate, repoUrl, basePath } from '../lib/site.mjs';

const out = path.resolve(process.argv[2] ?? path.join(import.meta.dirname, '../out'));
const base = basePath();
const problems = [];

const files = fs.readdirSync(out, { recursive: true }).map(String);
const pages = files.filter((file) => file.endsWith('.html'));
const read = (file) => fs.readFileSync(path.join(out, file), 'utf8');
verifyNotices(fs.readFileSync(path.join(out, 'notices.txt')), read('index.html'), base);
const idsOf = new Map();
const ids = (file) => {
  if (!idsOf.has(file)) idsOf.set(file, new Set([...read(file).matchAll(/\sid="([^"]+)"/g)].map((m) => m[1])));
  return idsOf.get(file);
};
/** The file a static host answers with, or undefined. */
const served = (pathname) => {
  const file = decodeURIComponent(pathname.slice(base.length)).replace(/^\//, '');
  const found = !file || file.endsWith('/') ? path.join(file, 'index.html') : file;
  return fs.existsSync(path.join(out, found)) && fs.statSync(path.join(out, found)).isFile() ? found : undefined;
};

function checkVisibility(file, text) {
  if (!repoIsPrivate && /private (?:hostbox )?(?:repository|source|checkout)|source repository, which is private/i.test(text)) {
    problems.push(`${file}: public source marked private`);
  }
}

for (const page of pages) {
  const html = read(page).replace(/<script\b[^>]*>[\s\S]*?<\/script>/g, (script) => script.slice(0, script.indexOf('>') + 1));
  for (const rel of ['icon', 'apple-touch-icon']) if (!html.includes(`<link rel="${rel}"`)) problems.push(`${page}: no ${rel}`);
  if (!/<meta name="robots" content="[^"]*noindex/.test(html)) problems.push(`${page}: no noindex`);
  const here = new URL(`${base}/${page.replace(/index\.html$/, '')}`, 'http://site.invalid');

  checkVisibility(page, html);
  if (page === 'index.html' && !repoIsPrivate && !html.includes(`href="${repoUrl}"`)) {
    problems.push('Home page has no link to the GitHub repository');
  }
  for (const [, attrs, body] of html.matchAll(/<a\b([^>]*)>([\s\S]*?)<\/a>/g)) {
    if (repoIsPrivate && attrs.includes(`href="${repoUrl}/`) &&
        (!/class="[^"]*\bsource\b/.test(attrs) || !body.includes('Private repository'))) {
      problems.push(`${page}: missing private source label`);
    }
  }
  if (html.includes('Copy Markdown') && !html.includes(`href="${base}/md/${page.replace(/\/index\.html$/, '.md')}"`)) {
    problems.push(`${page}: missing local Markdown action`);
  }
  for (const [figure] of html.matchAll(/<figure class="diagram[^>]*>[\s\S]*?<\/figure>/g)) {
    if (!figure.includes('Diagram source') || !figure.includes('<pre')) problems.push(`${page}: missing diagram source`);
  }

  for (const [, tag, attributes] of html.matchAll(/<([a-z]+)\b([^>]*)>/g)) {
    const link = /\s(?:href|src)="([^"]*)"/.exec(attributes)?.[1].replaceAll('&amp;', '&');
    if (link === undefined || /^(data|mailto):/.test(link) || /\srel="preconnect"/.test(attributes)) continue;
    const url = new URL(link, here);
    if (url.origin !== here.origin) {
      if (tag !== 'a') problems.push(`${page}: <${tag}> asks another host: ${link}`);
      continue;
    }
    const file = url.pathname.startsWith(`${base}/`) ? served(url.pathname) : undefined;
    if (!file) problems.push(`${page}: ${link} is not in the site`);
    else if (url.hash && file.endsWith('.html') && !ids(file).has(decodeURIComponent(url.hash.slice(1)))) {
      problems.push(`${page}: ${link} names no heading`);
    }
  }
}
const parser = unified().use(remarkParse).use(remarkGfm);
for (const file of files.filter((name) => name.startsWith('md/') && name.endsWith('.md'))) {
  const markdown = read(file);
  checkVisibility(file, markdown);
  visit(parser.parse(markdown), (node) => {
    if (node.type === 'image' || node.type === 'imageReference') problems.push(`${file}: embedded image`);
    if (node.type !== 'link' && node.type !== 'definition') return;
    if (/^[a-z][a-z0-9+.-]*:/i.test(node.url)) return;
    const url = new URL(node.url, `http://site.invalid${base}/${file}`);
    const target = url.pathname.startsWith(`${base}/`) && served(url.pathname);
    if (!target || !target.endsWith('.html') || (url.hash && !ids(target).has(decodeURIComponent(url.hash.slice(1))))) {
      problems.push(`${file}: unresolved Markdown destination ${node.url}`);
    }
  });
}

for (const file of files.filter((file) => file.endsWith('.css'))) {
  for (const [, url] of read(file).matchAll(/url\(["']?(https?:[^)"']+)/g)) problems.push(`${file}: asks another host: ${url}`);
}

if (pages.length < 5) problems.push(`only ${pages.length} pages were built`);
if (problems.length > 0) {
  console.error(`The site is broken in ${problems.length} places:\n${[...new Set(problems)].slice(0, 50).join('\n')}`);
  process.exit(1);
}
const bytes = files.reduce((sum, file) => sum + fs.statSync(path.join(out, file)).size, 0);
console.log(`checked ${pages.length} pages under "${base}/": every link lands, no other host, noindex. ${(bytes / 1e6).toFixed(1)} MB`);
