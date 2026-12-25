// Search over every paragraph, in the browser. The text of all the docs is about 1 MB, so a plain scan
// takes milliseconds, and it finds `hostbox-keep` and `memory.max` as they are written.
export interface SearchFile {
  pages: { url: string; title: string; section: string; headings: [id: string, text: string][] }[];
  /** Page, heading (or -1), and text. */
  passages: [page: number, heading: number, text: string][];
}

export interface Hit {
  url: string;
  title: string;
  section: string;
  passages: { url: string; heading?: string; text: string }[];
}

const PAGES = 12;
const PASSAGES = 3;
const AROUND = 70;

export function words(query: string): string[] {
  return [...new Set(query.toLowerCase().split(/\s+/).filter(Boolean))];
}

const startsWord = (text: string, at: number) => at === 0 || !/[a-z0-9]/.test(text[at - 1]);

/** How well a text holds every word: 0 when one is missing, more when words start where the query's do. */
function score(text: string, terms: string[]): number {
  let total = 0;
  for (const term of terms) {
    const at = text.indexOf(term);
    if (at === -1) return 0;
    let whole = startsWord(text, at);
    for (let next = at; !whole && next !== -1; next = text.indexOf(term, next + 1)) whole = startsWord(text, next);
    total += whole ? 1 : 0.3;
  }
  return total / terms.length;
}

function excerpt(text: string, terms: string[]): string {
  const lower = text.toLowerCase();
  const at = Math.min(...terms.map((term) => lower.indexOf(term)).filter((i) => i >= 0), text.length);
  const from = at <= AROUND ? 0 : text.lastIndexOf(' ', at - AROUND) + 1;
  const to = from + 3 * AROUND >= text.length ? text.length : text.lastIndexOf(' ', from + 3 * AROUND);
  return `${from ? '… ' : ''}${text.slice(from, to)}${to < text.length ? ' …' : ''}`;
}

export function find(file: SearchFile, query: string): Hit[] {
  const terms = words(query);
  if (terms.length === 0) return [];
  const phrase = terms.join(' ');
  const found = new Map<number, { score: number; passages: { score: number; index: number }[] }>();
  const at = (page: number) => {
    let entry = found.get(page);
    if (!entry) found.set(page, (entry = { score: 0, passages: [] }));
    return entry;
  };

  file.pages.forEach((page, index) => {
    const title = score(page.title.toLowerCase(), terms);
    if (title) at(index).score += 6 * title;
  });
  file.passages.forEach(([page, heading, text], index) => {
    const name = heading < 0 ? '' : file.pages[page].headings[heading][1].toLowerCase();
    const body = text.toLowerCase();
    let value = score(`${name} ${body}`, terms);
    if (!value) return;
    if (score(name, terms)) value += 2;
    if (terms.length > 1 && body.includes(phrase)) value += 1;
    // A paragraph about the words beats a long one that has them somewhere.
    value += 60 / (120 + body.length);
    at(page).passages.push({ score: value, index });
  });

  return [...found]
    .map(([index, { score: title, passages }]) => {
      passages.sort((a, b) => b.score - a.score || a.index - b.index);
      const page = file.pages[index];
      const value = title + (passages[0]?.score ?? 0) + Math.min(passages.length, 10) * 0.05;
      return { index, page, passages, value };
    })
    .sort((a, b) => b.value - a.value || a.index - b.index)
    .slice(0, PAGES)
    .map(({ page, passages }) => ({
      url: page.url,
      title: page.title,
      section: page.section,
      passages: passages.slice(0, PASSAGES).map(({ index }) => {
        const [, heading, text] = file.passages[index];
        const [id, name] = heading < 0 ? [] : page.headings[heading];
        return { url: id ? `${page.url}#${id}` : page.url, heading: name, text: excerpt(text, terms) };
      }),
    }));
}
