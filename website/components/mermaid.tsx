'use client';
import { useTheme } from 'next-themes';
import { useEffect, useId, useState } from 'react';

// Mermaid's dark theme paints notes and edge labels mid-grey, which reads as a smudge on the card.
// These keep them on the card's own surface, with the site's text colour.
const darkSurfaces = {
  edgeLabelBackground: '#1c1c1c',
  noteBkgColor: '#262626',
  noteBorderColor: '#404040',
  noteTextColor: '#e5e5e5',
  labelBoxBkgColor: '#262626',
};

/** Draws a Mermaid chart in the browser, in the site's light or dark theme. Until then its source shows. */
export function Mermaid({ chart }: { chart: string }) {
  const id = useId().replace(/[^a-zA-Z0-9]/g, '');
  const { resolvedTheme } = useTheme();
  const [svg, setSvg] = useState('');

  const [failed, setFailed] = useState(false);

  useEffect(() => {
    setFailed(false);
    let cancelled = false;
    void (async () => {
      const { default: mermaid } = await import('mermaid');
      mermaid.initialize({
        startOnLoad: false,
        suppressErrorRendering: true,
        securityLevel: 'strict',
        fontFamily: 'inherit',
        theme: resolvedTheme === 'dark' ? 'dark' : 'neutral',
        themeVariables: resolvedTheme === 'dark' ? darkSurfaces : undefined,
      });
      const { svg } = await mermaid.render(`mermaid-${id}-${resolvedTheme ?? 'light'}`, chart);
      if (!cancelled) setSvg(svg);
    })().catch(() => {
      if (!cancelled) {
        setSvg('');
        setFailed(true);
      }
    });
    return () => {
      cancelled = true;
    };
  }, [chart, id, resolvedTheme]);

  return (
    <figure className="diagram not-prose" tabIndex={0}>
      {svg && <div dangerouslySetInnerHTML={{ __html: svg }} />}
      <figcaption>
        {failed && <p role="alert">Diagram unavailable. The source is shown below.</p>}
        <details open={!svg} className="text-sm">
          <summary className="cursor-pointer">Diagram source</summary>
          <pre tabIndex={0} className="overflow-auto text-xs text-fd-muted-foreground">{chart}</pre>
        </details>
      </figcaption>
    </figure>
  );
}
