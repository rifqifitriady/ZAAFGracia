/**
 * SAMPLE DATA for the Networks page. This product has no network service, so nothing here is real: the
 * names, regions and ranges are invented to preview the layout.
 */
export type NetworkState = 'ready' | 'initializing' | 'terminating';

export interface SampleNetwork {
  id: string;
  name: string;
  state: NetworkState;
  /** Gateways running in this network. */
  gateways: number;
  provider: string;
  region: string;
  cidr: string;
  zones: string[];
  /** Name of the attached transit gateway; null when there is none. */
  transitGateway: string | null;
}

/** One network; the long rows of the sample list stay on a single line. */
const net = (
  id: string,
  name: string,
  state: NetworkState,
  gateways: number,
  provider: string,
  region: string,
  cidr: string,
  zones: string[],
  transitGateway: string | null,
): SampleNetwork => ({ id, name, state, gateways, provider, region, cidr, zones, transitGateway });

export const sampleNetworks: SampleNetwork[] = [
  {
    id: 'net-0a1',
    name: 'default',
    state: 'ready',
    gateways: 3,
    provider: 'Provider A',
    region: 'Asia Pacific (Tokyo)',
    cidr: '10.0.0.0/16',
    zones: ['apne1-az1', 'apne1-az2', 'apne1-az4'],
    transitGateway: null,
  },
  {
    id: 'net-0b2',
    name: 'payments-eu',
    state: 'ready',
    gateways: 2,
    provider: 'Provider A',
    region: 'Europe (Frankfurt)',
    cidr: '10.20.0.0/16',
    zones: ['euc1-az1', 'euc1-az2'],
    transitGateway: 'tgw-eu-core',
  },
  {
    id: 'net-0c3',
    name: 'staging-us',
    state: 'initializing',
    gateways: 0,
    provider: 'Provider B',
    region: 'US East (Virginia)',
    cidr: '172.16.0.0/20',
    zones: ['use1-az1', 'use1-az2', 'use1-az3'],
    transitGateway: null,
  },
  {
    id: 'net-0d4',
    name: 'legacy-sg',
    state: 'terminating',
    gateways: 1,
    provider: 'Provider B',
    region: 'Asia Pacific (Singapore)',
    cidr: '192.168.0.0/24',
    zones: ['apse1-az1'],
    transitGateway: null,
  },
  {
    id: 'net-0e5',
    name: 'analytics-au',
    state: 'ready',
    gateways: 5,
    provider: 'Provider C',
    region: 'Asia Pacific (Sydney)',
    cidr: '10.40.0.0/16',
    zones: ['apse2-az1', 'apse2-az2', 'apse2-az3'],
    transitGateway: 'tgw-apac-hub',
  },
  {
    id: 'net-0f6',
    name: 'sandbox',
    state: 'initializing',
    gateways: 0,
    provider: 'Provider C',
    region: 'Europe (Ireland)',
    cidr: '10.50.0.0/22',
    zones: ['euw1-az1', 'euw1-az2'],
    transitGateway: null,
  },
  net('net-0g7', 'edge-tokyo', 'ready', 4, 'Provider A', 'Asia Pacific (Tokyo)', '10.1.0.0/20', ['apne1-az1', 'apne1-az2'], 'tgw-apac-hub'),
  net('net-0h8', 'edge-frankfurt', 'ready', 3, 'Provider A', 'Europe (Frankfurt)', '10.21.0.0/20', ['euc1-az1', 'euc1-az3'], 'tgw-eu-core'),
  net('net-0i9', 'edge-virginia', 'ready', 6, 'Provider B', 'US East (Virginia)', '10.60.0.0/16', ['use1-az1', 'use1-az2', 'use1-az4'], 'tgw-us-east'),
  net('net-0j0', 'edge-oregon', 'ready', 2, 'Provider B', 'US West (Oregon)', '10.61.0.0/16', ['usw2-az1', 'usw2-az2'], null),
  net('net-0k1', 'checkout-us', 'ready', 4, 'Provider B', 'US East (Ohio)', '10.62.0.0/18', ['use2-az1', 'use2-az2'], 'tgw-us-east'),
  net('net-0l2', 'identity-eu', 'ready', 2, 'Provider A', 'Europe (Paris)', '10.22.0.0/22', ['euw3-az1', 'euw3-az2'], null),
  net('net-0m3', 'partners-sg', 'ready', 1, 'Provider C', 'Asia Pacific (Singapore)', '10.41.0.0/24', ['apse1-az1', 'apse1-az2'], 'tgw-apac-hub'),
  net('net-0n4', 'data-lake-au', 'ready', 3, 'Provider C', 'Asia Pacific (Sydney)', '10.42.0.0/16', ['apse2-az1', 'apse2-az2'], 'tgw-apac-hub'),
  net('net-0o5', 'mobile-api-br', 'ready', 2, 'Provider D', 'South America (Sao Paulo)', '10.80.0.0/20', ['sae1-az1', 'sae1-az2', 'sae1-az3'], null),
  net('net-0p6', 'mobile-api-in', 'ready', 2, 'Provider D', 'Asia Pacific (Mumbai)', '10.81.0.0/20', ['aps1-az1', 'aps1-az2'], null),
  net('net-0q7', 'canary-eu', 'initializing', 0, 'Provider A', 'Europe (Stockholm)', '10.23.0.0/24', ['eun1-az1'], null),
  net('net-0r8', 'canary-us', 'initializing', 0, 'Provider B', 'US East (Virginia)', '172.16.32.0/22', ['use1-az5', 'use1-az6'], null),
  net('net-0s9', 'perf-lab', 'initializing', 0, 'Provider C', 'Asia Pacific (Seoul)', '10.43.0.0/23', ['apne2-az1', 'apne2-az3'], null),
  net('net-0t0', 'dr-osaka', 'initializing', 0, 'Provider A', 'Asia Pacific (Osaka)', '10.2.0.0/20', ['apne3-az1', 'apne3-az2'], 'tgw-apac-hub'),
  net('net-0u1', 'old-staging', 'terminating', 1, 'Provider B', 'US East (Virginia)', '192.168.16.0/24', ['use1-az2'], null),
  net('net-0v2', 'poc-london', 'terminating', 0, 'Provider A', 'Europe (London)', '192.168.32.0/24', ['euw2-az1'], null),
  net('net-0w3', 'billing-ca', 'ready', 2, 'Provider B', 'Canada (Central)', '10.63.0.0/22', ['cac1-az1', 'cac1-az2'], null),
  net('net-0x4', 'logistics-za', 'ready', 1, 'Provider D', 'Africa (Cape Town)', '10.82.0.0/22', ['afs1-az1', 'afs1-az2'], null),
];
