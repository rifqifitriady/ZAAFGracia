import { describe, expect, it } from 'vitest';
import { formatSampleTime, filterVirtualClusters } from './eventGatewayView';
import { sampleBackendClusters, sampleVirtualClusters } from './fixtures/eventGateway';

const backendName = (id: string) => sampleBackendClusters.find((b) => b.id === id)?.name ?? '';

describe('event gateway view model', () => {
  it('filters by text across name, DNS label, description, backend cluster and labels', () => {
    const names = (q: string, a: Parameters<typeof filterVirtualClusters>[2] = 'all') =>
      filterVirtualClusters(sampleVirtualClusters, q, a, backendName).map((c) => c.name);
    expect(names('CHECKOUT')).toEqual(['checkout_virtual_cluster']);
    expect(names('reporting_backend')).toEqual(['telemetry_virtual_cluster']);
    expect(names('team:data')).toEqual(['telemetry_virtual_cluster']);
    expect(names('shop')).toEqual(['checkout_virtual_cluster']);
    expect(names('zzz')).toEqual([]);
  });

  it('filters by authentication strategy and combines it with the text', () => {
    expect(filterVirtualClusters(sampleVirtualClusters, '', 'anonymous', backendName)).toHaveLength(1);
    expect(filterVirtualClusters(sampleVirtualClusters, 'checkout', 'oauth-bearer', backendName)).toHaveLength(0);
  });

  it('writes a sample time in UTC', () => {
    expect(formatSampleTime('2026-10-14T09:20:00Z', 'en-GB')).toBe('14 Oct 2026, 09:20 UTC');
  });
});
