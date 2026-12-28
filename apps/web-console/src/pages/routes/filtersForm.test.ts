import { describe, expect, it } from 'vitest';
import vectors from '../../../../../contracts/config/test-vectors/url-rewrite-v1.json';
import type { RouteFilter } from '../../contract/native-config';
import {
  MAX_CHANGES,
  PROTECTED_REQUEST_HEADERS,
  PROTECTED_RESPONSE_HEADERS,
  blankFiltersForm,
  type ChangeRow,
  effectiveTarget,
  filterIssues,
  filtersFromForm,
  filtersToForm,
  fieldForFilterPointer,
  rewritePreview,
  type FiltersForm,
} from './filtersForm';

const base = (): FiltersForm => blankFiltersForm();

describe('rewrite vectors shared with gateway-config', () => {
  it('has the path cases and the version the Rust tests read', () => {
    expect(vectors.version).toBe(1);
    expect(vectors.path_cases.length).toBeGreaterThanOrEqual(12);
  });

  it.each(vectors.path_cases.map((c) => [c.name, c] as const))('%s', (_name, c) => {
    const mode = c.rewrite.type === 'replace_prefix_match' ? 'prefix' : 'full';
    expect(effectiveTarget(c.match as { type: 'Exact' | 'PathPrefix'; value: string }, mode, c.rewrite.value, c.request)).toBe(c.effective);
  });

  it('runs every path case of the file, none skipped', () => {
    expect(vectors.path_cases.length).toBeGreaterThanOrEqual(22);
    for (const c of vectors.path_cases) {
      const mode = c.rewrite.type === 'replace_prefix_match' ? 'prefix' : 'full';
      const got = effectiveTarget(c.match as { type: 'Exact' | 'PathPrefix'; value: string }, mode, c.rewrite.value, c.request);
      expect(got, c.name).toBe(c.effective);
    }
  });

  it('keeps the target when the path is kept', () => {
    expect(effectiveTarget({ type: 'PathPrefix', value: '/v1' }, 'keep', '', '/v1/a?x=1')).toBe('/v1/a?x=1');
  });
});

describe('rewritePreview', () => {
  it('uses the match value plus /example as the request', () => {
    const form = { ...base(), rewrite: true, pathMode: 'prefix' as const, pathValue: '/orders' };
    expect(rewritePreview(form, { type: 'PathPrefix', value: '/v1/orders' })).toBe('GET /v1/orders/example → /orders/example');
    expect(rewritePreview(form, { type: 'PathPrefix', value: '/' })).toBe('GET /example → /orders/example');
    expect(rewritePreview({ ...form, pathMode: 'full', pathValue: '/health' }, { type: 'Exact', value: '/old' })).toBe(
      'GET /old → /health',
    );
  });

  it('has nothing to show while the value is empty or does not start with a slash', () => {
    for (const pathMode of ['prefix', 'full'] as const) {
      for (const pathValue of ['', 'orders']) {
        expect(rewritePreview({ ...base(), rewrite: true, pathMode, pathValue }, { type: 'PathPrefix', value: '/v1' })).toBeNull();
      }
    }
  });

  it('has nothing to show without a path rewrite', () => {
    expect(rewritePreview(base(), { type: 'PathPrefix', value: '/v1' })).toBeNull();
    expect(rewritePreview({ ...base(), rewrite: true, pathMode: 'keep' }, { type: 'PathPrefix', value: '/v1' })).toBeNull();
  });
});

