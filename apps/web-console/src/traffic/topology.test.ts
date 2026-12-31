import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../draft/example';
import { trafficFixture } from './fixture';
import {
  buildTopology,
  formatMetrics,
  formatShare,
  groupListeners,
  highlightFor,
  listenerGroup,
  listenerTransport,
  routeMatchesQuery,
  serviceTransport,
  type StreamKind,
  type TopoListener,
} from './topology';

describe('buildTopology', () => {
  it('describes the example: one HTTP/1.1 listener, one route, one upstream', () => {
    const topology = buildTopology(loadExampleConfig());
    expect(topology.name).toBe('standalone-demo');
    expect(topology.listeners).toEqual([
      { id: 'http', address: '127.0.0.1:8080', protocol: 'HTTP', http2: false, streams: ['websocket', 'sse'] },
    ]);
    expect(topology.routes).toEqual([
      {
        id: 'echo-route',
        listenerId: 'http',
        listenerKnown: true,
        hostnames: ['api.localhost'],
        match: 'prefix /api',
        paths: ['/api'],
        methods: ['GET', 'POST'],
        pipeline: [{ kind: 'rateLimit', ids: ['ip-limit'] }],
        backends: [{ backendId: 'echo', weight: 1, share: 1 }],
      },
    ]);
    expect(topology.services).toEqual([
      {
        id: 'echo',
        protocol: 'HTTP1',
        tls: { enabled: false },
        endpoints: [{ address: '127.0.0.1:9000', weight: 1, share: 1 }],
        missing: false,
        usedBy: ['echo-route'],
      },
    ]);
  });

  it('derives stream kinds from the gateway rules, per listener', () => {
    const [edge, secure] = buildTopology(trafficFixture()).listeners;
    // h2c listener reaching an HTTP2 and an HTTP1 upstream: gRPC, WebSocket and SSE.
    expect(edge!.streams).toEqual(['grpc', 'websocket', 'sse']);
    // HTTPS without http2 reaching an HTTP1 upstream: no gRPC.
    expect(secure!.streams).toEqual(['websocket', 'sse']);
  });

  it('gives no stream kinds to a listener whose routes reach no defined upstream', () => {
    const config = trafficFixture();
    config.spec.routes = config.spec.routes.filter((r) => r.id === 'legacy');
    config.spec.routes[0]!.listener_id = 'edge';
    expect(buildTopology(config).listeners[0]!.streams).toEqual([]);
  });

  it('orders the pipeline JWT, rate limits, Lua whatever the listed order', () => {
    const orders = buildTopology(trafficFixture()).routes.find((r) => r.id === 'orders')!;
    expect(orders.pipeline).toEqual([
      { kind: 'jwt', ids: ['login'] },
      { kind: 'rateLimit', ids: ['per-user'] },
      { kind: 'lua', ids: ['add-header'] },
    ]);
  });

  it('draws a step for the API key, introspection and client certificate policies, after JWT and before the rate limits', () => {
    const config = trafficFixture();
    config.spec.policies.push(
      { id: 'partner-key', kind: 'api_key', credential_set: 'partner-keys' },
      { id: 'mtls', kind: 'client_cert', mappings: [{ san_dns: 'client.example.org', consumer: 'acme' }] },
      {
        id: 'opaque',
        kind: 'introspection',
        endpoint: 'https://idp.example.org/introspect',
        issuer: 'https://idp.example.org/',
        audience: 'orders',
        client_auth: { type: 'bearer', token_ref: 'introspection-token' },
      },
    );
    const orders = config.spec.routes.find((r) => r.id === 'orders')!;
    // Listed in an order other than the pipeline's: the map still draws them in one fixed order.
    orders.policy_ids = ['per-user', 'mtls', 'partner-key', 'opaque', 'login'];
    expect(buildTopology(config).routes.find((r) => r.id === 'orders')!.pipeline).toEqual([
      { kind: 'jwt', ids: ['login'] },
      { kind: 'introspection', ids: ['opaque'] },
      { kind: 'apiKey', ids: ['partner-key'] },
      { kind: 'clientCert', ids: ['mtls'] },
      { kind: 'rateLimit', ids: ['per-user'] },
      { kind: 'lua', ids: ['add-header'] },
    ]);
  });

  it('collects the policies of one authentication kind into one step, in the order the route lists them', () => {
    const config = trafficFixture();
    config.spec.policies.push(
      { id: 'key-a', kind: 'api_key', credential_set: 'a' },
      { id: 'key-b', kind: 'api_key', credential_set: 'b' },
    );
    const orders = config.spec.routes.find((r) => r.id === 'orders')!;
    orders.policy_ids = ['key-b', 'key-a'];
    expect(buildTopology(config).routes.find((r) => r.id === 'orders')!.pipeline[0]).toEqual({ kind: 'apiKey', ids: ['key-b', 'key-a'] });
  });

  it('puts a Python plugin in its own pipeline step, keeping the order the route lists its plugins in', () => {
    const config = trafficFixture();
    config.spec.plugins.push(
      { id: 'enrich', kind: 'python', server: 'enrich', plugin: 'tier', config: {}, owned_headers: ['x-tier'] },
      { id: 'tag', bundle: 'add-header', config: {} },
    );
    const orders = config.spec.routes.find((r) => r.id === 'orders')!;
    orders.plugin_ids = ['add-header', 'tag', 'enrich'];
    expect(buildTopology(config).routes.find((r) => r.id === 'orders')!.pipeline.slice(2)).toEqual([
      { kind: 'lua', ids: ['add-header', 'tag'] },
      { kind: 'python', ids: ['enrich'] },
    ]);
    orders.plugin_ids = ['enrich', 'add-header'];
    expect(buildTopology(config).routes.find((r) => r.id === 'orders')!.pipeline.slice(2)).toEqual([
      { kind: 'python', ids: ['enrich'] },
      { kind: 'lua', ids: ['add-header'] },
    ]);
    // A plugin the draft does not define is shown as Lua, like the gateway's default kind.
    orders.plugin_ids = ['unknown'];
    expect(buildTopology(config).routes.find((r) => r.id === 'orders')!.pipeline.slice(2)).toEqual([{ kind: 'lua', ids: ['unknown'] }]);
  });

  it('computes weight shares and keeps unknown listeners visible', () => {
    const { routes } = buildTopology(trafficFixture());
    expect(routes.find((r) => r.id === 'orders')!.backends).toEqual([
      { backendId: 'grpc-orders', weight: 3, share: 0.75 },
      { backendId: 'web', weight: 1, share: 0.25 },
    ]);
    const legacy = routes.find((r) => r.id === 'legacy')!;
    expect(legacy.listenerKnown).toBe(false);
    expect(legacy.match).toBe('prefix /old');
  });

  it('lists upstreams in first-use order, then unused ones, then missing references', () => {
    const { services } = buildTopology(trafficFixture());
    expect(services.map((s) => [s.id, s.missing, s.usedBy])).toEqual([
      ['grpc-orders', false, ['orders']],
      ['web', false, ['orders', 'site']],
      ['ghost', true, ['legacy']],
      ['spare', false, []],
    ]);
    const grpc = services[0]!;
    expect(grpc.tls).toEqual({ enabled: true, serverName: 'orders.internal' });
    expect(grpc.endpoints.map((e) => e.share)).toEqual([0.25, 0.75]);
  });
});

