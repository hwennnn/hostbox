'use client';
import {
  SearchDialog, SearchDialogClose, SearchDialogContent, SearchDialogHeader, SearchDialogIcon,
  SearchDialogInput, SearchDialogList, SearchDialogOverlay, type SearchItemType, type SharedProps,
} from 'fumadocs-ui/components/dialog/search';
import { useEffect, useMemo, useState, type ReactNode } from 'react';
import { find, words, type SearchFile } from '@/lib/search.ts';

const base = process.env.NEXT_PUBLIC_BASE_PATH ?? '';
let file: Promise<SearchFile> | undefined;

function load() {
  file ??= fetch(`${base}/search.json`).then((answer) => {
    if (!answer.ok) throw new Error(`${answer.status}`);
    return answer.json() as Promise<SearchFile>;
  });
  file.catch(() => (file = undefined));
  return file;
}

function marked(text: string, terms: string[]): ReactNode {
  if (terms.length === 0) return text;
  const pattern = terms.map((term) => term.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|');
  return text.split(new RegExp(`(${pattern})`, 'gi')).map((part, i) => (i % 2 ? <span key={i} className="found">{part}</span> : part));
}

export default function Search(props: SharedProps) {
  const [query, setQuery] = useState('');
  const [data, setData] = useState<SearchFile>();
  const [failed, setFailed] = useState(false);

  useEffect(() => {
    if (!props.open || data) return;
    setFailed(false);
    load().then(setData, () => setFailed(true));
  }, [props.open, data]);

  const items = useMemo((): SearchItemType[] | null => {
    if (!data || !query.trim()) return null;
    const terms = words(query);
    return find(data, query).flatMap((hit): SearchItemType[] => [
      { id: hit.url, type: 'page', url: hit.url, content: marked(hit.title, terms), breadcrumbs: [hit.section] },
      ...hit.passages.map((passage, i): SearchItemType => ({
        id: `${hit.url}-${i}`,
        type: 'text',
        url: passage.url,
        content: (
          <span className="hit">
            {passage.heading && <b>{marked(passage.heading, terms)}</b>}
            <span>{marked(passage.text, terms)}</span>
          </span>
        ),
      })),
    ]);
  }, [data, query]);

  return (
    <SearchDialog {...props} search={query} onSearchChange={setQuery} isLoading={props.open && !data && !failed}>
      <SearchDialogOverlay />
      <SearchDialogContent>
        <SearchDialogHeader>
          <SearchDialogIcon />
          <SearchDialogInput placeholder="Search the docs" />
          <SearchDialogClose><span className="key">Esc</span><span className="close">Close</span></SearchDialogClose>
        </SearchDialogHeader>
        <SearchDialogList
          items={items}
          Empty={() => <p className="p-6 text-center text-sm text-fd-muted-foreground">Nothing has all of those words.</p>}
        />
        {failed && <p role="alert" className="p-6 text-center text-sm">The search file did not load. Close and reopen search to try again.</p>}
      </SearchDialogContent>
    </SearchDialog>
  );
}
