import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import {
  describeChanges,
  documentBytes,
  EMPTY_BASE,
  escapeToken,
  groupChanges,
  maskChange,
  pointerDiff,
  SIZE_NOTE_BYTES,
  unescapeToken,
} from './pointerDiff';
import { MASKED } from './untrusted';

interface Golden {
  cases: { name: string; base: unknown; draft: unknown; changes: unknown[] }[];
}
const golden = JSON.parse(readFileSync(resolve(__dirname, '../../../../contracts/diff/golden.json'), 'utf8')) as Golden;

describe('pointerDiff against the golden cases shared with the local console', () => {
  it('has the cases', () => expect(golden.cases.length).toBeGreaterThanOrEqual(18));
  it.each(golden.cases.map((c) => [c.name, c] as const))('%s', (_name, c) => {
    expect(pointerDiff(c.base, c.draft)).toEqual(c.changes);
  });
});

describe('pointerDiff', () => {
  it('escapes and unescapes tokens the way RFC 6901 says', () => {
    expect(escapeToken('~/')).toBe('~0~1');
    expect(unescapeToken('~0~1')).toBe('~/');
    expect(unescapeToken(escapeToken('a~1b/c~0'))).toBe('a~1b/c~0');
  });

  it('does not take a name from Object.prototype for a key of the document', () => {
    expect(pointerDiff({}, JSON.parse('{"constructor": 1}'))).toEqual([{ op: 'add', pointer: '/constructor', after: 1 }]);
  });

  it('compares a very deep document without a stack overflow', () => {
    let a: unknown = 1;
    let b: unknown = 2;
    for (let i = 0; i < 20_000; i += 1) {
      a = { n: a };
      b = { n: b };
    }
    const changes = pointerDiff(a, b);
    expect(changes).toHaveLength(1);
    expect(changes[0]!.op).toBe('replace');
  });

  it('does not overflow the stack on a subtree with 200 thousand changes, or when a 200 thousand item list is emptied', () => {
    const many = (value: number) => ({ spec: { routes: Array.from({ length: 200_000 }, () => ({ w: value })) } });
    expect(pointerDiff(many(1), many(2))).toHaveLength(200_000);
    const emptied = pointerDiff({ list: Array.from({ length: 200_000 }, (_, i) => i) }, { list: [] });
    expect(emptied).toHaveLength(200_000);
    expect(emptied[199_999]).toEqual({ op: 'remove', pointer: '/list/199999', before: 199_999 });
    const grown = pointerDiff({ list: [] }, { list: Array.from({ length: 200_000 }, (_, i) => i) });
    expect(grown).toHaveLength(200_000);
  });

  it('reports no change for identical documents nested 20000 deep, and exactly one for a difference at the bottom', () => {
    const nest = (bottom: unknown): unknown => {
      let value: unknown = bottom;
      for (let i = 0; i < 20_000; i += 1) value = i % 2 === 0 ? { n: value, k: [1] } : [value];
      return value;
    };
    expect(pointerDiff(nest('same'), nest('same'))).toEqual([]);
    const changes = pointerDiff(nest('before'), nest('after'));
    expect(changes).toHaveLength(1);
    expect(changes[0]!.op).toBe('replace');
    expect(changes[0]!.pointer.split('/').length).toBe(201);
  });

  it('compares past the depth limit the way it does above it: key order is free, a number is not a string', () => {
    const nest = (bottom: unknown): unknown => {
      let value: unknown = bottom;
      for (let i = 0; i < 300; i += 1) value = { n: value };
      return value;
    };
    expect(pointerDiff(nest({ a: 1, b: [true, null] }), nest({ b: [true, null], a: 1 }))).toEqual([]);
    expect(pointerDiff(nest({ a: 1 }), nest({ a: '1' }))).toHaveLength(1);
    expect(pointerDiff(nest({ a: 1 }), nest({ a: 1, b: 2 }))).toHaveLength(1);
    expect(pointerDiff(nest({ a: 1, b: 2 }), nest({ a: 1, c: 2 }))).toHaveLength(1);
  });

  it('answers a 4 MiB document in well under the time a person waits', () => {
    const route = (i: number, host: string) => ({ id: `route-${i}`, hostnames: [host], match: { path: { prefix: `/v${i}/` + 'x'.repeat(120) } }, upstream: { backend: `b-${i % 50}`, weight: 100 } });
    const make = (host: (i: number) => string) => ({ spec: { routes: Array.from({ length: 16_000 }, (_, i) => route(i, host(i))) } });
    const base = make(() => 'a.example');
    const draft = make((i) => (i % 100 === 0 ? 'b.example' : 'a.example'));
    expect(documentBytes(base)).toBeGreaterThan(3 * 1024 * 1024);
    const started = performance.now();
    const changes = pointerDiff(base, draft);
    const elapsed = performance.now() - started;
    expect(changes).toHaveLength(160);
    expect(elapsed).toBeLessThan(3000);
  });
});

