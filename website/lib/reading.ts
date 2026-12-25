'use client';
// What this browser remembers of the reader: how far each page was read. It stays in local storage.
import { useSyncExternalStore } from 'react';

export interface Place {
  title: string;
  /** How far down the page, from 0 to 1. */
  at: number;
  heading?: { id: string; text: string };
  done?: boolean;
  when: number;
}
export type Places = Record<string, Place>;

const KEY = 'hostbox-reading';
const none: Places = {};
const listeners = new Set<() => void>();
let raw: string | null = null;
let places: Places = none;

function read(): Places {
  let now: string | null = null;
  try {
    now = localStorage.getItem(KEY);
  } catch {
    return places; // A browser that refuses storage still gets the site, without the memory.
  }
  if (now !== raw) {
    raw = now;
    try {
      places = now ? (JSON.parse(now) as Places) : none;
    } catch {
      places = none;
    }
  }
  return places;
}

export function savePlace(url: string, change: Partial<Place>) {
  const before = read()[url] ?? { title: '', at: 0, when: 0 };
  const next = { ...read(), [url]: { ...before, ...change, when: Date.now() } };
  try {
    localStorage.setItem(KEY, JSON.stringify(next));
  } catch {
    places = next;
  }
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  window.addEventListener('storage', listener);
  return () => {
    listeners.delete(listener);
    window.removeEventListener('storage', listener);
  };
}

export const usePlaces = (): Places => useSyncExternalStore(subscribe, read, () => none);

export type State = 'new' | 'started' | 'read';
export const stateOf = (place: Place | undefined): State => (place?.done ? 'read' : place ? 'started' : 'new');
