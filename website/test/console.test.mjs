import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { test } from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import ts from 'typescript';
import { standalone } from '../lib/links.ts';
import { render } from '../lib/render.ts';

// Node strips types in .ts but needs JSX compiled for the actual article components.
const components = new URL('../components/', import.meta.url).href;
const hooks = registerHooks({
  resolve(id, context, next) {
    if (context.parentURL?.startsWith(components) && /^\.\/\w+$/.test(id)) return next(id + '.tsx', context);
    return next(id, context);
  },
  load(url, context, next) {
    if (!url.startsWith(components) || !url.endsWith('.tsx')) return next(url, context);
    const { outputText } = ts.transpileModule(readFileSync(new URL(url), 'utf8'), {
      compilerOptions: { jsx: ts.JsxEmit.ReactJSX, target: ts.ScriptTarget.ES2022, module: ts.ModuleKind.ESNext },
    });
    return { format: 'module', source: outputText, shortCircuit: true };
  },
});
const { Markdown } = await import('../components/markdown.tsx');
hooks.deregister();

async function article(lines, after = '') {
  const text = ['```console', ...lines, '```', after].join('\n');
  const doc = { file: 'example.md', text, url: '/example/' };
  const library = { byFile: new Map([[doc.file, doc]]) };
  const { tree } = await render(library, doc.file);
  const html = renderToStaticMarkup(createElement(Markdown, { tree }));
  assert.equal(standalone(library, doc, '/hostbox'), text);
  return html;
}

// Sample joins the text of the .typed spans in document order.
function assertSample(html, expected) {
  assert.equal(html.match(/<button\b/g)?.length, 1);
  assert.match(html, /Copy Text/);
  assert.deepEqual(Array.from(html.matchAll(/<span class="typed">([^<]*)<\/span>/g), (match) => match[1]), expected);
}

test('mixed prompts preserve escaped text without a partial Copy button', async () => {
  for (const [first, second] of [['$', '#'], ['#', '$']]) {
    const html = await article([first + ' first', '<result>&', second + ' second']);
    assert.ok(html.includes(first + ' first\n&lt;result&gt;&amp;\n' + second + ' second'));
    assert.doesNotMatch(html, /<button\b|class="typed"/);
  }
});

test('two commands with the same prompt stay in order without their output', async () => {
  for (const prompt of ['$ ', '# ']) {
    assertSample(await article([prompt + 'pwd', '/tmp', prompt + 'whoami']), ['pwd', 'whoami']);
  }
});

test('a prompt inside a heredoc stays literal input', async () => {
  const html = await article(['$ cat <<END', '# literal', 'END']);
  assertSample(html, ['cat &lt;&lt;END', '# literal', 'END']);
});

test('prompt-like output in inline code stays readable outside the sample', async () => {
  const html = await article(['$ echo $ 5'], '\nOutput: `$ 5`\n');
  assertSample(html, ['echo $ 5']);
  assert.match(html, /<code[^>]*>\$ 5<\/code>/);
});

test('quoted heredoc text cannot turn output into commands, even with an apparent terminator', async () => {
  for (const lines of [
    ['$ echo "<<END"', '<<END', '# whoami'],
    ["# echo '<<END'", '<<END', '$ whoami', "END'"],
  ]) {
    const html = await article(lines);
    assert.ok(html.includes('&lt;&lt;END'));
    assert.ok(html.includes(lines[2]));
    assert.doesNotMatch(html, /<button\b|class="typed"/);
  }
});

test('incomplete console input leaves the entire transcript read-only', async () => {
  for (const start of ['cat <<END', 'echo "open', 'echo \\', 'show() {']) {
    const html = await article(['$ pwd', '/tmp', '$ ' + start]);
    assert.ok(html.includes('$ pwd\n/tmp\n$ '));
    assert.doesNotMatch(html, /<button\b|class="typed"/);
  }
});

test('a quoted delimiter still allows literal prompts and a following command', async () => {
  const html = await article(["$ cat <<'END'", '# literal', '$ literal', 'END', 'output', '$ pwd']);
  assertSample(html, ['cat &lt;&lt;&#x27;END&#x27;', '# literal', '$ literal', 'END', 'pwd']);
});
