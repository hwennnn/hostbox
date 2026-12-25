import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { readFileSync } from 'node:fs';
import { test } from 'node:test';
import { extractCredit, notices, verifyNotices } from '../lib/notices.mjs';

test('credit ranges reject incomplete comments and exclude executable tails', () => {
  const extract = (lines, start, end) => extractCredit(lines, start, end, 'fixture');
  assert.equal(extract(['/* credit */ code'], 1, 1), '/* credit */');
  assert.equal(extract(['/* credit\r\n', ' */\r\n'], 1, 2), '/* credit\r\n */\r\n');
  for (const lines of [['/* incomplete'], ['/*/'], ['/'], ['// credit\n', 'code']]) {
    assert.throws(() => extract(lines, 1, lines.length), /Invalid credit for fixture/);
  }
  for (const [first, last] of [[0, 1], [2, 1], [1, 2], [1, 1.5]]) {
    assert.throws(() => extract(['// credit'], first, last), /Invalid credit/);
  }
});

test('credit ranges preserve consecutive comments and reject broken continuations', () => {
  const extract = (text) => {
    const lines = text.split(/(?<=\n)/);
    return extractCredit(lines, 1, lines.length, 'fixture');
  };
  for (const gap of ['', ' ', '\n', '\r\n \t\r\n']) {
    const pair = '/* adaptation */' + gap + '/* license */';
    assert.equal(extract(pair + '\r\n'), pair + '\r\n');
    assert.equal(extract(pair + ' run();'), pair);
    assert.equal(extract(pair + '/* third */'), pair + '/* third */');
    for (const tail of ['/* truncated', '/*/', '*/', '/', '/* ok */ /* broken']) {
      assert.throws(() => extract('/* first */' + gap + tail), /Invalid credit for fixture/);
    }
  }
});

test('ELK source locations accompany the complete license and both bundle credits', () => {
  const text = notices();
  assert.ok(text.includes('https://github.com/kieler/elkjs/tree/4ef2a1def157aab8a5ba6ae0807f888c982f8f7d'));
  assert.ok(text.includes('https://github.com/eclipse-elk/elk/tree/cd287dc28adc79628ebaaee93d4e47b9e54f4622'));
  assert.ok(text.includes(readFileSync('node_modules/elkjs/LICENSE.md')));
  for (const file of ['LICENSE.md', 'lib/elk.bundled.js']) {
    assert.throws(() => notices((path) => path === 'node_modules/elkjs/' + file
      ? Buffer.alloc(0) : readFileSync(path)), /Review elkjs/);
  }
});

test('the static notice preserves upstream bytes and rejects missing or changed inputs', () => {
  const text = notices();
  for (const file of ['@fontsource-variable/inter/LICENSE', 'lucide-react/LICENSE', 'mermaid/THIRD_PARTY_NOTICES']) {
    assert.ok(text.includes(readFileSync('node_modules/' + file)));
  }
  assert.throws(() => notices((file) => { if (file.endsWith('/LICENSE')) throw Error('missing'); return readFileSync(file); }), /@base-ui\/react/);
  assert.throws(() => notices((file) => file === 'node_modules/@fontsource-variable/inter/LICENSE' ? Buffer.from('abridged') : readFileSync(file)), /inter\/LICENSE/);
});

test('each Base UI package has its own label and complete license even when the texts match', () => {
  const text = notices();
  for (const [name, version] of [['@base-ui/react', '1.10.0'], ['@base-ui/utils', '0.6.0']]) {
    const file = `node_modules/${name}/LICENSE`;
    const header = Buffer.from(`\n--- ${name}@${version} / LICENSE ---\n`);
    assert.ok(text.includes(header));
    const bytes = readFileSync(file);
    assert.ok(text.includes(bytes));
    assert.equal(text.indexOf(bytes), text.lastIndexOf(bytes));
    assert.throws(() => notices((path) => path === file ? Buffer.alloc(0) : readFileSync(path)),
      (error) => error.message.includes(name + '/LICENSE'));
  }
});

test('the Fumadocs alias uses its pinned repository text independently of Core', () => {
  const file = 'notices/fumadocs-base-ui.LICENSE.txt';
  const header = Buffer.from('\n--- @fumadocs/base-ui@16.20.1 / LICENSE ---\n');
  assert.ok(notices().includes(header));
  assert.ok(notices().includes(readFileSync(file)));
  for (const input of [file, 'node_modules/fumadocs-ui/package.json']) {
    assert.throws(() => notices((path) => path === input ? Buffer.from('{}') : readFileSync(path)),
      /@fumadocs\/base-ui/);
  }
});

