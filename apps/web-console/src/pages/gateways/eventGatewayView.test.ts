import { describe, expect, it } from 'vitest';
import { formatSampleTime, filterVirtualClusters } from './eventGatewayView';
import { sampleBackendClusters, sampleVirtualClusters } from './fixtures/eventGateway';

const backendName = (id: string) => sampleBackendClusters.find((b) => b.id === id)?.name ?? '';

describe('event gateway view model', () => {
  it('filters by text across name, DNS label, description, backend cluster and labels', () => {
    const names = (q: string, a: Parameters<typeof filterVirtualClusters>[2] = 'all') =>
      filterVirtualClusters(sampleVirtualClusters, q, a, backendName).map((c) => c.name);
    expect(names('CHECKOUT')).toEqual(['checkout_virtual_cluster']);
    expect(names('reporting_backend')).toEqual(['telemetry_virtual_cluster', 'clickstream_virtual_cluster', 'etl_staging_virtual_cluster']);
    expect(names('team:data')).toEqual([
      'telemetry_virtual_cluster',
      'recommendations_virtual_cluster',
      'clickstream_virtual_cluster',
      'etl_staging_virtual_cluster',
    ]);
    expect(names('pii:yes')).toEqual(['user_profiles_virtual_cluster', 'support_tickets_virtual_cluster']);
    expect(names('MESSAGING_BACKEND')).toEqual([
      'notifications_virtual_cluster',
      'email_events_virtual_cluster',
      'sms_events_virtual_cluster',
    ]);
    expect(names('shop')).toEqual(['checkout_virtual_cluster']);
    expect(names('zzz')).toEqual([]);
  });

  it('filters by authentication strategy and combines it with the text', () => {
    const count = (q: string, a: Parameters<typeof filterVirtualClusters>[2]) =>
      filterVirtualClusters(sampleVirtualClusters, q, a, backendName).length;
    expect(count('', 'anonymous')).toBe(4);
    expect(count('', 'sasl-plain')).toBe(13);
    expect(count('', 'oauth-bearer')).toBe(10);
    expect(count('', 'all')).toBe(27);
    expect(count('checkout', 'oauth-bearer')).toBe(0);
    expect(count('team:messaging', 'oauth-bearer')).toBe(1);
  });

  it('has 20 to 30 virtual clusters with unique IDs, names, DNS labels and policy IDs, each on an existing backend cluster', () => {
    expect(sampleVirtualClusters.length).toBeGreaterThanOrEqual(20);
    expect(sampleVirtualClusters.length).toBeLessThanOrEqual(30);
    expect(sampleBackendClusters.length).toBeGreaterThanOrEqual(6);
    for (const pick of [(c: (typeof sampleVirtualClusters)[number]) => c.id, (c: (typeof sampleVirtualClusters)[number]) => c.name, (c: (typeof sampleVirtualClusters)[number]) => c.dnsLabel]) {
      expect(new Set(sampleVirtualClusters.map(pick)).size).toBe(sampleVirtualClusters.length);
    }
    const policyIds = sampleVirtualClusters.flatMap((c) => c.policies.map((p) => p.id));
    expect(new Set(policyIds).size).toBe(policyIds.length);
    const backends = new Set(sampleBackendClusters.map((b) => b.id));
    expect(new Set(sampleBackendClusters.map((b) => b.name)).size).toBe(sampleBackendClusters.length);
    for (const c of sampleVirtualClusters) expect(backends.has(c.backendClusterId), c.name).toBe(true);
    // The states the page draws all appear: every status, both ACL modes, a cluster without a description or policies, a disabled policy.
    expect(new Set(sampleBackendClusters.map((b) => b.status))).toEqual(new Set(['online', 'degraded', 'offline']));
    expect(new Set(sampleVirtualClusters.map((c) => c.aclMode))).toEqual(new Set(['passthrough', 'enforce']));
    expect(sampleVirtualClusters.some((c) => c.description === null)).toBe(true);
    expect(sampleVirtualClusters.some((c) => c.policies.length === 0)).toBe(true);
    expect(sampleVirtualClusters.some((c) => c.policies.some((p) => !p.enabled))).toBe(true);
    for (const c of sampleVirtualClusters) expect(c.updatedAt >= c.createdAt, c.name).toBe(true);
  });

  it('writes a sample time in UTC', () => {
    expect(formatSampleTime('2026-10-14T09:20:00Z', 'en-GB')).toBe('14 Oct 2026, 09:20 UTC');
  });
});
