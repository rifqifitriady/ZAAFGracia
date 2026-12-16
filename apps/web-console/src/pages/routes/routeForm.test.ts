import { describe, expect, it } from 'vitest';
import type { Route } from '../../contract/native-config';
import { loadExampleConfig } from '../../draft/example';
import { checkSchema } from '../../schema/schemaCheck';
import { blankFiltersForm } from './filtersForm';
import { draftWithRoute, fieldForPointer, fromForm, isWholeNumber, newRoute, toForm, type RouteForm } from './routeForm';

const config = loadExampleConfig();
const echo = config.spec.routes[0]!;

describe('routeForm', () => {
  it('round-trips a route through the form unchanged', () => {
    expect(fromForm(toForm(echo), echo)).toEqual(echo);
  });

  it('keeps extra matches, extra backend refs and optional fields', () => {
    const rich: Route = {
      ...echo,
      total_timeout_ms: 2000,
      matches: [...echo.matches, { path: { type: 'Exact', value: '/v2' }, methods: ['PUT'] }],
      action: { type: 'forward', backend_refs: [...echo.action.backend_refs, { backend_id: 'other', weight: 3 }] },
    };
    const form = { ...toForm(rich), pathValue: '/v1' };
    const result = fromForm(form, rich);
    expect(result.matches[0]!.path.value).toBe('/v1');
    expect(result.matches[1]).toEqual(rich.matches[1]);
    expect(result.action.backend_refs[1]).toEqual({ backend_id: 'other', weight: 3 });
    expect(result.total_timeout_ms).toBe(2000);
  });

  it('splits hostnames by line and orders methods canonically', () => {
    const form: RouteForm = { ...toForm(echo), hostnames: ' a.localhost \n\n b.localhost ', methods: ['POST', 'GET'] };
    const result = fromForm(form, echo);
    expect(result.hostnames).toEqual(['a.localhost', 'b.localhost']);
    expect(result.matches[0]!.methods).toEqual(['GET', 'POST']);
  });

  it('a new route is schema-invalid only because of its empty ID and hostnames', () => {
    const route = newRoute(config);
    const pointers = checkSchema(draftWithRoute(config, null, route)).map((i) => i.pointer);
    expect(pointers).toEqual(['/spec/routes/1/id', '/spec/routes/1/hostnames']);
  });

  it('maps schema pointers to form fields', () => {
    const base = '/spec/routes/1';
    expect(fieldForPointer(base, '/spec/routes/1/id')).toBe('id');
    expect(fieldForPointer(base, '/spec/routes/1/hostnames/0')).toBe('hostnames');
    expect(fieldForPointer(base, '/spec/routes/1/matches/0/path/value')).toBe('pathValue');
    expect(fieldForPointer(base, '/spec/routes/1/matches/0/methods')).toBe('methods');
    expect(fieldForPointer(base, '/spec/routes/1/action/backend_refs/0/weight')).toBe('weight');
    expect(fieldForPointer(base, '/spec/routes/1/policy_ids/0')).toBe('policyIds');
    expect(fieldForPointer(base, '/spec/routes/1/plugin_ids')).toBe('form');
  });

  it('accepts only whole decimal integers as a weight', () => {
    expect(isWholeNumber('3')).toBe(true);
    expect(isWholeNumber('0')).toBe(true);
    for (const bad of ['1.5', '2abc', '', ' ', '-1', '+1', '1e3', ' 3', '0x10']) expect(isWholeNumber(bad)).toBe(false);
  });

  it('maps a valid weight and never coerces an invalid one', () => {
    expect(fromForm({ ...toForm(echo), weight: '3' }, echo).action.backend_refs[0]!.weight).toBe(3);
    // An invalid weight leaves the original value in place; the editor blocks saving it.
    expect(fromForm({ ...toForm(echo), weight: '1.5' }, echo).action.backend_refs[0]!.weight).toBe(
      echo.action.backend_refs[0]!.weight,
    );
  });
  it('never writes a filters key for a route without filters, and drops it when the last change is removed', () => {
    expect('filters' in fromForm(toForm(echo), echo)).toBe(false);
    const withFilters: Route = {
      ...echo,
      filters: [{ type: 'url_rewrite', hostname: 'orders.internal' }],
    };
    const form = toForm(withFilters);
    expect(form.filters.hostname).toBe('orders.internal');
    expect(fromForm(form, withFilters)).toEqual(withFilters);
    const cleared = fromForm({ ...form, filters: blankFiltersForm() }, withFilters);
    expect('filters' in cleared).toBe(false);
  });

  it('writes the filters the form describes', () => {
    const form: RouteForm = {
      ...toForm(echo),
      filters: { ...blankFiltersForm(), rewrite: true, pathMode: 'prefix', pathValue: '/orders' },
    };
    expect(fromForm(form, echo).filters).toEqual([
      { type: 'url_rewrite', path: { type: 'replace_prefix_match', value: '/orders' } },
    ]);
  });

  it('maps a pointer under filters to the filters field', () => {
    expect(fieldForPointer('/spec/routes/0', '/spec/routes/0/filters/1/set/0/name')).toBe('filters');
  });
});
