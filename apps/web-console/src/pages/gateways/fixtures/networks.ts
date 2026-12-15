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
];
