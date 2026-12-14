import { describe, expect, it } from 'vitest';
import { initials } from './UserMenu';

describe('initials', () => {
  it.each([
    ['admin', 'A'],
    ['rifqi.fitriady', 'RF'],
    ['ops-team-lead', 'OT'],
    ['élodie', 'É'],
    ['', '?'],
  ])('%s → %s', (name, expected) => {
    expect(initials(name)).toBe(expected);
  });
});
