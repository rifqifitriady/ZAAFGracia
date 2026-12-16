/**
 * SAMPLE DATA for the Event Gateway pages. This product has no event gateway backend, so nothing here is
 * real: every ID, name, address and date is invented to preview the layout.
 */
export type ClusterStatus = 'online' | 'degraded' | 'offline';
export type Authentication = 'anonymous' | 'sasl-plain' | 'oauth-bearer';
export type AclMode = 'passthrough' | 'enforce';

export interface SampleBackendCluster {
  id: string;
  name: string;
  status: ClusterStatus;
  brokers: number;
  bootstrapServers: string[];
}

export interface SamplePolicy {
  id: string;
  name: string;
  type: string;
  enabled: boolean;
}

export interface SampleVirtualCluster {
  id: string;
  name: string;
  description: string | null;
  backendClusterId: string;
  dnsLabel: string;
  authentication: Authentication;
  aclMode: AclMode;
  labels: string[];
  /** ISO 8601, UTC. */
  createdAt: string;
  updatedAt: string;
  policies: SamplePolicy[];
}

export const sampleEventGateway = {
  id: '0e5c1f6e-4b1a-4c52-9d0a-5f3b7a1c2d90',
  name: 'sample-event-gateway',
  description: 'A sample event gateway used to preview this page.',
  labels: ['env:demo', 'team:platform'],
  createdAt: '2026-10-14T09:20:00Z',
  listeners: 2,
};

export const sampleBackendClusters: SampleBackendCluster[] = [
  {
    id: 'bc-default',
    name: 'primary_backend_cluster',
    status: 'online',
    brokers: 3,
    bootstrapServers: ['broker-1.sample.internal:9092', 'broker-2.sample.internal:9092', 'broker-3.sample.internal:9092'],
  },
  {
    id: 'bc-analytics',
    name: 'reporting_backend_cluster',
    status: 'degraded',
    brokers: 5,
    bootstrapServers: ['analytics-1.sample.internal:9092', 'analytics-2.sample.internal:9092'],
  },
];

export const sampleVirtualClusters: SampleVirtualCluster[] = [
  {
    id: '5b8e2f14-3c70-4d96-8a1e-c4f7d02a9b35',
    name: 'sample_virtual_cluster',
    description: null,
    backendClusterId: 'bc-default',
    dnsLabel: 'vc-sample',
    authentication: 'anonymous',
    aclMode: 'passthrough',
    labels: [],
    createdAt: '2026-10-14T09:20:00Z',
    updatedAt: '2026-10-14T09:20:00Z',
    policies: [],
  },
  {
    id: '7c1d9e30-48ab-4f52-b6e3-0a95d1f8e247',
    name: 'checkout_virtual_cluster',
    description: 'Checkout events for the shop services.',
    backendClusterId: 'bc-default',
    dnsLabel: 'checkout',
    authentication: 'sasl-plain',
    aclMode: 'enforce',
    labels: ['team:checkout'],
    createdAt: '2026-10-19T10:12:00Z',
    updatedAt: '2026-11-27T14:45:00Z',
    policies: [
      { id: 'pol-1', name: 'redact-card-numbers', type: 'Field redaction', enabled: true },
      { id: 'pol-2', name: 'topic-prefix-checkout', type: 'Topic rewrite', enabled: true },
      { id: 'pol-3', name: 'limit-produce-rate', type: 'Rate limit', enabled: false },
    ],
  },
  {
    id: 'a2f46b87-19d3-4c0e-9b75-e8130c6d54fa',
    name: 'telemetry_virtual_cluster',
    description: 'A stream of service metrics for reporting consumers.',
    backendClusterId: 'bc-analytics',
    dnsLabel: 'telemetry',
    authentication: 'oauth-bearer',
    aclMode: 'enforce',
    labels: ['team:data', 'tier:internal'],
    createdAt: '2026-11-02T07:00:00Z',
    updatedAt: '2026-11-12T09:30:00Z',
    policies: [{ id: 'pol-4', name: 'consume-only', type: 'ACL', enabled: true }],
  },
];
