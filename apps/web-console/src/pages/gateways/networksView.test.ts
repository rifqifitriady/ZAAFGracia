import { describe, expect, it } from 'vitest';
import { sampleNetworks } from './fixtures/networks';
import { countByState, filterNetworks, sortNetworks } from './networksView';

describe('networks view model', () => {
  it('counts networks per state', () => {
    expect(countByState(sampleNetworks)).toEqual({ all: 24, ready: 15, initializing: 6, terminating: 3 });
  });

  it('has 20 to 30 networks with unique IDs and names, and every state, provider and a network without a transit gateway', () => {
    expect(sampleNetworks.length).toBeGreaterThanOrEqual(20);
    expect(sampleNetworks.length).toBeLessThanOrEqual(30);
    expect(new Set(sampleNetworks.map((n) => n.id)).size).toBe(sampleNetworks.length);
    expect(new Set(sampleNetworks.map((n) => n.name)).size).toBe(sampleNetworks.length);
    expect(new Set(sampleNetworks.map((n) => n.state))).toEqual(new Set(['ready', 'initializing', 'terminating']));
    expect(new Set(sampleNetworks.map((n) => n.provider)).size).toBeGreaterThanOrEqual(4);
    expect(sampleNetworks.some((n) => n.transitGateway === null)).toBe(true);
    expect(sampleNetworks.some((n) => n.transitGateway !== null)).toBe(true);
    // A network that is still starting runs no gateway yet.
    for (const n of sampleNetworks.filter((n) => n.state === 'initializing')) expect(n.gateways).toBe(0);
  });

  it('filters by state and by text across name, region, CIDR, zones and transit gateway', () => {
    expect(filterNetworks(sampleNetworks, '', 'ready').map((n) => n.name)).toEqual([
      'default',
      'payments-eu',
      'analytics-au',
      'edge-tokyo',
      'edge-frankfurt',
      'edge-virginia',
      'edge-oregon',
      'checkout-us',
      'identity-eu',
      'partners-sg',
      'data-lake-au',
      'mobile-api-br',
      'mobile-api-in',
      'billing-ca',
      'logistics-za',
    ]);
    expect(filterNetworks(sampleNetworks, 'FRANKFURT', 'all').map((n) => n.name)).toEqual(['payments-eu', 'edge-frankfurt']);
    expect(filterNetworks(sampleNetworks, '172.16', 'all').map((n) => n.name)).toEqual(['staging-us', 'canary-us']);
    expect(filterNetworks(sampleNetworks, 'apne1-az2', 'all').map((n) => n.name)).toEqual(['default', 'edge-tokyo']);
    expect(filterNetworks(sampleNetworks, 'tgw-apac', 'all').map((n) => n.name)).toEqual([
      'analytics-au',
      'edge-tokyo',
      'partners-sg',
      'data-lake-au',
      'dr-osaka',
    ]);
    expect(filterNetworks(sampleNetworks, 'tgw-apac', 'initializing').map((n) => n.name)).toEqual(['dr-osaka']);
    expect(filterNetworks(sampleNetworks, 'sandbox', 'ready')).toEqual([]);
    expect(filterNetworks(sampleNetworks, 'sandbox', 'initializing').map((n) => n.name)).toEqual(['sandbox']);
  });

  it('sorts by text and by number, both ways, keeping ties in order', () => {
    expect(sortNetworks(sampleNetworks, 'name', 'asc').map((n) => n.name)[0]).toBe('analytics-au');
    expect(sortNetworks(sampleNetworks, 'name', 'desc').map((n) => n.name)[0]).toBe('staging-us');
    expect(sortNetworks(sampleNetworks, 'gateways', 'desc').map((n) => n.gateways)).toEqual([
      6, 5, 4, 4, 3, 3, 3, 2, 2, 2, 2, 2, 2, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0,
    ]);
    const zeroes = sortNetworks(sampleNetworks, 'gateways', 'asc').filter((n) => n.gateways === 0).map((n) => n.name);
    expect(zeroes).toEqual(['staging-us', 'sandbox', 'canary-eu', 'canary-us', 'perf-lab', 'dr-osaka', 'poc-london']);
    expect(sortNetworks(sampleNetworks, 'zones', 'desc')[0]!.zones.length).toBe(3);
    expect(sortNetworks(sampleNetworks, 'cidr', 'asc')[0]!.cidr).toBe('10.0.0.0/16');
  });
});
