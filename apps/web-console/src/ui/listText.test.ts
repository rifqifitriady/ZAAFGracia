import { describe, expect, it } from 'vitest';
import { entryLine, listEntries } from './listText';

describe('listText', () => {
  it('maps a list entry to the line it is on', () => {
    const text = 'a\n\n  \n b \nc';
    expect(listEntries(text)).toEqual(['a', 'b', 'c']);
    expect([0, 1, 2].map((i) => entryLine(text, i))).toEqual([1, 4, 5]);
  });

  it('reads an empty or blank text as no entries', () => {
    expect(listEntries('')).toEqual([]);
    expect(listEntries(' \n\t\n')).toEqual([]);
  });
});