describe('filtersToForm and filtersFromForm', () => {
  const filters: RouteFilter[] = [
    { type: 'url_rewrite', hostname: 'orders.internal', path: { type: 'replace_prefix_match', value: '/orders' } },
    { type: 'request_header_modifier', set: [{ name: 'x-a', value: '1' }], add: [{ name: 'x-b', value: '2' }], remove: ['x-c'] },
    { type: 'response_header_modifier', remove: ['server'] },
    { type: 'request_query_modifier', set: [{ name: 'Format', value: 'json' }] },
  ];

  it('is blank without filters and writes no filters key back', () => {
    const form = filtersToForm(undefined);
    expect(form).toEqual(base());
    expect(filtersFromForm(form, undefined)).toBeUndefined();
    expect(filtersFromForm(filtersToForm([]), [])).toBeUndefined();
  });

  it('round-trips every shape', () => {
    const form = filtersToForm(filters);
    expect(form.rewrite).toBe(true);
    expect(form.pathMode).toBe('prefix');
    expect(form.requestHeaders.map((r) => [r.op, r.name, r.value])).toEqual([
      ['set', 'x-a', '1'],
      ['add', 'x-b', '2'],
      ['remove', 'x-c', ''],
    ]);
    expect(filtersFromForm(form, filters)).toEqual(filters);
  });

  it('lowercases header names but never query names, and drops values of removals', () => {
    const form = filtersToForm(undefined);
    form.requestHeaders = [
      { op: 'set', name: ' X-Api-Version ', value: '1' },
      { op: 'remove', name: 'X-Debug', value: 'ignored' },
    ];
    form.query = [{ op: 'add', name: 'Trace', value: 'a%20b' }];
    expect(filtersFromForm(form, undefined)).toEqual([
      { type: 'request_header_modifier', set: [{ name: 'x-api-version', value: '1' }], remove: ['x-debug'] },
      { type: 'request_query_modifier', add: [{ name: 'Trace', value: 'a%20b' }] },
    ]);
  });

  it('removes a filter whose editor is emptied and keeps the order and extras of the others', () => {
    const original: RouteFilter[] = [
      { type: 'response_header_modifier', remove: ['server'] },
      { type: 'url_rewrite', hostname: 'a.internal', colour: 'red' } as never,
    ];
    const form = filtersToForm(original);
    form.responseHeaders = [];
    form.hostname = 'b.internal';
    expect(filtersFromForm(form, original)).toEqual([{ type: 'url_rewrite', hostname: 'b.internal', colour: 'red' }]);
    form.rewrite = false;
    expect(filtersFromForm(form, original)).toBeUndefined();
  });

  it('writes a hostname-only or a path-only rewrite', () => {
    const form = filtersToForm(undefined);
    form.rewrite = true;
    form.hostname = ' Orders.Internal ';
    expect(filtersFromForm(form, undefined)).toEqual([{ type: 'url_rewrite', hostname: 'Orders.Internal' }]);
    form.hostname = '';
    form.pathMode = 'full';
    form.pathValue = '/health';
    expect(filtersFromForm(form, undefined)).toEqual([
      { type: 'url_rewrite', path: { type: 'replace_full_path', value: '/health' } },
    ]);
    form.pathMode = 'keep';
    expect(filtersFromForm(form, undefined)).toBeUndefined();
  });
});

