import assert from 'node:assert/strict';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { test } from 'node:test';
import { readLibrary, urlOf } from '../lib/docs.ts';
import { resolveLink } from '../lib/links.ts';
import { consoleLines, render } from '../lib/render.ts';
import { find } from '../lib/search.ts';
import { basePath, repoUrl } from '../lib/site.mjs';

/** A small repository of its own, so that no test depends on what the real pages say today. */
function repository(extra = {}) {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'hostbox-site-'));
  const files = {
    'README.md': '# hostbox\n\n[![CI](https://badges.example/ci.svg)](https://ci.example)\n\nHello.\n',
    'SETUP.md': '# Set up\n',
    'hostbox/main.py': 'print(1)\n',
    'docs/README.md': '# The map\n\n| Chapter | What |\n|---|---|\n| [1. First](guide/01-first.md) | It |\n\n| Page | Job |\n|---|---|\n| [Setup](../SETUP.md) | Install |\n',
    'docs/guide/01-first.md': '# 1. First\n\nIt takes about 12 minutes.\n\n## Try `it`\n\nSee [the code](../../hostbox/main.py).\n',
    'docs/guide/02-second.md': '# 2. Second\n\nThis chapter is new. More.\n\n## Again\n\n## Again\n\n[back](01-first.md#try-it)\n',
    'docs/guide/10-tenth.md': '# 10. Tenth\n\nLast.\n',
    ...extra,
  };
  for (const [name, text] of Object.entries(files)) {
    fs.mkdirSync(path.dirname(path.join(root, name)), { recursive: true });
    fs.writeFileSync(path.join(root, name), text);
  }
  return root;
}

test('the map precedes setup and the overview, then chapters in numeric order', () => {
  const { docs } = readLibrary(repository());
  assert.deepEqual(docs.map((doc) => doc.url), ['/', '/setup/', '/readme/', '/guide/01-first/', '/guide/02-second/', '/guide/10-tenth/']);
  assert.equal(docs[3].minutes, 12);
});

test('the map says what a page is for, and which chapters go beyond one host', () => {
  const { docs } = readLibrary(repository({
    'docs/README.md': '# The map\n\n## Start\n\n| Read | To |\n|---|---|\n| [Chapter 1](guide/01-first.md) | Begin |\n\n## The guide\n\n| Chapter | What |\n|---|---|\n| [1. First](guide/01-first.md) | Say `it` |\n\n### Beyond one host\n\n| Chapter | What | Needs |\n|---|---|---|\n| [2. Second](guide/02-second.md) | Go on | A lab |\n',
    'docs/guide/glossary.md': '# Glossary\n\nWords.\n',
  }));
  const of = (file) => docs.find((doc) => doc.file === file);
  assert.deepEqual([of('docs/guide/01-first.md').section, of('docs/guide/01-first.md').about], ['guide', 'Say it']);
  assert.deepEqual([of('docs/guide/02-second.md').section, of('docs/guide/02-second.md').about], ['beyond', 'Go on']);
  assert.equal(of('docs/guide/10-tenth.md').section, 'beyond', 'a new chapter the map does not list yet');
  assert.deepEqual([of('docs/guide/glossary.md').section, of('docs/guide/glossary.md').chapter], ['reference', undefined]);
  assert.equal(docs[0].about, 'Hello.');
});

test('a folder README is the page of its folder', () => {
  assert.equal(urlOf('docs/perf/first-task/README.md'), '/perf/first-task/');
  assert.equal(urlOf('docs/slo.md'), '/slo/');
});

test('the front page is a card for each page, with a chapter the map does not list yet', async () => {
  const library = readLibrary(repository());
  const { html } = await render(library, 'docs/README.md', '/hostbox');
  assert.match(html, /<card href="\/hostbox\/guide\/01-first\/" title="1\. First">It<span class="minutes">12 min<\/span><\/card>/);
  assert.match(html, /<card href="\/hostbox\/guide\/02-second\/" title="2\. Second">This chapter is new\.<\/card>/);
});

