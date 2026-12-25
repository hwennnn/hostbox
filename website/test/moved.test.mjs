import assert from 'node:assert/strict';
import { test } from 'node:test';
import { movedArticle } from '../lib/moved.ts';

for (const base of ['', '/hostbox']) {
  const old = '/perf/example-42/docker-create-split';
  const current = '/perf/lima-ubuntu-24.04-nested/docker-create-split';
  const search = '?view=a%2Fb&next=https%3A%2F%2Fexample.invalid';
  const hash = '#section%202';
  const suggestion = (pathname) => movedArticle({ pathname, search, hash }, base);

  test(`suggests the fixed article under ${base}/ and keeps query and fragment`, () => {
    for (const suffix of ['', '/', '/index.html']) {
      assert.equal(suggestion(base + old + suffix), base + current + '/' + search + hash);
      assert.equal(suggestion(base + current + suffix), undefined);
    }
    assert.equal(movedArticle({ pathname: base + old, search: '', hash: '' }, base), base + current + '/');
  });

  test(`ignores other bases, malformed segments and unrelated routes under ${base}/`, () => {
    assert.equal(suggestion((base ? '' : '/hostbox') + old), undefined);
    for (const segment of ['', '.', '..', 'a/b', 'a%2Fb', '%zz', 'a b', 'a\\b', 'a?b', 'a#b']) {
      assert.equal(suggestion(base + old.replace('example-42', segment)), undefined);
    }
    for (const path of ['/other' + old, '/' + old, old + '//', old + '/more', old + '.md',
      old + '/index.html/', '/md' + old + '.md', '/perf/example-42/other/', '/404.html']) {
      assert.equal(suggestion(base + path), undefined);
    }
  });
}
