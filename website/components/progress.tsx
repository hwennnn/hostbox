'use client';
import { buttonVariants } from 'fumadocs-ui/components/ui/button';
import { ArrowRight, Check } from 'lucide-react';
import Link from 'next/link';
import { useEffect, useState } from 'react';
import { savePlace, stateOf, usePlaces, type Place } from '@/lib/reading';

const WORDS = { new: 'Not read yet', started: 'Started', read: 'Read' };

/** A chapter's state: a ring, a half, or a full dot, as the dashboard marks a machine's. */
export function ReadMark({ url }: { url: string }) {
  const state = stateOf(usePlaces()[url]);
  return <span className="mark" data-state={state} role="img" aria-label={WORDS[state]} title={WORDS[state]} />;
}

export interface Chapter {
  url: string;
  title: string;
  minutes?: number;
}

/** The tutorial's one next action: the chapter you are in, or the first one you have not read. */
export function Continue({ chapters }: { chapters: Chapter[] }) {
  const places = usePlaces();
  const read = chapters.filter((chapter) => places[chapter.url]?.done).length;
  const open = chapters
    .filter(({ url }) => places[url] && !places[url].done)
    .sort((a, b) => places[b.url].when - places[a.url].when)[0];
  const next = open ?? chapters.find(({ url }) => !places[url]?.done) ?? chapters[0];
  const heading = open && places[open.url].heading;
  const words = open ? `Continue: ${next.title}` : read === chapters.length ? 'Read it again' : read > 0 ? `Next: ${next.title}` : 'Start with chapter 1';
  return (
    <Link
      href={`${next.url}${heading ? `#${heading.id}` : ''}`}
      prefetch={false}
      className="inline-flex items-center gap-2 rounded-lg bg-fd-primary px-5 py-2.5 text-sm font-medium text-fd-primary-foreground transition hover:opacity-90"
    >
      {words} <ArrowRight className="size-4" />
    </Link>
  );
}

/** Remembers how far this page was read, and offers the way back to that place. */
export function PageProgress({ url, title }: { url: string; title: string }) {
  const [resume, setResume] = useState<Place>();
  const place = usePlaces()[url];

  useEffect(() => {
    const body = document.querySelector<HTMLElement>('#nd-page .prose');
    if (!body) return;
    const headings = [...body.querySelectorAll<HTMLElement>('h2, h3')];
    const before = JSON.parse(JSON.stringify(readOnce(url) ?? null)) as Place | null;
    if (before?.heading && !before.done && !location.hash) setResume(before);
    let done = before?.done ?? false;
    let moved = false;
    let waiting: ReturnType<typeof setTimeout> | undefined;

    const look = () => {
      const box = body.getBoundingClientRect();
      const at = Math.min(1, Math.max(0, (innerHeight - box.top) / box.height));
      if (!moved) return;
      clearTimeout(waiting);
      waiting = setTimeout(() => {
        const passed = headings.filter((heading) => heading.getBoundingClientRect().top < innerHeight * 0.4).at(-1);
        if (at >= 0.99) done = true;
        if (!passed && !done) return;
        savePlace(url, {
          title,
          at,
          done,
          heading: passed && { id: passed.id, text: passed.firstChild ? headingText(passed) : '' },
        });
      }, 250);
    };
    const onScroll = () => {
      moved = true;
      look();
    };
    look();
    addEventListener('scroll', onScroll, { passive: true });
    addEventListener('resize', look);
    return () => {
      clearTimeout(waiting);
      removeEventListener('scroll', onScroll);
      removeEventListener('resize', look);
    };
  }, [url, title]);

  return (
    <>
      {resume?.heading && (
        <p>
          <a href={`#${resume.heading.id}`} onClick={() => setResume(undefined)} className={buttonVariants({ variant: 'secondary', size: 'sm' })}>
            Go back to where you stopped: {resume.heading.text}
          </a>
        </p>
      )}
      <span hidden data-place={stateOf(place)} />
    </>
  );
}

function headingText(heading: HTMLElement): string {
  return (heading.querySelector('a') ?? heading).textContent ?? '';
}

function readOnce(url: string): Place | undefined {
  try {
    return JSON.parse(localStorage.getItem('hostbox-reading') ?? '{}')[url];
  } catch {
    return undefined;
  }
}

/** At the end of a chapter: say it is read, or take that back. */
export function ReadToggle({ url, title }: { url: string; title: string }) {
  const done = usePlaces()[url]?.done ?? false;
  return (
    <button type="button" className={buttonVariants({ variant: 'secondary', size: 'sm', className: 'self-start gap-2' })} aria-pressed={done} onClick={() => savePlace(url, { title, done: !done })}>
      {done ? <Check className="size-3.5 text-fd-primary" /> : null}
      {done ? 'Read. Mark as not read' : 'Mark as read'}
    </button>
  );
}
