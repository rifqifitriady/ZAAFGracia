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
  listeners: 4,
};

/** A cluster with brokers named after its prefix: `<prefix>-1.sample.internal:9092`, as many as `listed` (at most `brokers`). */
function cluster(id: string, name: string, status: ClusterStatus, brokers: number, prefix: string, listed = brokers): SampleBackendCluster {
  return {
    id,
    name,
    status,
    brokers,
    bootstrapServers: Array.from({ length: listed }, (_, i) => `${prefix}-${i + 1}.sample.internal:9092`),
  };
}

export const sampleBackendClusters: SampleBackendCluster[] = [
  cluster('bc-default', 'primary_backend_cluster', 'online', 3, 'broker'),
  cluster('bc-analytics', 'reporting_backend_cluster', 'degraded', 5, 'analytics', 2),
  cluster('bc-audit', 'audit_backend_cluster', 'online', 3, 'audit'),
  cluster('bc-inventory', 'inventory_backend_cluster', 'online', 4, 'inventory'),
  cluster('bc-messaging', 'messaging_backend_cluster', 'online', 3, 'messaging'),
  cluster('bc-ml', 'features_backend_cluster', 'online', 6, 'features', 3),
  cluster('bc-edge', 'edge_backend_cluster', 'degraded', 3, 'edge', 2),
  cluster('bc-legacy', 'legacy_backend_cluster', 'offline', 2, 'legacy'),
];

