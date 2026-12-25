'use client';
import { CodeBlock, Pre, type CodeBlockProps } from 'fumadocs-ui/components/codeblock';
import { buttonVariants } from 'fumadocs-ui/components/ui/button';
import { Check, Clipboard, Copy, CopyCheck, Link } from 'lucide-react';
import { useEffect, useRef, useState, type HTMLAttributes, type ReactNode } from 'react';
import { copyText, headingUrl } from '../lib/copy.ts';

function useCopy() {
  const [copied, setCopied] = useState(false);
  const [manual, setManual] = useState<string>();
  const dialog = useRef<HTMLDialogElement>(null);
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined);
  useEffect(() => () => clearTimeout(timer.current), []);

  useEffect(() => {
    const box = dialog.current;
    if (!box) return;
    box.showModal();
    const field = box.querySelector('textarea');
    field?.focus();
    field?.select();
  }, [manual]);

  async function copy(text: string) {
    clearTimeout(timer.current);
    setCopied(false);
    const fallback = await copyText(text, navigator);
    if (fallback === undefined) {
      setCopied(true);
      timer.current = setTimeout(() => setCopied(false), 1800);
    } else {
      setManual(fallback);
    }
  }

  const recovery = manual !== undefined && (
    <dialog ref={dialog} onClose={() => setManual(undefined)} aria-label="Copy unavailable" className="not-prose m-auto w-xl max-w-[92vw] rounded-xl border bg-fd-card p-4 text-fd-foreground backdrop:bg-black/40">
      <p role="alert">Clipboard unavailable. Copy the selected text manually.</p>
      <textarea value={manual} readOnly aria-label="Text to copy" className="my-3 block h-48 w-full rounded border p-2 font-mono text-sm" />
      <button type="button" className={buttonVariants({ variant: 'secondary' })} onClick={() => dialog.current?.close()}>Close</button>
    </dialog>
  );
  return { copied, copy, recovery };
}

type HeadingProps = HTMLAttributes<HTMLHeadingElement> & { as: 'h1' | 'h2' | 'h3' | 'h4' | 'h5' | 'h6' };

/** Keep the heading link navigable even when clipboard access is unavailable. */
export function Heading({ as: Tag, id, children, className = '', ...props }: HeadingProps) {
  const { copied, copy, recovery } = useCopy();
  if (!id) return <Tag {...props} className={className}>{children}</Tag>;
  return (
    <>
      <Tag {...props} id={id} className={`group/heading flex scroll-m-28 flex-row items-center gap-1 ${className}`}>
        <a data-card="" className="min-w-0 wrap-anywhere" href={`#${id}`}>{children}</a>
        <button
          type="button"
          aria-live="polite"
          className={buttonVariants({
            variant: 'ghost',
            size: 'icon-xs',
            className: 'not-prose p-1! shrink-0 text-fd-muted-foreground [@media(hover:hover)_and_(pointer:fine)]:opacity-0 transition-opacity group-hover/heading:opacity-100 focus-visible:opacity-100',
          })}
          onClick={() => copy(headingUrl(window.location.href, id))}
        >
          {copied ? <CopyCheck /> : <Link />}
          <span className="sr-only">{copied ? 'Copied Anchor Link' : 'Copy Anchor Link'}</span>
        </button>
      </Tag>
      {recovery}
    </>
  );
}

// The filtered Markdown travels with the page, including on insecure or offline previews.
export function MarkdownActions({ href, text }: { href: string; text: string }) {
  const { copied, copy, recovery } = useCopy();
  const style = buttonVariants({ variant: 'secondary', size: 'sm', className: 'gap-2 [&_svg]:size-3.5 [&_svg]:text-fd-muted-foreground' });
  return (
    <>
      <button type="button" aria-live="polite" className={style} onClick={() => copy(text)}>
        {copied ? <Check /> : <Copy />}{copied ? 'Copied Markdown' : 'Copy Markdown'}
      </button>
      <a className={style} href={href}>View Markdown</a>
      {recovery}
    </>
  );
}

export function ConsoleBlock({ children }: { children: ReactNode }) {
  return <Sample data-console="">{children}</Sample>;
}

export function Sample({ children, ...props }: CodeBlockProps) {
  const ref = useRef<HTMLElement>(null);
  const { copied, copy, recovery } = useCopy();
  function copySample() {
    const pre = ref.current?.querySelector('pre');
    if (!pre) return;
    const typed = [...pre.querySelectorAll('.typed')].map((line) => line.textContent);
    const clone = pre.cloneNode(true) as HTMLElement;
    clone.querySelectorAll('.nd-copy-ignore').forEach((node) => node.replaceWith('\n'));
    return copy(typed.length ? typed.join('\n') : clone.textContent ?? '');
  }
  return (
    <>
      <CodeBlock {...props} ref={ref} Actions={({ className }) => (
        <div className={className}>
          <button type="button" data-checked={copied || undefined} aria-live="polite" onClick={copySample}
            className={buttonVariants({ size: 'icon-xs', className: 'p-1! hover:text-fd-accent-foreground data-checked:text-fd-accent-foreground' })}>
            {copied ? <Check /> : <Clipboard />}
            <span className="sr-only">{copied ? 'Copied Text' : 'Copy Text'}</span>
          </button>
        </div>
      )}>
        <Pre>{children}</Pre>
      </CodeBlock>
      {recovery}
    </>
  );
}
