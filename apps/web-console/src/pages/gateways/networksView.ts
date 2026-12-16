import type { NetworkState, SampleNetwork } from './fixtures/networks';

export type NetworkStateFilter = 'all' | NetworkState;
export type NetworkSortKey = 'name' | 'gateways' | 'provider' | 'region' | 'cidr' | 'zones';
export type SortDirection = 'asc' | 'desc';

/** Filter text matches name, provider, region, CIDR, zones and transit gateway (case-insensitive). */
export function filterNetworks(networks: SampleNetwork[], query: string, state: NetworkStateFilter): SampleNetwork[] {
  const needle = query.trim().toLowerCase();
  return networks.filter((network) => {
    if (state !== 'all' && network.state !== state) return false;
    if (needle === '') return true;
    return [network.name, network.provider, network.region, network.cidr, ...network.zones, network.transitGateway ?? '']
      .join(' ')
      .toLowerCase()
      .includes(needle);
  });
}

const sortValue = (network: SampleNetwork, key: NetworkSortKey): string | number =>
  key === 'gateways' ? network.gateways : key === 'zones' ? network.zones.length : network[key].toLowerCase();

/** A sorted copy; ties keep their original order. */
export function sortNetworks(networks: SampleNetwork[], key: NetworkSortKey, direction: SortDirection): SampleNetwork[] {
  const sign = direction === 'asc' ? 1 : -1;
  return networks
    .map((network, index) => ({ network, index }))
    .sort((a, b) => {
      const x = sortValue(a.network, key);
      const y = sortValue(b.network, key);
      return (x < y ? -1 : x > y ? 1 : 0) * sign || a.index - b.index;
    })
    .map(({ network }) => network);
}

export function countByState(networks: SampleNetwork[]): Record<NetworkStateFilter, number> {
  return {
    all: networks.length,
    ready: networks.filter((n) => n.state === 'ready').length,
    initializing: networks.filter((n) => n.state === 'initializing').length,
    terminating: networks.filter((n) => n.state === 'terminating').length,
  };
}