describe('filterIssues', () => {
  it('shares the protected lists with the schema and the Rust lists', () => {
    expect(PROTECTED_REQUEST_HEADERS).toHaveLength(16);
    expect(PROTECTED_RESPONSE_HEADERS).toHaveLength(9);
    expect(PROTECTED_REQUEST_HEADERS).toContain('authorization');
    expect(PROTECTED_RESPONSE_HEADERS).not.toContain('authorization');
    expect(MAX_CHANGES).toBe(16);
  });

  it('flags protected names, repeated names and CR or LF, per table and row', () => {
    const form = base();
    form.requestHeaders = [
      { op: 'set', name: 'Authorization', value: 'x' },
      { op: 'set', name: 'x-forwarded-for', value: 'x' },
      { op: 'add', name: 'x-a', value: 'a\r\nx-evil: 1' },
      { op: 'remove', name: 'X-A', value: '' },
    ];
    form.responseHeaders = [
      { op: 'set', name: 'access-control-allow-origin', value: '*' },
      { op: 'set', name: 'authorization', value: 'fine here' },
    ];
    form.query = [
      { op: 'set', name: 'a', value: '1' },
      { op: 'remove', name: 'a', value: '' },
    ];
    expect(filterIssues(form)).toEqual([
      { table: 'requestHeaders', row: 0, message: 'This header is managed by the gateway and cannot be changed here.' },
      { table: 'requestHeaders', row: 1, message: 'This header is managed by the gateway and cannot be changed here.' },
      { table: 'requestHeaders', row: 2, message: 'A value cannot contain a line break.' },
      { table: 'requestHeaders', row: 3, message: 'Each name may appear once in this table.' },
      { table: 'responseHeaders', row: 0, message: 'This header is managed by the gateway and cannot be changed here.' },
      { table: 'query', row: 1, message: 'Each name may appear once in this table.' },
    ]);
    expect(filterIssues(base())).toEqual([]);
  });

  it('flags every spelling of the reserved identity prefix on requests only', () => {
    const form = base();
    form.requestHeaders = [
      { op: 'set', name: 'x-zaaf-auth-consumer', value: 'x' },
      { op: 'set', name: 'X_ZAAF_AUTH_ROLES', value: 'x' },
      { op: 'remove', name: 'x_zaaf_auth', value: '' },
      { op: 'set', name: 'x-zaaf-authx', value: 'x' },
    ];
    form.responseHeaders = [{ op: 'set', name: 'x-zaaf-auth-consumer', value: 'fine here' }];
    expect(filterIssues(form).map((issue) => `${issue.table}:${issue.row}`)).toEqual([
      'requestHeaders:0',
      'requestHeaders:1',
      'requestHeaders:2',
    ]);
  });

  it('flags every row past the 16th in a table', () => {
    const form = base();
    form.responseHeaders = Array.from({ length: 18 }, (_, i) => ({ op: 'set' as const, name: `x-h${i}`, value: '1' }));
    expect(filterIssues(form)).toEqual([
      { table: 'responseHeaders', row: 16, message: 'At most 16 changes.' },
      { table: 'responseHeaders', row: 17, message: 'At most 16 changes.' },
    ]);
    form.responseHeaders = form.responseHeaders.slice(0, 16);
    expect(filterIssues(form)).toEqual([]);
  });
});

