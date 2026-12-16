import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../../draft/example';
import { runtimeResponse } from '../../test/fakeApi';
import { apiGatewayRows, filterGatewayRows, gatewayRouteId } from './apiGateways';

describe('apiGatewayRows', () => {
  it('builds one row from the draft: name, services, analytics and derived labels', () => {
    const rows = apiGatewayRows(loadExampleConfig(), null);
    expect(rows).toEqual([
      {
        id: 'standalone-demo',
        name: 'standalone-demo',
        deployment: 'self-managed',
        source: 'file',
        nodes: null,
        services: 1,
        analytics: true,
        labels: ['log:info', 'protocol:HTTP'],
      },
    ]);
  });

  it('counts the data plane node only from a runtime answer', () => {
    expect(apiGatewayRows(loadExampleConfig(), runtimeResponse().runtime)[0]!.nodes).toBe(1);
    expect(apiGatewayRows(loadExampleConfig(), runtimeResponse({ reachable: false, status: null }).runtime)[0]!.nodes).toBe(0);
  });

  it('reads no metrics address as no analytics, and lists each listener protocol once', () => {
    const draft = loadExampleConfig();
    draft.spec.telemetry.metrics_address = '';
    draft.spec.listeners.push({ id: 'https', address: '0.0.0.0:8443', protocol: 'HTTPS', http2: true }, { id: 'h2', address: '0.0.0.0:8444', protocol: 'HTTPS', http2: true });
    const row = apiGatewayRows(draft, null)[0]!;
    expect(row.analytics).toBe(false);
    expect(row.labels).toEqual(['log:info', 'protocol:HTTP', 'protocol:HTTPS']);
  });
});

describe('gatewayRouteId', () => {
  it('is the name itself when it can be a URL segment', () => {
    expect(gatewayRouteId('standalone-demo')).toBe('standalone-demo');
    expect(gatewayRouteId('a/b')).toBe('a/b');
  });
  it('falls back to "unnamed" for a name that is empty or would not survive in a URL', () => {
    for (const name of ['', '   ', '.', '..']) expect(gatewayRouteId(name)).toBe('unnamed');
  });
  it('gives the row of an unnamed draft a visible name and a route ID that the detail page accepts', () => {
    const draft = loadExampleConfig();
    draft.metadata.name = '';
    expect(apiGatewayRows(draft, null)[0]).toMatchObject({ id: 'unnamed', name: '(unnamed)' });
  });
});

describe('filterGatewayRows', () => {
  const rows = apiGatewayRows(loadExampleConfig(), null);
  it('matches the name or ID case-insensitively', () => {
    expect(filterGatewayRows(rows, 'STAND', 'all')).toHaveLength(1);
    expect(filterGatewayRows(rows, 'nothing', 'all')).toHaveLength(0);
  });
  it('filters by deployment type', () => {
    expect(filterGatewayRows(rows, '', 'self-managed')).toHaveLength(1);
    expect(filterGatewayRows(rows, '', 'other')).toHaveLength(0);
  });
});