test('links go to the site, to the repository, or nowhere at all', () => {
  const library = readLibrary(repository());
  const from = 'docs/guide/02-second.md';
  assert.equal(resolveLink(library, from, '01-first.md#try-it', '/hostbox').href, '/hostbox/guide/01-first/#try-it');
  assert.equal(resolveLink(library, from, '#again-1', '/hostbox').href, '#again-1');
  assert.equal(resolveLink(library, from, '../../hostbox/main.py').href, `${repoUrl}/blob/main/hostbox/main.py`);
  assert.equal(resolveLink(library, from, '../../hostbox/').href, `${repoUrl}/tree/main/hostbox`);
  for (const broken of ['gone.md', '01-first.md#gone', '#gone', '../../gone.py', '../../../outside', '/guide/']) {
    assert.throws(() => resolveLink(library, from, broken), { message: /02-second\.md: / }, broken);
  }
});

test('a page with a broken link does not render', async () => {
  const library = readLibrary(repository({ 'docs/guide/03-bad.md': '# 3. Bad\n\n[x](gone.md)\n' }));
  await assert.rejects(render(library, 'docs/guide/03-bad.md'), /"gone\.md" is not in the repository/);
});

test('public source links and external links open without a lock', async () => {
  const library = readLibrary(repository({ 'docs/guide/03-links.md': '# 3. Links\n\n[a](../../hostbox/main.py) [b](https://example.com/)\n' }));
  const { html } = await render(library, 'docs/guide/03-links.md');
  assert.ok(html.includes(`href="${repoUrl}/blob/main/hostbox/main.py"`));
  assert.match(html, /href="https:\/\/example\.com\/"/);
  assert.doesNotMatch(html, /class="source"|Private repository|which is private/);
});

test('the GitHub README icon stays out of the manual and downloadable text', async () => {
  const icon = '<img src="website/app/icon.svg" width="72" height="72" alt="">';
  const library = readLibrary(repository({ 'README.md': icon + '\n\n# hostbox\n\nHello.\n' }));
  const { html } = await render(library, 'README.md');
  assert.doesNotMatch(html, /<img/);
  assert.match(html, /Hello\./);
  assert.doesNotMatch(library.byFile.get('README.md').text, /icon\.svg/);
});

test('a badge from another host is left out', async () => {
  const { html } = await render(readLibrary(repository()), 'README.md');
  assert.doesNotMatch(html, /badges\.example|<img/);
});

test('a tag that GitHub would drop without a word stops the build', async () => {
  const library = readLibrary(repository({ 'docs/guide/03-tag.md': '# 3. Tag\n\nRun it as <user> now.\n' }));
  await assert.rejects(render(library, 'docs/guide/03-tag.md'), /03-tag\.md:3: <user>/);
});

