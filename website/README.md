# The docs, as a site

This folder makes a website of [`docs/`](../docs/README.md), [`README.md`](../README.md), and [`SETUP.md`](../SETUP.md). Those files are the only source: the build reads them, and nothing here repeats them. It is [Fumadocs](https://fumadocs.dev) on Next.js, exported as plain files.

## Read it on this computer

Use Node 22.18 or later in the 22.x series, or Node 24 or newer. The tests use built-in TypeScript support and module hooks.

```sh
cd website
npm ci
npm run read
```

It builds the site, serves it on a free port, and prints the address. Only this computer can open it. To read on a phone in the same network, add `-- --host 0.0.0.0`, and open this computer's address with the port it printed. `-- --port 4000` picks the port, and `-- --no-build` serves the last build.

## Write a page

- **A new page:** add a Markdown file to `docs/`. Add its title and description to the [manual](../docs/README.md) for a task or reference page, or to the [systems tutorial](../docs/tutorial.md) for a chapter. Both indexes render as cards. Chapter numbers come from filenames.
- **While you write:** `npm run dev` serves the pages at `/hostbox/`, and a reload shows an edit.
- **Links:** write them relative to the file, as GitHub wants them. A link to a page goes to the site. A link to any other file goes to the repository, with a lock while `repoIsPrivate` in `lib/site.mjs` is true.
- **Console examples:** use one prompt style per `console` fence. Start each command with `$ ` or use `# ` throughout for root. Mixed prompts and unfinished input disable sample copying. If output looks like a prompt, put it outside the fence as inline code, for example `$ 5`. Otherwise Copy can treat it as another command.
- **A part to keep off the site:** put it between these two lines, each with a blank line around it. GitHub still shows the part. The site shows one line that says it is not published, and its search does not know it.

  ```html
  <!-- site: not published -->
  <!-- site: published again -->
  ```

- **What stops a build:** one of those two lines without the other, or a pair inside a pair, a link to a missing file or heading, an image, and an HTML tag outside backticks that GitHub would drop, such as `<name>`.

## Check and publish

```sh
npm test
npm run types
npm run build
scripts/publish.sh
```

`npm run build` writes `out/`, then opens every page of it to check each link, that no page asks another host for anything, and that each says `noindex`. It also checks standalone Markdown destinations, private source labels and diagram source. Copy Markdown uses the filtered page bundled with the article, with site-root links and no remote badges. `scripts/publish.sh` builds the site, lists what a public page should not say, and shows what it would put on the `gh-pages` branch. It pushes only with `--push`.

| Setting | What it does |
|---|---|
| `DOCS_BASE_PATH` | The path the site is served under: `/hostbox` for GitHub Pages, and the default of a build. Empty for the root of a host, as `npm run read` sets it |
| `DOCS_REPO_REF` | The branch that links to source files open: `main` |
| `DOCS_REMOTE` | The remote `scripts/publish.sh` pushes to: `origin` |

## Third-party notices

The home footer links to `notices.txt` under the site’s base path. The static route reads the installed packages and preserves the reviewed files byte for byte. The export check compares that result with the file on disk.

When a dependency changes, check the client chunks, CSS, fonts and lazy imports for new components. Review each affected package’s license and separate notices before updating the versions and SHA-256 values in `lib/notices.mjs`. Keep the full files, including any icon lists. Run `npm test` and check both the root and project-path builds.

The `fumadocs-ui` alias installs `@fumadocs/base-ui` 16.20.1. Its [package manifest](https://github.com/fuma-nama/fumadocs/blob/eaa812754676551d8ab9764d5722df34bba86930/packages/base-ui/package.json) declares MIT. The installed package omits its own license file. We keep the exact [repository license](https://raw.githubusercontent.com/fuma-nama/fumadocs/eaa812754676551d8ab9764d5722df34bba86930/LICENSE) in `notices/fumadocs-base-ui.LICENSE.txt`.

On upgrade, match the lockfile integrity to the [npm provenance subject](https://registry.npmjs.org/-/npm/v1/attestations/@fumadocs%2fbase-ui@16.20.1) for the new version. Check the corresponding source commit for package-specific terms before refreshing the file, links and pins. The build reads only local files.

## Where things are

| Path | What it does |
|---|---|
| `lib/docs.ts` | Finds the pages, and puts them in reading order |
| `lib/links.ts` | Resolves a link, or refuses it |
| `lib/render.ts` | Markdown to HTML, the contents list, and the text for search |
| `lib/search.ts` | Search, in the browser, over every paragraph |
| `lib/reading.ts` | What the browser remembers of the reader, in local storage only |
| `app/icon.svg` | The mark. After a change, `scripts/icons.sh` makes the other icons, and `components/mark.tsx` has the same drawing |
| `components/mermaid.tsx` | Mermaid, in the colours of each theme |
| `app/(home)/home.module.css` and `public/terminal.svg` | The landing page theme and its terminal illustration |
| `app/global.css` | The look: Fumadocs neutral with a teal accent. `test/colors.test.mjs` measures its contrast |
| `components/provider.tsx` | The theme: light until the reader picks dark |