describe('maskChange', () => {
  it('masks the value of a change under a secret-looking key anywhere in the pointer', () => {
    expect(maskChange({ op: 'replace', pointer: '/spec/plugins/0/config/api_key', before: 'old', after: 'new' })).toEqual({
      op: 'replace',
      pointer: '/spec/plugins/0/config/api_key',
      before: MASKED,
      after: MASKED,
    });
    expect(maskChange({ op: 'add', pointer: '/spec/plugins/0/config/password/0', after: 'value-added' })).toMatchObject({ after: MASKED });
  });

  it('keeps a boolean and the rate-limit choices readable, though their key names look secret', () => {
    expect(maskChange({ op: 'replace', pointer: '/spec/policies/0/cors/allow_credentials', before: false, after: true })).toMatchObject({ before: false, after: true });
    expect(maskChange({ op: 'replace', pointer: '/spec/policies/1/local_rate_limit/key', before: 'client_ip', after: 'jwt_subject' })).toMatchObject({
      before: 'client_ip',
      after: 'jwt_subject',
    });
    // The exception is narrow: the same key names with a text value, and a secret key with any other value, stay masked.
    expect(maskChange({ op: 'replace', pointer: '/spec/policies/1/local_rate_limit/key', before: 'client_ip', after: 'abc123' })).toMatchObject({ before: 'client_ip', after: MASKED });
    expect(maskChange({ op: 'replace', pointer: '/spec/plugins/0/config/api_key', before: 'old', after: 'client_ip' })).toMatchObject({ before: MASKED, after: MASKED });
    expect(maskChange({ op: 'replace', pointer: '/spec/plugins/0/config/api_key', before: 'old', after: 'new' })).toMatchObject({ before: MASKED, after: MASKED });
    expect(maskChange({ op: 'add', pointer: '/spec/policies/2', after: { id: 'c', cors: { allow_credentials: true, api_key: 'x' } } })).toMatchObject({
      after: { id: 'c', cors: { allow_credentials: true, api_key: MASKED } },
    });
  });

  it('masks a secret inside an added object, and leaves a null and the ordinary values alone', () => {
    const masked = maskChange({ op: 'add', pointer: '/spec/plugins/1', after: { id: 'p', config: { token: 'abc', size: 3 } } });
    expect(masked.after).toEqual({ id: 'p', config: { token: MASKED, size: 3 } });
    expect(maskChange({ op: 'remove', pointer: '/spec/x/secret', before: null })).toMatchObject({ before: null });
    expect(maskChange({ op: 'replace', pointer: '/spec/routes/0/id', before: 'a', after: 'b' })).toMatchObject({ before: 'a', after: 'b' });
  });

  it('has no key for what a change does not carry', () => {
    expect(Object.keys(maskChange({ op: 'add', pointer: '/a', after: 1 }))).toEqual(['op', 'pointer', 'after']);
    expect(Object.keys(maskChange({ op: 'remove', pointer: '/a', before: 1 }))).toEqual(['op', 'pointer', 'before']);
  });
});

