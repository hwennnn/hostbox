// Every pair of text and ground the site uses meets WCAG AA: 4.5 to 1, in light and in dark.
// The grounds are Fumadocs' neutral theme, and app/global.css changes only the accent.
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { test } from 'node:test';
import { bundledThemes } from 'shiki';
import { CODE_COLORS, CODE_THEMES } from '../lib/render.ts';

const here = import.meta.dirname;
const stock = fs.readFileSync(path.join(here, '../node_modules/fumadocs-ui/css/lib/default-colors.css'), 'utf8');
const ours = fs.readFileSync(path.join(here, '../app/global.css'), 'utf8');
const block = (css, selector) => `\n${css}`.split(`\n${selector} {`)[1]?.split('\n}')[0] ?? '';
const colors = (stockSelector, ourSelector) =>
  Object.fromEntries([...`${block(stock, stockSelector)}\n${block(ours, ourSelector)}`.matchAll(/--(?:color-fd-)?([\w-]+): hsla?\(([^)]+)\);/g)].map((m) => [m[1], m[2]]));

/** A colour as red, green, blue from 0 to 1, with what shows through it taken from the ground. */
function rgb(color, ground) {
  if (color.startsWith('#')) return [1, 3, 5].map((at) => parseInt(color.slice(at, at + 2), 16) / 255);
  const [hue, s, l, alpha = '1'] = color.split(',').map((part) => part.trim());
  const [sat, light] = [parseFloat(s) / 100, parseFloat(l) / 100];
  const of = (n) => {
    const k = (n + parseFloat(hue) / 30) % 12;
    return light - sat * Math.min(light, 1 - light) * Math.max(-1, Math.min(k - 3, 9 - k, 1));
  };
  const a = alpha.endsWith('%') ? parseFloat(alpha) / 100 : parseFloat(alpha);
  const under = a < 1 ? rgb(ground) : [0, 0, 0];
  return [of(0), of(8), of(4)].map((c, at) => c * a + under[at] * (1 - a));
}
const luminance = (color, ground) => {
  const [r, g, b] = rgb(color, ground).map((c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4));
  return 0.2126 * r + 0.7152 * g + 0.0722 * b;
};
const contrast = (text, ground) => {
  const [dim, bright] = [luminance(text, ground), luminance(ground)].sort((x, y) => x - y);
  return (bright + 0.05) / (dim + 0.05);
};

for (const [name, stockSelector, ourSelector] of [['light', '@theme', ':root'], ['dark', '.dark', '.dark']]) {
  const c = colors(stockSelector, ourSelector);
  test(`text can be read in ${name}`, () => {
    for (const text of ['foreground', 'muted-foreground', 'primary']) {
      for (const ground of ['background', 'card', 'muted', 'popover']) {
        const ratio = contrast(c[text], c[ground]);
        assert.ok(ratio >= 4.5, `${text} on ${ground}: ${ratio.toFixed(2)}`);
      }
    }
    assert.ok(contrast(c['primary-foreground'], c.primary) >= 4.5, 'the words on a button');
    assert.ok(contrast(c.foreground, c.found) >= 4.5, 'a word that search found');
  });

  test(`code can be read in ${name}`, async () => {
    const { default: theme } = await bundledThemes[CODE_THEMES[name]]();
    const swap = CODE_COLORS[CODE_THEMES[name]];
    const used = (theme.tokenColors ?? []).filter(({ settings }) => settings.foreground && !settings.background);
    assert.ok(used.length > 10);
    const low = used
      .map(({ scope, settings }) => {
        const color = settings.foreground.slice(0, 7).toLowerCase();
        return [contrast(swap[color] ?? color, c.card).toFixed(2), color, String(scope)];
      })
      .filter(([ratio]) => ratio < 4.5);
    assert.deepEqual(low, []);
    for (const color of Object.keys(swap)) assert.ok(contrast(color, c.card) < 4.5, `${color} needs no stand-in`);
  });
}
