import { DocsBody, DocsDescription, DocsPage, DocsTitle } from 'fumadocs-ui/layouts/docs/page';
import { TOC, TOCPopover } from 'fumadocs-ui/layouts/docs/page/slots/toc';
import type { Metadata } from 'next';
import { notFound } from 'next/navigation';
import { MarkdownActions } from '@/components/console';
import { standalone } from '@/lib/links.ts';
import { Contents } from '@/components/contents';
import { Markdown } from '@/components/markdown';
import { Continue, PageProgress, ReadToggle } from '@/components/progress';
import { MAP, TUTORIAL, type Doc } from '@/lib/docs.ts';
import { library, renderDoc } from '@/lib/library';
import { basePath, disclaimer } from '@/lib/site.mjs';

interface Props {
  params: Promise<{ slug: string[] }>;
}

export const dynamicParams = false;

export function generateStaticParams() {
  return library().docs.filter(({ file }) => file !== MAP).map(({ url }) => ({ slug: url.split('/').filter(Boolean) }));
}

async function docOf({ params }: Props): Promise<Doc> {
  const { slug } = await params;
  return library().docs.find((doc) => doc.url === `/${slug.join('/')}/`) ?? notFound();
}

export async function generateMetadata(props: Props): Promise<Metadata> {
  return { title: (await docOf(props)).title };
}

export default async function Page(props: Props) {
  const doc = await docOf(props);
  const { tree, toc } = await renderDoc(doc.file);
  const chapters = library().docs.filter(({ chapter }) => chapter !== undefined);
  const markdownUrl = `${basePath()}/md${doc.url.slice(0, -1)}.md`;
  const about = [
    doc.chapter !== undefined && `Chapter ${doc.chapter} of ${chapters.length}`,
    doc.minutes && `about ${doc.minutes} minutes`,
  ].filter(Boolean);

  return (
    <DocsPage
      key={doc.url}
      slots={{ toc: { provider: Contents, main: TOC, popover: TOCPopover } }}
      toc={toc.map(({ id, depth, html }) => ({ url: `#${id}`, depth, title: <span dangerouslySetInnerHTML={{ __html: html }} /> }))}
    >
      <DocsTitle>{doc.title}</DocsTitle>
      {doc.about && doc.section !== 'start' && doc.chapter === undefined && (
        <DocsDescription className="mb-0">{doc.about}</DocsDescription>
      )}
      <div className="flex flex-row flex-wrap gap-2 items-center border-b pb-6">
        <MarkdownActions href={markdownUrl} text={standalone(library(), doc, basePath())} />
        {about.length > 0 && <span className="ms-auto text-xs text-fd-muted-foreground">{about.join(' · ')}</span>}
      </div>
      <PageProgress url={doc.url} title={doc.title} />
      {doc.file === TUTORIAL && (
        <div className="my-4">
          <Continue chapters={chapters.map(({ url, title, minutes }) => ({ url, title, minutes }))} />
        </div>
      )}
      <DocsBody>
        <Markdown tree={tree} />
      </DocsBody>
      {doc.chapter !== undefined && <ReadToggle url={doc.url} title={doc.title} />}
      <p className="text-xs text-fd-muted-foreground">{disclaimer}</p>
    </DocsPage>
  );
}
