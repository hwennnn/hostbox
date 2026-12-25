import { notFound } from 'next/navigation';
import { standalone } from '@/lib/links.ts';
import { basePath } from '@/lib/site.mjs';
import { MAP } from '@/lib/docs.ts';
import { library } from '@/lib/library';

// A page's Markdown as a file, for the Copy Markdown button under its title. It is the text the page was made of.
export const dynamic = 'force-static';
export const dynamicParams = false;

export function generateStaticParams() {
  return library().docs.filter(({ file }) => file !== MAP).map(({ url }) => ({ path: `${url.slice(1, -1)}.md`.split('/') }));
}

export async function GET(_: Request, { params }: { params: Promise<{ path: string[] }> }) {
  const url = `/${(await params).path.join('/').replace(/\.md$/, '')}/`;
  const doc = library().docs.find((d) => d.url === url) ?? notFound();
  return new Response(standalone(library(), doc, basePath()), { headers: { 'content-type': 'text/markdown; charset=utf-8' } });
}
