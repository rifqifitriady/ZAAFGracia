import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const here = dirname(fileURLToPath(import.meta.url));
const tokens = readFileSync(resolve(here, '../styles/tokens.css'), 'utf8');
const css = readFileSync(resolve(here, 'Segmented.module.css'), 'utf8');

const token = (name: string) => {
  const value = tokens.match(new RegExp(`--color-${name}: (#[0-9a-f]{6});`))?.[1];
  if (!value) throw new Error(`no token --color-${name}`);
  return value;
};
const channel = (hex: string, at: number) => {
  const c = parseInt(hex.slice(at, at + 2), 16) / 255;
  return c <= 0.03928 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4;
};
const luminance = (hex: string) => 0.2126 * channel(hex, 1) + 0.7152 * channel(hex, 3) + 0.0722 * channel(hex, 5);
const ratio = (a: string, b: string) => {
  const [hi, lo] = [luminance(a), luminance(b)].sort((x, y) => y - x);
  return (hi! + 0.05) / (lo! + 0.05);
};

describe('the count in a segmented filter', () => {
  // axe checks this in the browser tests, but only for the data the page happens to show.
  it('does not fade its text: opacity on text takes --color-muted on white under 4.5:1', () => {
    const rule = (css.match(/\.count\s*\{([^}]*)\}/)?.[1] ?? '').replace(/\/\*[\s\S]*?\*\//g, '');
    expect(rule).not.toMatch(/opacity/);
  });

  it.each([
    ['unselected', 'muted', 'surface'],
    ['hovered', 'ink', 'surface-subtle'],
    ['selected', 'on-dark', 'primary'],
  ])('meets 4.5:1 when %s (--color-%s on --color-%s)', (_state, foreground, background) => {
    expect(ratio(token(foreground), token(background))).toBeGreaterThanOrEqual(4.5);
  });
});