test('a page is made of the parts Fumadocs draws', async () => {
  const text = ['# 3. Parts', '', '```console', '$ ls \\', '  -l', 'out', '```', '', '```sh', 'echo "hi" # say', '```', '', '```mermaid', 'graph TD; a-->b', '```', '',
    '> [!WARNING]', '> Careful.', '', '> **Note:** read this.', '', '> Only a quote.', '', '<details>', '<summary>Answers</summary>', '', 'One.', '', '</details>', '', '## See [it](01-first.md)', ''].join('\n');
  const { html } = await render(readLibrary(repository({ 'docs/guide/03-parts.md': text })), 'docs/guide/03-parts.md');
  assert.match(html, /<console-block><code><span class="line"><span class="prompt">\$ <\/span><span class="typed">ls \\<\/span><\/span>\n<span class="line"><span class="prompt"><\/span><span class="typed">  -l<\/span><\/span>\n<span class="line">out<\/span><\/code><\/console-block>/);
  assert.match(html, /<pre class="shiki shiki-themes github-light github-dark"[^]*?<code><span class="line">/);
  assert.match(html, /--shiki-light:#586069[^>]*> # say/, 'a faint colour of the theme is replaced');
  assert.match(html, /<diagram chart="graph TD; a-->b"><\/diagram>/);
  assert.match(html, /<callout type="warning">\s*<p>Careful\.<\/p>\s*<\/callout>/);
  assert.match(html, /<callout type="info">\s*<p><strong>Note:<\/strong> read this\.<\/p>\s*<\/callout>/);
  assert.match(html, /<blockquote>\s*<p>Only a quote\.<\/p>\s*<\/blockquote>/);
  assert.match(html, /<fold title="Answers">\s*<p>One\.<\/p>\s*<\/fold>/);
  assert.match(html, /<h2 id="see-it">See it<\/h2>/);
});

test('a console block knows what was typed from what was printed', () => {
  const typed = (code) => consoleLines(code).filter((line) => line.typed).map((line) => line.line);
  assert.deepEqual(typed('$ a \\\n  b\nout\n# not typed\n$ c'), ['a \\', '  b', 'c']);
  assert.deepEqual(typed('# mount x\n$ 5'), ['mount x']);
  assert.deepEqual(typed("$ cat > f <<'S'\nbegin;\n$ 5\nS\nout\n$ b"), ["cat > f <<'S'", 'begin;', '$ 5', 'S', 'b']);
  assert.deepEqual(typed('$ f() {\n  if x; then {\n    y\n  }; fi\n  }\n{"out": 1}\n$ f'), ['f() {', '  if x; then {', '    y', '  }; fi', '  }', 'f']);
  assert.deepEqual(typed('$ grep x <<< word\nout'), ['grep x <<< word']);
  for (const end of ["P'", "P' | cat", "P\n'"]) {
    const command = `run 'python3 - <<P\nprint("it")\n${end}`;
    assert.deepEqual(typed(`$ ${command}\nout\n$ b`), [...command.split('\n'), 'b']);
  }
  assert.deepEqual(typed(`$ echo 'a' "it's" <<P\nP'\nP\nout`), [`echo 'a' "it's" <<P`, "P'", 'P']);
  assert.deepEqual(typed('$ python -c "\nprint(1)\n$ 5\n"\nout\n$ b'), ['python -c "', 'print(1)', '$ 5', '"', 'b']);
});

test('search wants every word, finds names as written, and breaks ties in reading order', () => {
  const file = {
    pages: [
      { url: '/spec/', title: 'Runtime', section: 'Reference', headings: [['h', 'Holding']] },
      { url: '/guide/', title: '1. Life', section: 'Systems tutorial', headings: [] },
    ],
    passages: [[0, 0, 'The hostbox-keep container holds volumes.'], [1, -1, 'The hostbox-keep container holds secrets.'], [1, -1, 'Volumes.']],
  };
  assert.deepEqual(find(file, 'hostbox-keep').map((hit) => hit.url), ['/spec/', '/guide/']);
  assert.deepEqual(find(file, 'hostbox-keep volumes').map((hit) => hit.passages[0].url), ['/spec/#h']);
  assert.deepEqual(find(file, 'absent'), []);
});

test('the base path is one of two shapes', () => {
  assert.equal(basePath('/hostbox/'), '/hostbox');
  assert.equal(basePath(''), '');
  assert.throws(() => basePath('hostbox'), /DOCS_BASE_PATH/);
});

const HIDE = '<!-- site: not published -->';
const SHOW = '<!-- site: published again -->';
const page = (...lines) => ({ 'docs/guide/03-part.md': ['# 3. Part', '', ...lines, ''].join('\n') });

test('a part marked as not published is in no page, link, or search', async () => {
  const library = readLibrary(repository(page('Before.', '', HIDE, '', '## Secret plan', '', '```sh', 'plan --now', SHOW, '```', '', SHOW, '', '## After', '', 'Shown.')));
  const { html, toc, passages } = await render(library, 'docs/guide/03-part.md');
  for (const text of [html, JSON.stringify(toc), JSON.stringify(passages)]) assert.doesNotMatch(text, /plan|site:/i);
  assert.equal(html.match(/This part is not published\./g).length, 1);
  assert.match(html, /Before\.[^]*Shown\./);
  assert.throws(() => resolveLink(library, 'docs/guide/03-part.md', '#secret-plan'), /secret-plan/);
  assert.equal(library.byFile.get('docs/guide/03-part.md').text.split('\n').indexOf('## After'), 15);
});

test('a pair that is not whole stops the build, at its line', () => {
  for (const [lines, message] of [
    [[HIDE, 'x'], /03-part\.md:3: .* has no /],
    [[HIDE, HIDE, SHOW], /03-part\.md:4: .* open since line 3/],
    [['x', SHOW], /03-part\.md:4: .* ends nothing/],
    [['<!-- site: not publishd -->'], /03-part\.md:3: write /],
    [[`x ${HIDE}`, SHOW], /03-part\.md:3: write /],
  ]) assert.throws(() => readLibrary(repository(page(...lines))), message);
});

test('the two lines inside a code block are only text', () => {
  const library = readLibrary(repository(page('```html', HIDE, '```')));
  assert.match(library.byFile.get('docs/guide/03-part.md').text, /site: not published/);
});

test('setup keeps heading anchors and groups alternative commands inside the numbered steps', async () => {
  const source = '# Setup\n\nIntro.\n\n## 1. Install\n\nOn Debian 12:\n\n```sh\na\n```\n\nOn Rocky Linux 9:\n\n```sh\nb\n```\n\nThen check.\n\n## 2. Verify\n';
  const { html, toc } = await render(readLibrary(repository({ 'SETUP.md': source })), 'SETUP.md');
  assert.match(html, /<steps><step><h2 id="1-install">Install<\/h2>/);
  assert.match(html, /<tabs.*<tab.*On Debian 12:.*<tab.*On Rocky Linux 9:.*<\/tabs>.*Then check.*<\/step><step>/s);
  assert.deepEqual(toc.map(({ id }) => id), ['1-install', '2-verify']);
});

test('public map cards and chapter links point directly to the source', async () => {
  const lib = readLibrary(repository({ 'docs/README.md': '# Map\n\n| Page | What |\n|---|---|\n| [Runbook](../hostbox/main.py) | Start |\n' }));
  const map = (await render(lib, 'docs/README.md')).html;
  const chapter = (await render(lib, 'docs/guide/01-first.md')).html;
  assert.match(map, /<card [^>]*href="[^"]*\/hostbox\/main\.py"/);
  assert.match(chapter, /<a [^>]*href="[^"]*\/hostbox\/main\.py"[^>]*>the code<\/a>/);
  assert.doesNotMatch(map + chapter, /class="source"|Private repository/);
});

test('standalone Markdown resolves from the site root and drops linked badges without touching code', async () => {
  const { standalone } = await import('../lib/links.ts');
  const lib = readLibrary(repository({
    'README.md': '# Intro\n\n[![CI](https://badges.example/ci.svg)](https://ci.example)\n\n[Guide](docs/guide/01-first.md#try-it) `[raw](file.md)`',
    'docs/spec/README.md': '# Spec\n\n[Hosts](hosts.md)\n\n[File](../../hostbox/main.py)',
    'docs/spec/hosts.md': '# Hosts',
  }));
  const intro = standalone(lib, lib.byFile.get('README.md'), '/hostbox');
  assert.doesNotMatch(intro, /badges.example|ci.example/);
  assert.ok(intro.includes('[Guide](/hostbox/guide/01-first/#try-it) `[raw](file.md)`'));
  const spec = standalone(lib, lib.byFile.get('docs/spec/README.md'), '');
  assert.ok(spec.includes('[Hosts](/spec/hosts/)'));
  assert.ok(spec.includes(repoUrl + '/blob/main/hostbox/main.py'));
});

test('reference pages join the Reference navigation and link from the map and Markdown', async () => {
  const lib = readLibrary(repository({
    'docs/README.md': '# Map\n\n| Page | Job |\n|---|---|\n| [CLI](reference/cli.md) | Commands |',
    'docs/reference/cli.md': '# CLI\n\n[Limits](limits.md)',
    'docs/reference/limits.md': '# Limits',
  }));
  const pages = lib.docs.filter((doc) => doc.section === 'reference');
  assert.deepEqual(pages.map((doc) => doc.url), ['/reference/cli/', '/reference/limits/']);
  assert.match((await render(lib, 'docs/README.md')).html, /<card href="\/reference\/cli\/"/);
  const { standalone } = await import('../lib/links.ts');
  assert.ok(standalone(lib, pages[0], '/hostbox').includes('[Limits](/hostbox/reference/limits/)'));
});

for (const base of ['', '/hostbox']) {
  test(`heading copy keeps the route and offers the same URL on denial or missing clipboard under ${base}/`, async () => {
    const { headingUrl, copyText } = await import('../lib/copy.ts');
    const page = `https://example.test${base}/readme/?view=full#old`;
    const expected = `https://example.test${base}/readme/?view=full#caf%C3%A9`;
    const url = headingUrl(page, 'café');
    const writes = [];
    assert.equal(await copyText(url, { clipboard: { writeText: async (value) => writes.push(value) } }), undefined);
    assert.deepEqual(writes, [expected]);
    const denied = async () => { throw new DOMException('Denied', 'NotAllowedError'); };
    assert.equal(await copyText(url, { clipboard: { writeText: denied } }), expected);
    assert.equal(await copyText(url, {}), expected);
  });
}

test('heading copy stays visible on touch and appears on desktop hover or keyboard focus', () => {
  const source = fs.readFileSync(new URL('../components/console.tsx', import.meta.url), 'utf8');
  const heading = source.split('export function Heading(')[1].split('</Tag>\n')[0];
  const classes = heading.match(/className: '([^']+)'/)[1].split(' ');
  assert.deepEqual(classes.filter((c) => c.endsWith('opacity-0')), ['[@media(hover:hover)_and_(pointer:fine)]:opacity-0']);
  assert.ok(classes.includes('group-hover/heading:opacity-100'));
  assert.ok(classes.includes('focus-visible:opacity-100'));
});