describe('labels', () => {
  it('names listener and upstream transports', () => {
    expect(listenerTransport({ protocol: 'HTTP', http2: false })).toBe('HTTP/1.1');
    expect(listenerTransport({ protocol: 'HTTP', http2: true })).toBe('HTTP · h2c');
    expect(listenerTransport({ protocol: 'HTTPS', http2: false })).toBe('HTTPS · HTTP/1.1');
    expect(listenerTransport({ protocol: 'HTTPS', http2: true })).toBe('HTTPS · h2');
    expect(serviceTransport({ protocol: 'HTTP1', tls: { enabled: false } })).toBe('HTTP/1.1');
    expect(serviceTransport({ protocol: 'HTTP2', tls: { enabled: false } })).toBe('HTTP/2 · h2c');
    expect(serviceTransport({ protocol: 'HTTP2', tls: { enabled: true } })).toBe('HTTP/2 over TLS');
    expect(serviceTransport({ protocol: null, tls: { enabled: false } })).toBe('');
  });

  it('formats metrics with only the numbers present, and shares as whole percents', () => {
    expect(formatMetrics(undefined)).toBeNull();
    expect(formatMetrics({})).toBeNull();
    expect(formatMetrics({ requestsPerSecond: 120, errorRate: 0.005, p95LatencyMs: 42.25 })).toBe(
      '120 req/s · 0.5% errors · p95 42.3 ms',
    );
    expect(formatMetrics({ p95LatencyMs: 812 })).toBe('p95 812 ms');
    // 4xx and upstream failures (backends only) are their own numbers, never folded into "errors".
    expect(formatMetrics({ requestsPerSecond: 20, errorRate: 0.04, clientErrorRate: 0.06, p95LatencyMs: 19.4 })).toBe(
      '20 req/s · 4% errors · 6% 4xx · p95 19.4 ms',
    );
    expect(formatMetrics({ errorRate: 0, upstreamFailureRate: 0.25 })).toBe('0% errors · 25% upstream failures');
    // A capped p95 is the largest finite bucket bound: the real value is above it.
    expect(formatMetrics({ p95LatencyMs: 30_000, p95Capped: true })).toBe('p95 ≥ 30000 ms');
    // A small non-zero number is never printed as zero; exact zero stays zero.
    expect(formatMetrics({ requestsPerSecond: 0.004, errorRate: 0.0002, clientErrorRate: 0, upstreamFailureRate: 0.00033, p95LatencyMs: 0.03 })).toBe(
      '< 0.1 req/s · < 0.1% errors · 0% 4xx · < 0.1% upstream failures · p95 < 0.1 ms',
    );
    expect(formatMetrics({ requestsPerSecond: 0, errorRate: 0 })).toBe('0 req/s · 0% errors');
    expect(formatShare(0.75)).toBe('75%');
    expect(formatShare(1 / 3)).toBe('33%');
  });
});

