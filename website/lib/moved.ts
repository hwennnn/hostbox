import { basePath } from './site.mjs';

const current = 'lima-ubuntu-24.04-nested';

/** Suggest one known article without retaining the former directory name. */
export function movedArticle({ pathname, search, hash }: Pick<Location, 'pathname' | 'search' | 'hash'>, base: string) {
  const prefix = basePath(base) + '/perf/';
  if (!pathname.startsWith(prefix)) return;
  const match = /^([a-zA-Z0-9]+(?:[._-][a-zA-Z0-9]+)*)\/docker-create-split(?:\/index\.html|\/)?$/.exec(pathname.slice(prefix.length));
  if (!match || match[1] === current) return;
  return prefix + current + '/docker-create-split/' + search + hash;
}
