import { readFileSync } from 'node:fs';
import { describe, expect, it } from 'vitest';

/** The files the U3m-a reviews named as over the 400-line limit. They are split before U3m-b extends them. */
const FILES = [
  'src/managed/ManagedRoot.tsx',
  'src/pages/managed/NodesPanel.tsx',
  'src/pages/managed/RolloutDetailPage.tsx',
];

describe('file size', () => {
  it.each(FILES)('%s is at most 400 lines', (file) => {
    const lines = readFileSync(file, 'utf8').split('\n').length;
    expect(lines).toBeLessThanOrEqual(400);
  });
});