describe('listenerGroup', () => {
  const grpc: StreamKind[] = ['grpc', 'websocket', 'sse'];
  const plain: StreamKind[] = ['websocket', 'sse'];

  it.each([
    ['HTTPS over HTTP/1.1', { protocol: 'HTTPS', http2: false, streams: plain }, 'https'],
    ['HTTPS with h2 but no gRPC stream', { protocol: 'HTTPS', http2: true, streams: plain }, 'https'],
    ['HTTPS with a gRPC stream', { protocol: 'HTTPS', http2: true, streams: grpc }, 'grpc'],
    ['plain HTTP over HTTP/1.1', { protocol: 'HTTP', http2: false, streams: plain }, 'http'],
    ['plain HTTP with no streams at all', { protocol: 'HTTP', http2: false, streams: [] }, 'http'],
    ['h2c without a gRPC stream', { protocol: 'HTTP', http2: true, streams: plain }, 'grpc'],
    ['h2c with a gRPC stream', { protocol: 'HTTP', http2: true, streams: grpc }, 'grpc'],
  ] as const)('puts %s in the %s group', (_name, listener, group) => {
    expect(listenerGroup({ ...listener, streams: [...listener.streams] })).toBe(group);
  });
});

describe('groupListeners', () => {
  const listener = (id: string, address: string, protocol: 'HTTP' | 'HTTPS', http2 = false): TopoListener => ({
    id,
    address,
    protocol,
    http2,
    streams: [],
  });

  it('orders the groups HTTPS, HTTP, gRPC / HTTP/2 and leaves out an empty one', () => {
    const groups = groupListeners([listener('a', '0.0.0.0:80', 'HTTP'), listener('b', '0.0.0.0:443', 'HTTPS')]);
    expect(groups.map((g) => g.key)).toEqual(['https', 'http']);
    const h2c = groupListeners([listener('c', '0.0.0.0:81', 'HTTP', true)]);
    expect(h2c.map((g) => g.key)).toEqual(['grpc']);
    expect(groupListeners([])).toEqual([]);
  });

  it('puts plain HTTP before gRPC / HTTP/2, whatever order the listeners come in', () => {
    const https = listener('secure', '0.0.0.0:443', 'HTTPS');
    const http = listener('plain', '0.0.0.0:80', 'HTTP');
    const grpc = { ...listener('rpc', '0.0.0.0:50051', 'HTTP', true), streams: ['grpc' as const] };
    for (const order of [[grpc, http, https], [http, grpc, https], [https, grpc, http], [grpc, https, http]]) {
      expect(groupListeners(order).map((g) => g.key)).toEqual(['https', 'http', 'grpc']);
    }
  });

  it('sorts listeners inside a group by address, numbers by value, then by id', () => {
    const [group] = groupListeners([
      listener('z', '10.0.0.1:80', 'HTTP'),
      listener('y', '0.0.0.0:8081', 'HTTP'),
      listener('x', '0.0.0.0:80', 'HTTP'),
      listener('w', '0.0.0.0:80', 'HTTP'),
    ]);
    expect(group!.listeners.map((l) => l.id)).toEqual(['w', 'x', 'y', 'z']);
  });

  it('does not reorder the topology it was given', () => {
    const topology = buildTopology(trafficFixture());
    const before = topology.listeners.map((l) => l.id);
    groupListeners(topology.listeners);
    expect(topology.listeners.map((l) => l.id)).toEqual(before);
  });
});