describe('fieldForFilterPointer', () => {
  const original: RouteFilter[] = [
    { type: 'response_header_modifier', set: [{ name: 'a', value: '1' }], remove: ['b'] },
    { type: 'url_rewrite', hostname: 'a.internal', path: { type: 'replace_full_path', value: '/x' } },
    { type: 'request_query_modifier', add: [{ name: 'q', value: '1' }] },
  ];
  const route = '/spec/routes/0';
  const row = (op: ChangeRow['op'], name: string): ChangeRow => ({ op, name, value: op === 'remove' ? '' : '1' });
  const formOf = (filters: RouteFilter[] | undefined): FiltersForm => filtersToForm(filters);

  it('maps a pointer to the rewrite field or the table row', () => {
    const form = formOf(original);
    const at = (rest: string) => fieldForFilterPointer(route, `${route}/filters${rest}`, original, form);
    expect(at('/1/hostname')).toEqual({ field: 'hostname' });
    expect(at('/1/path/value')).toEqual({ field: 'pathValue' });
    expect(at('/1/path/type')).toEqual({ field: 'pathMode' });
    expect(at('/1')).toEqual({ field: 'rewrite' });
    expect(at('/0/set/0/name')).toEqual({ table: 'responseHeaders', row: 0 });
    expect(at('/0/remove/0')).toEqual({ table: 'responseHeaders', row: 1 });
    expect(at('/2/add/0/value')).toEqual({ table: 'query', row: 0 });
    expect(at('/0')).toEqual({ table: 'responseHeaders' });
    expect(at('')).toEqual({ field: 'form' });
    expect(fieldForFilterPointer(route, `${route}/id`, original, form)).toBeNull();
  });

  it('does not depend on the order of the rows', () => {
    // Saved as set [b, d], add [c], remove [a]: the pointers count within each operation.
    const saved: RouteFilter[] = [
      { type: 'request_header_modifier', set: [{ name: 'b', value: '1' }, { name: 'd', value: '1' }], add: [{ name: 'c', value: '1' }], remove: ['a'] },
    ];
    const form = base();
    form.requestHeaders = [row('remove', 'a'), row('add', 'c'), row('set', 'b'), row('set', 'd')];
    const at = (rest: string) => fieldForFilterPointer(route, `${route}/filters/0${rest}`, saved, form);
    expect(at('/set/0/value')).toEqual({ table: 'requestHeaders', row: 2 });
    expect(at('/set/1/name')).toEqual({ table: 'requestHeaders', row: 3 });
    expect(at('/add/0/value')).toEqual({ table: 'requestHeaders', row: 1 });
    expect(at('/remove/0')).toEqual({ table: 'requestHeaders', row: 0 });
  });

  it('follows a Set row flipped to Remove', () => {
    // [set a, set b] saved, then row 0 flipped to Remove: /set/0 is now row 1 (b).
    const saved: RouteFilter[] = [{ type: 'request_header_modifier', set: [{ name: 'a', value: '1' }, { name: 'b', value: '1' }] }];
    const form = base();
    form.requestHeaders = [row('remove', 'a'), row('set', 'b')];
    expect(fieldForFilterPointer(route, `${route}/filters/0/set/0/name`, saved, form)).toEqual({ table: 'requestHeaders', row: 1 });
  });

  it('follows an Add row typed after a Set row', () => {
    const saved: RouteFilter[] = [{ type: 'request_query_modifier', set: [{ name: 'a', value: '1' }], add: [{ name: 'b', value: '1' }] }];
    const form = base();
    form.query = [row('set', 'a'), row('add', 'b'), row('set', 'c')];
    expect(fieldForFilterPointer(route, `${route}/filters/0/add/0/value`, saved, form)).toEqual({ table: 'query', row: 1 });
    expect(fieldForFilterPointer(route, `${route}/filters/0/set/1/name`, saved, form)).toEqual({ table: 'query', row: 2 });
  });

  it('falls back to the table when the row is not there, the index is missing or not a number', () => {
    const saved: RouteFilter[] = [{ type: 'request_header_modifier', set: [{ name: 'a', value: '1' }] }];
    const form = base();
    form.requestHeaders = [row('set', 'a')];
    const at = (rest: string) => fieldForFilterPointer(route, `${route}/filters/0${rest}`, saved, form);
    expect(at('/set/1/name')).toEqual({ table: 'requestHeaders' });
    expect(at('/add/0')).toEqual({ table: 'requestHeaders' });
    expect(at('/set')).toEqual({ table: 'requestHeaders' });
    expect(at('/set/x/name')).toEqual({ table: 'requestHeaders' });
    expect(at('/set/-1')).toEqual({ table: 'requestHeaders' });
    expect(at('/set/0.5')).toEqual({ table: 'requestHeaders' });
  });

  it('maps a url_rewrite pointer to /path alone and to a non-numeric filter index', () => {
    const form = formOf(original);
    expect(fieldForFilterPointer(route, `${route}/filters/1/path`, original, form)).toEqual({ field: 'pathValue' });
    expect(fieldForFilterPointer(route, `${route}/filters/x/hostname`, original, form)).toEqual({ field: 'form' });
    expect(fieldForFilterPointer(route, `${route}/filters/9/set/0`, original, form)).toEqual({ field: 'form' });
  });
});

describe('a filter of an unknown type', () => {
  const alien = { type: 'body_transform', mode: 'x' } as unknown as RouteFilter;
  const proto = { type: 'toString' } as unknown as RouteFilter;

  it('is not mistaken for a query modifier and passes through untouched', () => {
    const original: RouteFilter[] = [
      { type: 'request_query_modifier', set: [{ name: 'a', value: '1' }] },
      alien,
      proto,
    ];
    const form = filtersToForm(original);
    expect(form.query.map((r) => r.name)).toEqual(['a']);
    const out = filtersFromForm(form, original);
    expect(out).toEqual(original);
    expect(out).not.toContain(undefined);
    form.query = [];
    expect(filtersFromForm(form, original)).toEqual([alien, proto]);
  });

  it('maps its pointers to the whole form', () => {
    const original = [alien];
    expect(fieldForFilterPointer('/r', '/r/filters/0/set/0/name', original, blankFiltersForm())).toEqual({ field: 'form' });
    expect(fieldForFilterPointer('/r', '/r/filters/0', [proto], blankFiltersForm())).toEqual({ field: 'form' });
  });
});
