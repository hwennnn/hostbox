'use client';
import { TOCProvider, type TOCProviderProps } from 'fumadocs-ui/layouts/docs/page/slots/toc';
import { useEffect, useState } from 'react';

/**
 * Marks the section you are in on the contents list. Fumadocs looks again only when a heading comes into view or
 * leaves it, so a jump from the middle of one section to the middle of another kept the old mark. A new list makes it look.
 */
export function Contents({ toc, ...props }: TOCProviderProps) {
  const [list, setList] = useState(toc);
  useEffect(() => {
    let waiting: ReturnType<typeof setTimeout> | undefined;
    const settled = () => {
      const seen = toc.some(({ url }) => {
        const box = document.getElementById(url.slice(1))?.getBoundingClientRect();
        return box && box.top >= 0 && box.bottom <= innerHeight;
      });
      if (!seen) setList([...toc]);
    };
    const onScroll = () => {
      clearTimeout(waiting);
      waiting = setTimeout(settled, 120);
    };
    addEventListener('scroll', onScroll, { passive: true });
    return () => {
      clearTimeout(waiting);
      removeEventListener('scroll', onScroll);
    };
  }, [toc]);
  return <TOCProvider toc={list} {...props} />;
}