describe('highlightFor', () => {
  it('collects a route, its listener and its upstreams', () => {
    const topology = buildTopology(trafficFixture());
    const lit = highlightFor(topology, new Set(['orders']));
    expect([...lit.routes]).toEqual(['orders']);
    expect([...lit.listeners]).toEqual(['edge']);
    expect([...lit.backends].sort()).toEqual(['grpc-orders', 'web']);
  });

  it('keeps an unknown listener and a missing upstream, so a broken route still lights its path', () => {
    const topology = buildTopology(trafficFixture());
    const lit = highlightFor(topology, new Set(['legacy']));
    expect([...lit.listeners]).toEqual(['gone']);
    expect([...lit.backends]).toEqual(['ghost']);
  });

  it('merges several routes and ignores an id that is not a route', () => {
    const topology = buildTopology(trafficFixture());
    const lit = highlightFor(topology, new Set(['orders', 'site', 'nope']));
    expect([...lit.routes].sort()).toEqual(['orders', 'site']);
    expect([...lit.listeners].sort()).toEqual(['edge', 'secure']);
  });
});

describe('routeMatchesQuery', () => {
  const orders = buildTopology(trafficFixture()).routes.find((r) => r.id === 'orders')!;

  it('matches everything for an empty or blank query', () => {
    expect(routeMatchesQuery(orders, '')).toBe(true);
    expect(routeMatchesQuery(orders, '   ')).toBe(true);
  });

  it.each([
    ['route id', 'ORDERS'],
    ['host name', 'Example.ORG'],
    ['path', '/ord'],
    ['upstream id', 'GRPC-orders'],
    ['a padded query', '  web  '],
  ])('matches by %s, ignoring case', (_what, query) => {
    expect(routeMatchesQuery(orders, query)).toBe(true);
  });

  it('searches the path of every match, not only the first, and not the words of the summary', () => {
    const config = trafficFixture();
    config.spec.routes.find((r) => r.id === 'orders')!.matches.push({ path: { type: 'Exact', value: '/v2/health' }, methods: [] });
    const route = buildTopology(config).routes.find((r) => r.id === 'orders')!;
    expect(route.paths).toEqual(['/orders', '/v2/health']);
    expect(routeMatchesQuery(route, '/V2')).toBe(true);
    expect(routeMatchesQuery(route, '/orders')).toBe(true);
    // "prefix" and "=" belong to the summary of the first match, not to a path.
    expect(routeMatchesQuery(route, 'prefix')).toBe(false);
    expect(routeMatchesQuery(route, '=')).toBe(false);
  });

  it('does not match text that none of the four fields holds', () => {
    expect(routeMatchesQuery(orders, 'billing')).toBe(false);
    // The pipeline and the method are not searched.
    expect(routeMatchesQuery(orders, 'jwt')).toBe(false);
    expect(routeMatchesQuery(orders, 'post')).toBe(false);
  });
});