/** A policy with an ID made from the cluster's index and its position, so IDs stay unique as the list grows. */
const policy = (n: number, i: number, name: string, type: string, enabled: boolean): SamplePolicy => ({
  id: `pol-${n}-${i + 1}`,
  name,
  type,
  enabled,
});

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
  {
    id: 'db5b5fab-8f4d-4e27-9da1-494c73cf256d',
    name: 'orders_virtual_cluster',
    description: 'Order lifecycle events: placed, paid, shipped.',
    backendClusterId: 'bc-default',
    dnsLabel: 'orders',
    authentication: 'sasl-plain',
    aclMode: 'enforce',
    labels: ['team:orders', 'tier:core'],
    createdAt: '2026-10-20T08:05:00Z',
    updatedAt: '2026-12-02T11:30:00Z',
    policies: [
      policy(5, 0, 'redact-orders-fields', 'Field redaction', true),
      policy(5, 1, 'topic-prefix-orders', 'Topic rewrite', true),
    ],
  },
  {
    id: '73ab4876-7734-47c1-87fd-e805ec99108d',
    name: 'payments_virtual_cluster',
    description: 'Payment authorisations and settlements.',
    backendClusterId: 'bc-default',
    dnsLabel: 'payments',
    authentication: 'oauth-bearer',
    aclMode: 'enforce',
    labels: ['team:payments', 'tier:core', 'pci:in-scope'],
    createdAt: '2026-10-21T09:40:00Z',
    updatedAt: '2026-12-04T15:10:00Z',
    policies: [
      policy(6, 0, 'redact-payments-fields', 'Field redaction', true),
      policy(6, 1, 'consume-only', 'ACL', true),
      policy(6, 2, 'limit-produce-rate', 'Rate limit', true),
    ],
  },
  {
    id: '309d6b79-965e-4a32-9ae4-45508201e2bd',
    name: 'inventory_virtual_cluster',
    description: 'Stock level changes per warehouse.',
    backendClusterId: 'bc-inventory',
    dnsLabel: 'inventory',
    authentication: 'sasl-plain',
    aclMode: 'enforce',
    labels: ['team:supply'],
    createdAt: '2026-10-22T07:15:00Z',
    updatedAt: '2026-11-30T10:00:00Z',
    policies: [
      policy(7, 0, 'inventory-acl', 'ACL', true),
    ],
  },
  {
    id: '79cb9e86-830c-41c2-8dcc-69292f45e678',
    name: 'shipping_virtual_cluster',
    description: 'Parcel scans and delivery milestones.',
    backendClusterId: 'bc-default',
    dnsLabel: 'shipping',
    authentication: 'sasl-plain',
    aclMode: 'enforce',
    labels: ['team:logistics'],
    createdAt: '2026-10-23T13:00:00Z',
    updatedAt: '2026-11-18T09:12:00Z',
    policies: [
      policy(8, 0, 'topic-prefix-shipping', 'Topic rewrite', true),
    ],
  },
  {
    id: '2fa91425-cb00-4853-9d2c-67eda13ffe79',
    name: 'notifications_virtual_cluster',
    description: 'Messages queued for email, SMS and push.',
    backendClusterId: 'bc-messaging',
    dnsLabel: 'notify',
    authentication: 'oauth-bearer',
    aclMode: 'enforce',
    labels: ['team:messaging', 'tier:internal'],
    createdAt: '2026-10-24T10:20:00Z',
    updatedAt: '2026-12-01T08:45:00Z',
    policies: [
      policy(9, 0, 'limit-produce-rate', 'Rate limit', true),
      policy(9, 1, 'consume-only', 'ACL', true),
    ],
  },
  {
    id: '244caf9c-4dab-4481-b253-edc618187993',
    name: 'audit_virtual_cluster',
    description: 'An append-only trail of administrative actions.',
    backendClusterId: 'bc-audit',
    dnsLabel: 'audit',
    authentication: 'oauth-bearer',
    aclMode: 'enforce',
    labels: ['team:security', 'retention:365d'],
    createdAt: '2026-10-25T06:00:00Z',
    updatedAt: '2026-10-25T06:00:00Z',
    policies: [
      policy(10, 0, 'audit-acl', 'ACL', true),
      policy(10, 1, 'validate-audit-schema', 'Schema validation', true),
    ],
  },
  {
    id: 'e3eff9c0-cf44-4d3f-89e7-d15f17362f25',
    name: 'search_indexing_virtual_cluster',
    description: 'Document changes that feed the search index.',
    backendClusterId: 'bc-default',
    dnsLabel: 'indexing',
    authentication: 'sasl-plain',
    aclMode: 'passthrough',
    labels: ['team:search'],
    createdAt: '2026-10-27T14:30:00Z',
    updatedAt: '2026-11-21T16:20:00Z',
    policies: [],
  },
  {
    id: '986e86cb-0ab8-4b67-a26b-7f62b1852f27',
    name: 'recommendations_virtual_cluster',
    description: 'Clicks and impressions used to rank recommendations.',
    backendClusterId: 'bc-ml',
    dnsLabel: 'recs',
    authentication: 'sasl-plain',
    aclMode: 'passthrough',
    labels: ['team:data', 'tier:internal'],
    createdAt: '2026-10-28T11:45:00Z',
    updatedAt: '2026-11-26T12:00:00Z',
    policies: [
      policy(12, 0, 'limit-produce-rate', 'Rate limit', false),
    ],
  },
  {
    id: '73f778aa-f6fa-4db8-a56a-bd72fb710734',
    name: 'fraud_signals_virtual_cluster',
    description: 'Risk signals scored in near real time.',
    backendClusterId: 'bc-ml',
    dnsLabel: 'fraud',
    authentication: 'oauth-bearer',
    aclMode: 'enforce',
    labels: ['team:risk', 'tier:core'],
    createdAt: '2026-10-29T08:00:00Z',
    updatedAt: '2026-12-05T09:30:00Z',
    policies: [
      policy(13, 0, 'redact-fraud-fields', 'Field redaction', true),
      policy(13, 1, 'consume-only', 'ACL', true),
    ],
  },
  {
    id: 'a66b0d38-9d95-447e-bd29-9753a7677796',
    name: 'clickstream_virtual_cluster',
    description: 'Page views and interactions from the web and mobile apps.',
    backendClusterId: 'bc-analytics',
    dnsLabel: 'clicks',
    authentication: 'anonymous',
    aclMode: 'passthrough',
    labels: ['team:data', 'tier:internal'],
    createdAt: '2026-11-01T09:10:00Z',
    updatedAt: '2026-11-14T10:00:00Z',
    policies: [
      policy(14, 0, 'limit-produce-rate', 'Rate limit', true),
    ],
  },
  {
    id: 'd4ea65d0-03d7-4684-9f85-58a628518867',
    name: 'user_profiles_virtual_cluster',
    description: 'Profile updates and consent changes.',
    backendClusterId: 'bc-default',
    dnsLabel: 'profiles',
    authentication: 'oauth-bearer',
    aclMode: 'enforce',
    labels: ['team:identity', 'pii:yes'],
    createdAt: '2026-11-03T12:00:00Z',
    updatedAt: '2026-12-06T14:05:00Z',
    policies: [
      policy(15, 0, 'redact-profiles-fields', 'Field redaction', true),
      policy(15, 1, 'encrypt-profiles-fields', 'Field encryption', true),
    ],
  },
  {
    id: '09208a65-0f3e-4dd3-902b-938b8743feb6',
    name: 'email_events_virtual_cluster',
    description: 'Delivery, open and bounce events from the mail provider.',
    backendClusterId: 'bc-messaging',
    dnsLabel: 'mail',
    authentication: 'sasl-plain',
    aclMode: 'passthrough',
    labels: ['team:messaging'],
    createdAt: '2026-11-04T15:25:00Z',
    updatedAt: '2026-11-29T07:50:00Z',
    policies: [],
  },
  {
    id: '99809225-3def-4a38-a12b-2b8f30b17d0b',
    name: 'sms_events_virtual_cluster',
    description: 'Delivery receipts for text messages.',
    backendClusterId: 'bc-messaging',
    dnsLabel: 'sms',
    authentication: 'sasl-plain',
    aclMode: 'passthrough',
    labels: ['team:messaging'],
    createdAt: '2026-11-04T15:40:00Z',
    updatedAt: '2026-11-04T15:40:00Z',
    policies: [],
  },
  {
    id: '5387f613-76c4-48ae-8732-1cc007b37e14',
    name: 'billing_virtual_cluster',
    description: 'Invoices and subscription renewals.',
    backendClusterId: 'bc-default',
    dnsLabel: 'billing',
    authentication: 'oauth-bearer',
    aclMode: 'enforce',
    labels: ['team:finance', 'tier:core'],
    createdAt: '2026-11-06T09:00:00Z',
    updatedAt: '2026-12-03T13:15:00Z',
    policies: [
      policy(18, 0, 'billing-acl', 'ACL', true),
      policy(18, 1, 'validate-billing-schema', 'Schema validation', true),
    ],
  },
  {
    id: '320094ea-d7a9-4ded-9749-1e2370c6a5b8',
    name: 'returns_virtual_cluster',
    description: 'Return requests and refund decisions.',
    backendClusterId: 'bc-default',
    dnsLabel: 'returns',
    authentication: 'sasl-plain',
    aclMode: 'enforce',
    labels: ['team:orders'],
    createdAt: '2026-11-07T10:30:00Z',
    updatedAt: '2026-11-25T11:00:00Z',
    policies: [
      policy(19, 0, 'topic-prefix-returns', 'Topic rewrite', false),
    ],
  },
  {
    id: '4b4d8474-a3ea-484d-bbd0-334684e55160',
    name: 'catalog_updates_virtual_cluster',
    description: 'Product and category changes.',
    backendClusterId: 'bc-inventory',
    dnsLabel: 'catalog',
    authentication: 'sasl-plain',
    aclMode: 'passthrough',
    labels: ['team:catalog'],
    createdAt: '2026-11-09T08:10:00Z',
    updatedAt: '2026-12-01T09:00:00Z',
    policies: [],
  },
  {
    id: '15c1d2df-a996-4aef-812d-0ea67ff12229',
    name: 'price_changes_virtual_cluster',
    description: 'Price and promotion changes pushed to storefronts.',
    backendClusterId: 'bc-inventory',
    dnsLabel: 'prices',
    authentication: 'oauth-bearer',
    aclMode: 'enforce',
    labels: ['team:catalog', 'tier:core'],
    createdAt: '2026-11-10T13:45:00Z',
    updatedAt: '2026-12-02T17:30:00Z',
    policies: [
      policy(21, 0, 'prices-acl', 'ACL', true),
    ],
  },
  {
    id: '6822a6b2-4735-4f1c-a7a1-149075139237',
    name: 'loyalty_virtual_cluster',
    description: 'Points earned and redeemed.',
    backendClusterId: 'bc-default',
    dnsLabel: 'loyalty',
    authentication: 'sasl-plain',
    aclMode: 'enforce',
    labels: ['team:growth'],
    createdAt: '2026-11-11T11:00:00Z',
    updatedAt: '2026-11-27T10:20:00Z',
    policies: [
      policy(22, 0, 'limit-produce-rate', 'Rate limit', true),
    ],
  },
  {
    id: 'ee82ec3f-fee5-45b2-8d1f-e1daff666589',
    name: 'support_tickets_virtual_cluster',
    description: 'Ticket updates from the support desk.',
    backendClusterId: 'bc-default',
    dnsLabel: 'tickets',
    authentication: 'oauth-bearer',
    aclMode: 'enforce',
    labels: ['team:support', 'pii:yes'],
    createdAt: '2026-11-12T09:35:00Z',
    updatedAt: '2026-12-04T08:00:00Z',
    policies: [
      policy(23, 0, 'redact-tickets-fields', 'Field redaction', true),
    ],
  },
  {
    id: '4105cca7-b533-42fc-954c-d2aad7185dda',
    name: 'device_telemetry_virtual_cluster',
    description: 'Readings sent by connected devices.',
    backendClusterId: 'bc-edge',
    dnsLabel: 'devices',
    authentication: 'anonymous',
    aclMode: 'passthrough',
    labels: ['team:iot', 'tier:edge'],
    createdAt: '2026-11-13T07:00:00Z',
    updatedAt: '2026-11-13T07:00:00Z',
    policies: [
      policy(24, 0, 'limit-produce-rate', 'Rate limit', true),
      policy(24, 1, 'validate-devices-schema', 'Schema validation', false),
    ],
  },
  {
    id: '834c687a-3acb-4266-820b-a2c250b601fc',
    name: 'partner_feeds_virtual_cluster',
    description: 'Order and stock feeds shared with partners.',
    backendClusterId: 'bc-default',
    dnsLabel: 'partners',
    authentication: 'oauth-bearer',
    aclMode: 'enforce',
    labels: ['team:partners', 'tier:external'],
    createdAt: '2026-11-16T14:00:00Z',
    updatedAt: '2026-12-05T12:40:00Z',
    policies: [
      policy(25, 0, 'partners-acl', 'ACL', true),
      policy(25, 1, 'limit-fetch-rate', 'Rate limit', true),
      policy(25, 2, 'redact-partners-fields', 'Field redaction', true),
    ],
  },
  {
    id: '902a174f-11fa-4ac0-879d-d25a49fe85b0',
    name: 'etl_staging_virtual_cluster',
    description: 'Staging topics for nightly batch loads.',
    backendClusterId: 'bc-analytics',
    dnsLabel: 'etl',
    authentication: 'sasl-plain',
    aclMode: 'passthrough',
    labels: ['team:data', 'env:staging'],
    createdAt: '2026-11-17T06:30:00Z',
    updatedAt: '2026-11-20T06:45:00Z',
    policies: [],
  },
  {
    id: '1b98fbe4-6680-4a11-9ba1-192ec42b7170',
    name: 'dead_letters_virtual_cluster',
    description: 'Messages that could not be processed, kept for review.',
    backendClusterId: 'bc-audit',
    dnsLabel: 'dlq',
    authentication: 'sasl-plain',
    aclMode: 'enforce',
    labels: ['team:platform'],
    createdAt: '2026-11-18T10:10:00Z',
    updatedAt: '2026-12-01T10:10:00Z',
    policies: [
      policy(27, 0, 'dlq-acl', 'ACL', true),
    ],
  },
  {
    id: '111b8aaa-62f2-4d1a-8a78-9cb3d8b9b45c',
    name: 'legacy_bridge_virtual_cluster',
    description: 'A read-only mirror of the retired event bus.',
    backendClusterId: 'bc-legacy',
    dnsLabel: 'bridge',
    authentication: 'anonymous',
    aclMode: 'passthrough',
    labels: ['team:platform', 'status:retiring'],
    createdAt: '2026-11-19T08:00:00Z',
    updatedAt: '2026-12-07T09:00:00Z',
    policies: [
      policy(28, 0, 'bridge-acl', 'ACL', false),
    ],
  },
];
