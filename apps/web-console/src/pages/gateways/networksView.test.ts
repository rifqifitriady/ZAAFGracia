import { describe, expect, it } from 'vitest';
import { sampleNetworks } from './fixtures/networks';
import { countByState, filterNetworks, sortNetworks } from './networksView';

describe('networks view model', () => {
  it('counts networks per state', () => {
    expect(countByState(sampleNetworks)).toEqual({ all: 6, ready: 3, initializing: 2, terminating: 1 });
  });

  it('filters by state and by text across name, region, CIDR, zones and transit gateway', () => {
    expect(filterNetworks(sampleNetworks, '', 'ready').map((n) => n.name)).toEqual(['default', 'payments-eu', 'analytics-au']);
    expect(filterNetworks(sampleNetworks, 'FRANKFURT', 'all').map((n) => n.name)).toEqual(['payments-eu']);
    expect(filterNetworks(sampleNetworks, '172.16', 'all').map((n) => n.name)).toEqual(['staging-us']);
    expect(filterNetworks(sampleNetworks, 'apne1-az2', 'all').map((n) => n.name)).toEqual(['default']);
    expect(filterNetworks(sampleNetworks, 'tgw-apac', 'all').map((n) => n.name)).toEqual(['analytics-au']);
    expect(filterNetworks(sampleNetworks, 'sandbox', 'ready')).toEqual([]);
  });

  it('sorts by text and by number, both ways, keeping ties in order', () => {
    expect(sortNetworks(sampleNetworks, 'name', 'asc').map((n) => n.name)[0]).toBe('analytics-au');
    expect(sortNetworks(sampleNetworks, 'name', 'desc').map((n) => n.name)[0]).toBe('staging-us');
    expect(sortNetworks(sampleNetworks, 'gateways', 'desc').map((n) => n.gateways)).toEqual([5, 3, 2, 1, 0, 0]);
    const zeroes = sortNetworks(sampleNetworks, 'gateways', 'asc').filter((n) => n.gateways === 0).map((n) => n.name);
    expect(zeroes).toEqual(['staging-us', 'sandbox']);
  });
});
