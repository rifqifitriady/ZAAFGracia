import { describe, expect, it } from 'vitest';
import { isReservedId, policyEditPath, routeEditPath, routePath, upstreamEditPath } from './paths';

describe('paths', () => {
  it('encodes IDs so separators and URL metacharacters stay inside one segment', () => {
    expect(routePath('orders/v1')).toBe('/routes/orders%2Fv1');
    expect(routeEditPath('a?b#c%d')).toBe('/routes/a%3Fb%23c%25d/edit');
    expect(upstreamEditPath('up stream')).toBe('/upstreams/up%20stream/edit');
    expect(policyEditPath('p/1')).toBe('/policies/p%2F1/edit');
  });

  it('leaves ordinary IDs readable', () => {
    expect(routePath('echo-route')).toBe('/routes/echo-route');
  });

  it('reserves "new" in any case, ignoring surrounding spaces', () => {
    expect(isReservedId('new')).toBe(true);
    expect(isReservedId('New')).toBe(true);
    expect(isReservedId(' NEW ')).toBe(true);
    expect(isReservedId('news')).toBe(false);
    expect(isReservedId('')).toBe(false);
  });
});
