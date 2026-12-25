'use client';
import { useEffect, useState } from 'react';
import { movedArticle } from '../lib/moved.ts';

const base = process.env.NEXT_PUBLIC_BASE_PATH ?? '';

export default function NotFound() {
  const [suggestion, setSuggestion] = useState<string>();
  useEffect(() => {
    setSuggestion(movedArticle(window.location, base));
  }, []);

  return (
    <main className="mx-auto grid w-full max-w-xl flex-1 grid-rows-[minmax(0,1fr)_auto_auto_minmax(0,1fr)] gap-2 px-6 py-24">
      <h1 className="row-start-2 text-2xl font-semibold">No page here</h1>
      <p className="row-start-3 text-fd-muted-foreground">
        Try the <a href={base + '/'} className="underline">Hostbox manual</a> or the{' '}
        <a href={base + '/tutorial/'} className="underline">systems tutorial</a>.
      </p>
      <div className="row-start-4" role="status">
        {suggestion && (
          <p>
            Looking for the Docker create benchmark?{' '}
            <a className="underline" href={suggestion}>Read where Docker create spends its time</a>.
          </p>
        )}
      </div>
    </main>
  );
}
