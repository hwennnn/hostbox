export function headingUrl(page: string, id: string) {
  const url = new URL(page);
  url.hash = id;
  return url.href;
}

/** Return the original text for manual selection when clipboard access fails. */
export async function copyText(text: string, browser: { clipboard?: Pick<Clipboard, 'writeText'> }) {
  try {
    if (!browser.clipboard) return text;
    await browser.clipboard.writeText(text);
  } catch {
    return text;
  }
}
