import { readFileSync } from 'node:fs';
import { dirname, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';

const here = dirname(fileURLToPath(import.meta.url));
const repoRoot = resolve(here, '../../../..');
const designSystem = readFileSync(resolve(repoRoot, 'docs/ui/DESIGN_SYSTEM.md'), 'utf8');
const tokens = readFileSync(resolve(here, 'tokens.css'), 'utf8');

/** Rows like: | canvas | `#F6F4FB` | ... | from DESIGN_SYSTEM.md §2. */
const palette = [...designSystem.matchAll(/^\| ([a-z-]+) \| `(#[0-9A-F]{6})` \|/gm)].map((m) => ({
  name: m[1]!,
  value: m[2]!.toLowerCase(),
}));

describe('design tokens', () => {
  it('finds all 17 palette rows in the design system', () => {
    expect(palette).toHaveLength(17);
  });

  it.each(palette)('defines --color-$name as $value', ({ name, value }) => {
    expect(tokens).toContain(`--color-${name}: ${value};`);
  });

  it('uses DT Flow with a system-ui fallback', () => {
    expect(tokens).toContain("--font-ui: 'DT Flow', system-ui, sans-serif;");
  });
});
