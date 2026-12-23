import { describe, expect, it } from 'vitest';
import { sameDocument } from './sameDocument';

describe('sameDocument', () => {
  it('ignores the order of keys at any depth, and not the order of a list', () => {
    expect(sameDocument({ a: 1, b: { c: [1, { x: 1, y: 2 }], d: null } }, { b: { d: null, c: [1, { y: 2, x: 1 }] }, a: 1 })).toBe(true);
    expect(sameDocument({ a: [1, 2] }, { a: [2, 1] })).toBe(false);
  });

  it('tells a changed value, a missing key and a different type apart', () => {
    expect(sameDocument({ a: 1 }, { a: 2 })).toBe(false);
    expect(sameDocument({ a: 1 }, { a: 1, b: undefined, c: 0 })).toBe(false);
    expect(sameDocument({ a: '1' }, { a: 1 })).toBe(false);
    expect(sameDocument(null, { a: 1 })).toBe(false);
    expect(sameDocument(null, null)).toBe(true);
  });
});