test('browser credits keep complete files, embedded comments and both layout versions', () => {
  const text = notices();
  assert.equal(createHash('sha256').update(text).digest('hex'), 'd12822f7f571d4b2de382f928e0b9a8c6f8475316c804bd9cbe36cc6333552cc');
  for (const file of ['dompurify/LICENSE', 'dompurify/LICENSE-MPL', 'marked/LICENSE.md',
    'cytoscape/LICENSE', 'katex/LICENSE', '@upsetjs/venn.js/LICENSE', 'roughjs/LICENSE',
    'dayjs/LICENSE', 'cytoscape-fcose/LICENSE', 'layout-base/LICENSE']) {
    const bytes = readFileSync('node_modules/' + file);
    assert.ok(text.includes(bytes), file);
    assert.equal(text.indexOf(bytes), text.lastIndexOf(bytes), file);
  }
  const nested = 'node_modules/cytoscape-fcose/node_modules/layout-base/';
  const comments = readFileSync(nested + 'layout-base.js', 'utf8').split(/(?<=\n)/);
  assert.ok(text.includes(comments.slice(4318, 4528).join('')));
  assert.ok(text.includes('--- layout-base@1.0.2 / LICENSE ---\n--- layout-base@2.0.1 / LICENSE ---'));
  for (const input of [nested + 'LICENSE', nested + 'layout-base.js', nested + 'package.json',
    'node_modules/dompurify/LICENSE-MPL', 'node_modules/cytoscape/dist/cytoscape.esm.mjs']) {
    assert.throws(() => notices((path) => path === input ? Buffer.from('{}') : readFileSync(path)), /Review/);
  }
});

test('the notice generator checks the exact nested lock entry and alias', () => {
  for (const [path, field] of [['cytoscape-fcose/node_modules/layout-base', 'version'],
    ['fumadocs-ui', 'name'], ['dompurify', 'license'], ['marked', 'integrity']]) {
    const lock = JSON.parse(readFileSync('package-lock.json', 'utf8'));
    lock.packages['node_modules/' + path][field] = 'changed';
    assert.throws(() => notices((file) => file === 'package-lock.json'
      ? Buffer.from(JSON.stringify(lock)) : readFileSync(file)), /Review/);
  }
});

test('compiled modules, nested installs and additional notices are checked independently', () => {
  const text = notices();
  for (const file of ['es-toolkit/NOTICE', 'elkjs/LICENSE.md', 'next/dist/compiled/process/LICENSE',
    'next/dist/compiled/buffer/LICENSE', 'cytoscape-cose-bilkent/LICENSE', 'cose-base/LICENSE',
    'cytoscape-fcose/node_modules/cose-base/LICENSE', 'd3-sankey/node_modules/d3-array/LICENSE',
    'd3-sankey/node_modules/d3-path/LICENSE', 'd3-sankey/node_modules/d3-shape/LICENSE']) {
    const path = 'node_modules/' + file;
    assert.ok(text.includes(readFileSync(path)), file);
    assert.throws(() => notices((input) => input === path ? Buffer.alloc(0) : readFileSync(input)), /Review/);
  }
  assert.ok(text.includes('buffer (vendored in next@16.5.3, next/dist/compiled/buffer)'));
  for (const file of ['next/dist/compiled/react/package.json', 'zbsearch/dist/browser/utils.js',
    'elkjs/lib/elk.bundled.js', 'cytoscape-fcose/node_modules/cose-base/package.json']) {
    assert.throws(() => notices((input) => input === 'node_modules/' + file
      ? Buffer.from('{}') : readFileSync(input)), /Review/);
  }
});

test('Next browser and release lock credits retain their own labels and verified text', () => {
  const text = notices();
  for (const name of ['core-js', 'whatwg-fetch', 'object-assign', 'base64-js', 'ieee754']) {
    const file = `notices/${name}.LICENSE.txt`;
    assert.ok(text.includes(readFileSync(file)));
    assert.throws(() => notices((path) => path === file ? Buffer.alloc(0) : readFileSync(path)), /Review/);
    assert.throws(() => notices((path) => {
      if (path === file) throw Error('missing');
      return readFileSync(path);
    }), /Cannot read/);
  }
  for (const name of ['buffer', 'process', 'react', 'react-dom', 'react-server-dom-turbopack', 'scheduler']) {
    const bytes = readFileSync(`node_modules/next/dist/compiled/${name}/LICENSE`);
    assert.ok(text.includes(bytes));
    assert.equal(text.indexOf(bytes), text.lastIndexOf(bytes));
  }
  assert.ok(text.includes('core-js@3.38.1 (Next 16.5.3 browser version)'));
  assert.ok(text.includes('buffer@5.6.0 (Next 16.5.3 release lock)'));
});

test('both base paths require an intact file and a link from the home page', () => {
  for (const base of ['', '/hostbox']) {
    const html = `<a href="${base}/notices.txt">Notices</a>`;
    verifyNotices(notices(), html, base);
    assert.throws(() => verifyNotices(Buffer.from('short'), html, base), /notices.txt/);
    assert.throws(() => verifyNotices(notices(), '<footer></footer>', base), /notices.txt/);
  }
});

test('the static route serves the reviewed text without a transform', async () => {
  const { GET } = await import('../app/notices.txt/route.ts');
  const response = GET();
  assert.equal(response.headers.get('content-type'), 'text/plain; charset=utf-8');
  assert.deepEqual(Buffer.from(await response.arrayBuffer()), notices());
});
