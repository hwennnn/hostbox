import { SECTIONS } from '@/lib/docs.ts';
import { library, renderDoc } from '@/lib/library';
import type { SearchFile } from '@/lib/search.ts';

export const dynamic = 'force-static';

export async function GET() {
  const file: SearchFile = { pages: [], passages: [] };
  for (const doc of library().docs) {
    const { passages, headings } = await renderDoc(doc.file);
    const page = file.pages.push({
      url: doc.url,
      title: doc.label,
      section: SECTIONS.find(([id]) => id === doc.section)![1],
      headings: headings.map(({ id, text }) => [id, text]),
    }) - 1;
    for (const { heading, text } of passages) {
      file.passages.push([page, headings.findIndex(({ id }) => id === heading), text]);
    }
  }
  return Response.json(file);
}
