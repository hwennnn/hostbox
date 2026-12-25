import Link from 'next/link';
import { Markdown } from '@/components/markdown';
import { MAP } from '@/lib/docs.ts';
import { renderDoc } from '@/lib/library';
import { basePath, name, repoIsPrivate } from '@/lib/site.mjs';

export default async function HomePage() {
  const { tree } = await renderDoc(MAP);

  return (
    <main className="flex flex-1 flex-col">
      <section className="relative overflow-hidden hero-glow">
        <div className="pointer-events-none absolute inset-0 grid-bg" aria-hidden="true" />
        <div className="relative mx-auto flex w-full max-w-4xl flex-col items-center px-6 pb-10 pt-16 text-center md:pt-24">
          <h1 className="text-4xl font-semibold tracking-tight md:text-6xl">Linux machines for agents</h1>
          <p className="mt-5 max-w-2xl text-lg text-fd-muted-foreground">
            Run a command in a fresh machine or keep a workspace between sessions.
            You run the host and decide how much CPU, memory and disk each machine gets.
          </p>
          <div className="mt-8 flex flex-wrap items-center justify-center gap-3">
            <Link href="/quickstart/" className="inline-flex items-center rounded-lg bg-fd-primary px-5 py-2.5 text-sm font-medium text-fd-primary-foreground hover:opacity-90">
              Quickstart
            </Link>
            <Link href="/tutorial/" className="inline-flex items-center rounded-lg border bg-fd-card px-5 py-2.5 text-sm font-medium hover:bg-fd-accent">
              Systems tutorial
            </Link>
          </div>
        </div>
      </section>

      <section className="mx-auto w-full max-w-5xl px-6 pb-24 pt-6">
        <div className="prose">
          <Markdown tree={tree} />
        </div>
        {repoIsPrivate && (
          <p className="mt-10 text-sm text-fd-muted-foreground">
            The <span className="source" role="img" aria-label="lock" /> marks links that require access to the private {name} repository.
          </p>
        )}
      </section>

      <footer className="border-t">
        <div className="mx-auto flex w-full max-w-5xl flex-wrap items-center justify-between gap-4 px-6 py-8 text-sm text-fd-muted-foreground">
          <span className="max-w-2xl">Experimental software for learning about containers and microVMs.</span>
          <div className="flex flex-wrap gap-5">
            <a href={`${basePath()}/notices.txt`} className="hover:text-fd-foreground">
              Third-party notices
            </a>
            <Link href="/tutorial/" className="hover:text-fd-foreground">
              Systems tutorial
            </Link>
            <Link href="/setup/" className="hover:text-fd-foreground">
              Install
            </Link>
            <Link href="/guide/glossary/" className="hover:text-fd-foreground">
              Glossary
            </Link>
          </div>
        </div>
      </footer>
    </main>
  );
}