test('setup leaves the source check and its links before six steps with three distribution tabs', async () => {
  const choices = [
    'On Ubuntu 24.04 or 22.04, or Debian 13, whose own `docker.io` is new enough:',
    "On Debian 12, whose own `docker.io` is Docker 20.10 and too old, from Docker's apt repository:",
    "On Rocky Linux 9, which packages no engine, from Docker's RHEL repository:",
  ].map((label) => label + '\n\n```sh\nexample\n```');
  const source = ['# Setup', '## Check the source', '[Verify](#check-the-source)', '## 1. Start', '## 2. Install',
    ...choices, '## 3. Connect', '## 4. Check', '## 5. Try', '## 6. Finish'].join('\n\n');
  const { html, toc } = await render(readLibrary(repository({ 'SETUP.md': source })), 'SETUP.md');
  assert.match(html, /<h2 id="check-the-source">Check the source<\/h2>.*href="[^"]*#check-the-source".*<steps><step><h2 id="1-start">Start<\/h2>/s);
  assert.equal(html.match(/<step>/g)?.length, 6);
  assert.match(html, /<step><h2 id="2-install">Install<\/h2><tabs labels="Ubuntu 24.04 or 22.04, or Debian 13\|Debian 12\|Rocky Linux 9">.*<\/tabs><\/step>/s);
  assert.equal(html.match(/<tab /g)?.length, 3);
  assert.deepEqual(toc.map(({ id }) => id), ['check-the-source', '1-start', '2-install', '3-connect', '4-check', '5-try', '6-finish']);
});

