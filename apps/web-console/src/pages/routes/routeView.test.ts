import { describe, expect, it } from 'vitest';
import type { Route } from '../../contract/native-config';
import { loadExampleConfig } from '../../draft/example';
import { filterRoutes, matchSummary, routeMethods } from './routeView';

const echo = loadExampleConfig().spec.routes[0]!;
const health: Route = {
  ...echo,
  id: 'health',
  hostnames: ['status.localhost'],
  matches: [{ path: { type: 'Exact', value: '/healthz' }, methods: ['HEAD'] }],
};

describe('routeView', () => {
  it('summarises prefix and exact matches', () => {
    expect(matchSummary(echo.matches[0])).toBe('prefix /api');
    expect(matchSummary(health.matches[0])).toBe('= /healthz');
  });

  it('lists distinct methods', () => {
    expect(routeMethods(echo)).toEqual(['GET', 'POST']);
  });

  it('filters by text across id, hostname and path', () => {
    expect(filterRoutes([echo, health], 'STATUS', '').map((r) => r.id)).toEqual(['health']);
    expect(filterRoutes([echo, health], '/api', '').map((r) => r.id)).toEqual(['echo-route']);
  });

  it('filters by method', () => {
    expect(filterRoutes([echo, health], '', 'HEAD').map((r) => r.id)).toEqual(['health']);
    expect(filterRoutes([echo, health], '', '').length).toBe(2);
  });
});
