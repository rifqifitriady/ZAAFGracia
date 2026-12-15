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
  createdAt: '2025-11-06T08:34:00Z',
  listeners: 2,
};

export const sampleBackendClusters: SampleBackendCluster[] = [
  {
    id: 'bc-default',
    name: 'default_backend_cluster',
    status: 'online',
    brokers: 3,
    bootstrapServers: ['broker-1.sample.internal:9092', 'broker-2.sample.internal:9092', 'broker-3.sample.internal:9092'],
  },
  {
    id: 'bc-analytics',
    name: 'analytics_backend_cluster',
    status: 'degraded',
    brokers: 5,
    bootstrapServers: ['analytics-1.sample.internal:9092', 'analytics-2.sample.internal:9092'],
  },
];

export const sampleVirtualClusters: SampleVirtualCluster[] = [
  {
    id: '019a5a05-7935-7240-85e2-e999fe66d066',
    name: 'example_virtual_cluster',
    description: null,
    backendClusterId: 'bc-default',
    dnsLabel: 'vcluster-1',
    authentication: 'anonymous',
    aclMode: 'passthrough',
    labels: [],
    createdAt: '2025-11-06T08:34:00Z',
    updatedAt: '2025-11-06T08:34:00Z',
    policies: [],
  },
  {
    id: '019a5b11-2c4e-7a31-90b7-1d2f3a4b5c6d',
    name: 'orders_virtual_cluster',
    description: 'Order events for the storefront services.',
    backendClusterId: 'bc-default',
    dnsLabel: 'orders',
    authentication: 'sasl-plain',
    aclMode: 'enforce',
    labels: ['team:orders'],
    createdAt: '2025-11-09T10:12:00Z',
    updatedAt: '2025-12-01T14:45:00Z',
    policies: [
      { id: 'pol-1', name: 'redact-card-numbers', type: 'Field redaction', enabled: true },
      { id: 'pol-2', name: 'topic-prefix-orders', type: 'Topic rewrite', enabled: true },
      { id: 'pol-3', name: 'limit-produce-rate', type: 'Rate limit', enabled: false },
    ],
  },
  {
    id: '019a5c22-8d5f-7b42-a1c8-2e3f4a5b6c7e',
    name: 'metrics_virtual_cluster',
    description: 'Read-only metrics stream for analytics consumers.',
    backendClusterId: 'bc-analytics',
    dnsLabel: 'metrics',
    authentication: 'oauth-bearer',
    aclMode: 'enforce',
    labels: ['team:data', 'tier:internal'],
    createdAt: '2025-11-20T07:00:00Z',
    updatedAt: '2025-11-28T09:30:00Z',
    policies: [{ id: 'pol-4', name: 'consume-only', type: 'ACL', enabled: true }],
  },
];