test('setup leaves malformed numbering intact instead of converting a partial sequence', async () => {
  for (const titles of [['2. Early', '1. Start'], ['1. Start', '3. Gap'], ['1. Start', '1. Repeat'], ['1. Start', 'Aside', '2. End']]) {
    const source = '# Setup\n\n## Check the source\n\n' + titles.map((t) => '## ' + t).join('\n\n');
    const { html } = await render(readLibrary(repository({ 'SETUP.md': source })), 'SETUP.md');
    assert.doesNotMatch(html, /<steps>/);
    for (const title of titles) assert.ok(html.includes('>' + title + '</h2>'));
  }
});

test('a transcript without a recognized prompt stays readable without a sample copy action', async () => {
  const text = '# Output\n\n```console\nguest> example\nresult\n```\n';
  const { html } = await render(readLibrary(repository({ 'SETUP.md': text })), 'SETUP.md');
  assert.match(html, /<transcript><code>guest> example\nresult<\/code><\/transcript>/);
  assert.doesNotMatch(html, /<console-block>/);
});

test('the manual comes first and the tutorial index supplies both chapter groups', async () => {
  const library = readLibrary(repository({
    'docs/README.md': '# Documentation\n\n[Quickstart](quickstart.md) [Tutorial](tutorial.md)\n',
    'docs/quickstart.md': '# Quickstart\n',
    'docs/tutorial.md': '# Tutorial\n\n## On one host\n\n| Chapter | Question |\n|---|---|\n| [First](guide/01-first.md) | Start here |\n\n### Beyond one host\n\n| Chapter | Question |\n|---|---|\n| [Second](guide/02-second.md) | More |\n',
    'docs/reference/cli.md': '# CLI\n',
  }));
  const { docs, byFile } = library;
  const { html } = await render(library, 'docs/tutorial.md');
  assert.match(html, /<card href="\/guide\/01-first\/"/);
  assert.match(html, /<card href="\/guide\/02-second\/"/);
  assert.doesNotMatch(html, /<card href="\/tutorial\/"/);
  assert.equal(docs[1].url, '/quickstart/');
  assert.ok(docs.findIndex(d => d.url === '/reference/cli/') < docs.findIndex(d => d.url === '/tutorial/'));
  assert.equal(byFile.get('docs/guide/01-first.md').about, 'Start here');
  assert.equal(byFile.get('docs/guide/02-second.md').section, 'beyond');
});
