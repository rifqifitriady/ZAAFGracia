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

describe('gateways menu paths', () => {
  it('keeps the old /gateways URL and nests the four areas under it', async () => {
    const p = await import('./paths');
    expect([p.gatewaysPath, p.apiGatewayPath, p.eventGatewayPath, p.aiGatewayPath, p.networksPath]).toEqual([
      '/gateways',
      '/gateways/api-gateway',
      '/gateways/event-gateway',
      '/gateways/ai-gateway',
      '/gateways/networks',
    ]);
    expect(p.apiGatewayDetailPath('a/b')).toBe('/gateways/api-gateway/a%2Fb');
    expect(p.virtualClusterPath('vc 1')).toBe('/gateways/event-gateway/virtual-clusters/vc%201');
  });
});
