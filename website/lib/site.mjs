// Settings of the site, read by the app, the config, and the scripts.
export const name = 'hostbox';
export const repoUrl = 'https://github.com/hwennnn/hostbox';
/** The branch that links to source files open. */
export const repoRef = process.env.DOCS_REPO_REF ?? 'main';

/**
 * The one switch for the private repository. While it is true, a link into the repository opens for nobody else, so each
 * one gets a lock and a note, and the front page explains the lock. Set it to false when the repository is public.
 */
export const repoIsPrivate = false;

/** The path the site is served under: "/hostbox" for GitHub Pages, "" for the root of a host. */
export function basePath(value = process.env.DOCS_BASE_PATH ?? '/hostbox') {
  const path = value.replace(/\/+$/, '');
  if (path && !/^(\/[\w.~-]+)+$/.test(path)) {
    throw new Error(`DOCS_BASE_PATH is "${value}": write it like /hostbox, or set it empty`);
  }
  return path;
}

/** What every page says of the project, in the owner's words. */
export const disclaimer = 'hostbox is a toy project, built to learn how containers, microVMs and the systems around them work. It has not been fully tested in production, so do not use it as your daily driver.';
