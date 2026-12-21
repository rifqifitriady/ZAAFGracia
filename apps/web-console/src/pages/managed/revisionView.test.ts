import { describe, expect, it } from 'vitest';
import { asConfig, isCurrentRevision, kindText, limitText, maskedJson, MAX_DOCUMENT, summarize } from './revisionView';

const desired = { set_id: 's', epoch: 2, generation: 5, content_sha256: 'aa' as string | null };
const rev = { generation: 5, content_sha256: 'aa' };

describe('isCurrentRevision', () => {
  it('needs the set, the desired revision and the revision to agree on the generation, and the hash to be the desired one', () => {
    expect(isCurrentRevision(rev, { generation: 5, desired })).toBe(true);
    expect(isCurrentRevision(rev, { generation: 6, desired })).toBe(false);
    expect(isCurrentRevision(rev, { generation: 5, desired: { ...desired, generation: 6 } })).toBe(false);
    expect(isCurrentRevision({ ...rev, generation: 4 }, { generation: 5, desired })).toBe(false);
    expect(isCurrentRevision({ ...rev, content_sha256: 'bb' }, { generation: 5, desired })).toBe(false);
    expect(isCurrentRevision(rev, { generation: 5, desired: { ...desired, content_sha256: null } })).toBe(false);
    expect(isCurrentRevision(rev, { generation: 5, desired: null })).toBe(false);
    expect(isCurrentRevision(rev, null)).toBe(false);
  });

  it('is not current when the list shows a newer revision than the read, and is when it shows the same or older', () => {
    expect(isCurrentRevision(rev, { generation: 5, desired }, 6)).toBe(false);
    expect(isCurrentRevision(rev, { generation: 5, desired }, 5)).toBe(true);
    expect(isCurrentRevision(rev, { generation: 5, desired }, 0)).toBe(true);
  });
});

describe('asConfig and summarize', () => {
  it('fills missing lists and counts them', () => {
    const config = asConfig({ spec: { routes: [{ id: 'a' }, { id: 'b' }] } })!;
    expect(summarize(config)).toEqual({ listeners: 0, routes: 2, backends: 0, policies: 0, plugins: 0 });
  });

  it('refuses what is not a configuration', () => {
    for (const document of [null, 'x', 1, [], {}, { spec: 'x' }, { spec: { routes: {} } }, { spec: { routes: [null] } }, { spec: { backends: [1] } }, { spec: { plugins: [[]] } }]) {
      expect(asConfig(document)).toBeNull();
    }
  });
});

describe('maskedJson', () => {
  it('masks by key at any depth and keeps the rest', () => {
    const out = maskedJson({ a: { Password: 'x', list: [{ apiKey: 'y' }, { name: 'n' }] }, token: null })!;
    expect(out.text).not.toMatch(/"x"|"y"/);
    expect(out.text.match(/••• masked/g)).toHaveLength(2);
    expect(out.text).toContain('"name": "n"');
    expect(out.text).toContain('"token": null');
  });

  it('bounds the text of a value and of the whole document, and says how much was left out', () => {
    expect(maskedJson({ note: 'a'.repeat(5000) })!.text).toMatch(/\(4000 more characters\)/);
    const big = maskedJson({ list: Array.from({ length: 5000 }, (_, i) => ({ id: `r${i}` })) })!;
    expect([...big.text].length).toBeLessThanOrEqual(MAX_DOCUMENT);
    expect(big.cut).toBeGreaterThan(0);
  });

  it('cuts at the end of a line, so the cut never falls inside a masked marker, wherever the limit lands', () => {
    for (let pad = 0; pad < 60; pad += 1) {
      const document = { pad: 'p'.repeat(pad), items: Array.from({ length: 2000 }, () => ({ password: 'x', name: 'n' })) };
      const out = maskedJson(document)!;
      expect(out.cut).toBeGreaterThan(0);
      for (const line of out.text.split('\n')) {
        if (line.includes('password')) expect(line).toMatch(/"password": "••• masked",?$/);
      }
    }
  });

  it('cleans control and bidirectional characters in keys and values', () => {
    const out = maskedJson({ 'k‮': 'v‮', c: 'a\u0001b' })!;
    expect(out.text).not.toContain('\u202e');
    expect(out.text).not.toContain('\\u0001');
    expect(out.text).not.toContain(String.fromCharCode(1));
  });

  it('keeps two keys that clean or cut to the same text apart, so no value of the document is lost from the view', () => {
    const long = 'k'.repeat(260);
    const text = maskedJson({ [`${long}a`]: 1, [`${long}b`]: 2, plain: 3, 'plain\u202e': 4 })!.text;
    const parsed = JSON.parse(text) as Record<string, number>;
    expect(Object.values(parsed).sort()).toEqual([1, 2, 3, 4]);
  });

  it('returns null for a document it cannot write', () => {
    const loop: Record<string, unknown> = {};
    loop.self = loop;
    expect(maskedJson(loop)).toBeNull();
    expect(maskedJson(undefined)).toBeNull();
  });
});

describe('kindText and limitText', () => {
  it('uses our words only for known kinds and cleans the rest', () => {
    expect(kindText('publish', null)).toBe('Publish');
    expect(kindText(undefined, null)).toBe('Publish');
    expect(kindText('rollback', 3)).toBe('Rollback · Rollback of generation 3');
    expect(kindText('constructor', null)).toBe('constructor');
    expect(kindText('__proto__', null)).toBe('__proto__');
  });

  it('says No limit for none, a duration for a number and cleaned text for anything else', () => {
    expect(limitText(null)).toBe('No limit');
    expect(limitText(0)).toBe('No limit');
    expect(limitText(1800)).toBe('30 min');
    expect(limitText(-5)).toBe('-5');
    expect(limitText(Number.NaN)).toBe('NaN');
    expect(limitText('x'.repeat(100))).toHaveLength(33);
  });
});
