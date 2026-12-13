import type { GatewayConfig } from '../contract/native-config';
import { loadExampleConfig } from '../draft/example';

/**
 * A draft with two listeners, three routes, weighted references, multi-endpoint upstreams, an
 * unused upstream and a reference to an upstream the draft lacks. For traffic map tests only.
 */
export function trafficFixture(): GatewayConfig {
  const config = loadExampleConfig();
  config.spec.listeners = [
    { id: 'edge', address: '0.0.0.0:8080', protocol: 'HTTP', http2: true },
    {
      id: 'secure',
      address: '0.0.0.0:8443',
      protocol: 'HTTPS',
      http2: false,
      tls: { certificate_file: '/etc/zaaf/tls.crt', private_key_file: '/etc/zaaf/tls.key' },
    },
  ];
  config.spec.backends = [
    {
      id: 'grpc-orders',
      protocol: 'HTTP2',
      load_balancing: 'round_robin',
      endpoints: [
        { address: '10.0.0.11:50051', weight: 1 },
        { address: '10.0.0.12:50051', weight: 3 },
      ],
      tls: { enabled: true, server_name: 'orders.internal' },
    },
    {
      id: 'web',
      protocol: 'HTTP1',
      load_balancing: 'round_robin',
      endpoints: [{ address: '10.0.0.21:8080', weight: 1 }],
      tls: { enabled: false },
    },
    {
      id: 'spare',
      protocol: 'HTTP1',
      load_balancing: 'round_robin',
      endpoints: [{ address: '10.0.0.31:8080', weight: 1 }],
      tls: { enabled: false },
    },
  ];
  config.spec.policies = [
    {
      id: 'login',
      kind: 'jwt',
      algorithm: 'RS256',
      issuer: 'https://idp.example.org/',
      audience: 'orders',
      jwks_url: 'https://idp.example.org/jwks.json',
      refresh_seconds: 300,
      max_stale_seconds: 900,
      clock_skew_seconds: 30,
    },
    { id: 'per-user', kind: 'local_rate_limit', rate_per_second: 10, burst: 20, key: 'jwt_subject' },
    { id: 'per-ip', kind: 'local_rate_limit', rate_per_second: 100, burst: 200, key: 'client_ip' },
  ];
  config.spec.plugins = [{ id: 'add-header', bundle: 'add-header', config: {} }];
  config.spec.plugin_root = '/etc/zaaf/plugins';
  config.spec.lua_executor = { threads: 2, queue_capacity: 64, queue_timeout_ms: 50 };
  const route = config.spec.routes[0]!;
  config.spec.routes = [
    {
      ...structuredClone(route),
      id: 'orders',
      listener_id: 'edge',
      hostnames: ['api.example.org'],
      matches: [{ path: { type: 'PathPrefix', value: '/orders' }, methods: ['POST'] }],
      // Listed rate limit first: the pipeline still runs JWT before it.
      policy_ids: ['per-user', 'login'],
      plugin_ids: ['add-header'],
      action: {
        type: 'forward',
        backend_refs: [
          { backend_id: 'grpc-orders', weight: 3 },
          { backend_id: 'web', weight: 1 },
        ],
      },
    },
    {
      ...structuredClone(route),
      id: 'site',
      listener_id: 'secure',
      hostnames: ['www.example.org'],
      matches: [{ path: { type: 'Exact', value: '/' }, methods: ['GET'] }],
      policy_ids: ['per-ip'],
      plugin_ids: [],
      action: { type: 'forward', backend_refs: [{ backend_id: 'web', weight: 1 }] },
    },
    {
      ...structuredClone(route),
      id: 'legacy',
      listener_id: 'gone',
      hostnames: [],
      matches: [{ path: { type: 'PathPrefix', value: '/old' }, methods: ['GET'] }],
      policy_ids: [],
      plugin_ids: [],
      action: { type: 'forward', backend_refs: [{ backend_id: 'ghost', weight: 1 }] },
    },
  ];
  return config;
}