describe('describeChanges and groupChanges', () => {
  const base = { spec: { routes: [{ id: 'api' }, { id: 'web' }], backends: [{ id: 'b1' }], timeouts: { idle: 10 } }, metadata: { name: 'x' } };
  const draft = { spec: { routes: [{ id: 'api', hostnames: ['h'] }, { id: 'web' }], backends: [], policies: [{ id: 'limit' }], timeouts: { idle: 20 } }, metadata: { name: 'y' } };

  it('names the resource by its id and sorts the changes into the local console groups', () => {
    const view = describeChanges(pointerDiff(base, draft), base, draft);
    const groups = groupChanges(view);
    expect(groups.map((g) => g.group)).toEqual(['route', 'upstream', 'policy', 'setting']);
    expect(groups[0]!.changes.map((c) => c.label)).toEqual(['api']);
    expect(groups[1]!.changes.map((c) => c.label)).toEqual(['b1']);
    expect(groups[2]!.changes.map((c) => c.label)).toEqual(['limit']);
    expect(groups[3]!.changes.map((c) => c.label)).toEqual(['metadata', 'timeouts']);
  });

  it('falls back to the position when a resource has no usable id', () => {
    const a = { spec: { routes: [{}] } };
    const b = { spec: { routes: [{ x: 1 }] } };
    expect(describeChanges(pointerDiff(a, b), a, b)[0]!.label).toBe('#0');
  });

  it('shows a first draft as additions against the empty base', () => {
    const first = { apiVersion: 'v', kind: 'K', metadata: { name: 'x' }, spec: { listeners: [{ id: 'l' }], routes: [{ id: 'r' }] } };
    const view = describeChanges(pointerDiff(EMPTY_BASE, first), EMPTY_BASE, first);
    expect(view.every((c) => c.op === 'add')).toBe(true);
    expect(groupChanges(view).map((g) => g.group)).toEqual(['listener', 'route', 'setting']);
  });

  it('does not show a missing list against an empty one, and names every resource of a list added whole', () => {
    const a = { spec: { backends: [], routes: [{ id: 'r' }] } };
    const b = { spec: { routes: [{ id: 'r' }], policies: [{ id: 'p1' }, {}] } };
    const view = describeChanges(pointerDiff(a, b), a, b);
    expect(view).toEqual([{ op: 'add', pointer: '/spec/policies', after: [{ id: 'p1' }, {}], group: 'policy', label: 'p1, #1' }]);
  });

  it('cuts the label of a list added whole when its ids are long, and says how many are left out', () => {
    const draft = { spec: { routes: Array.from({ length: 50_000 }, (_, i) => ({ id: `route-number-${i}` })) } };
    const [only] = describeChanges(pointerDiff({ spec: {} }, draft), { spec: {} }, draft);
    expect(only!.group).toBe('route');
    expect(only!.label.length).toBeLessThan(260);
    expect(only!.label).toMatch(/^route-number-0, route-number-1, .*… \(\d+ more\)$/);
    const huge = { spec: { routes: [{ id: 'x'.repeat(100_000) }] } };
    expect(describeChanges(pointerDiff({ spec: {} }, huge), { spec: {} }, huge)[0]!.label.length).toBeLessThan(260);
  });

  it('groups a document that is not shaped like a configuration as settings, and never throws', () => {
    const view = describeChanges(pointerDiff([1], [2]), [1], [2]);
    expect(view).toEqual([{ op: 'replace', pointer: '/0', before: 1, after: 2, group: 'setting', label: '0' }]);
    expect(describeChanges(pointerDiff(1, 2), 1, 2)[0]).toMatchObject({ group: 'setting', label: 'document' });
  });
});

describe('document size', () => {
  it('measures bytes, not characters, and the note starts above 1 MiB', () => {
    expect(documentBytes({ a: 'é' })).toBe(new TextEncoder().encode('{"a":"é"}').length);
    expect(SIZE_NOTE_BYTES).toBe(1_048_576);
  });
});
