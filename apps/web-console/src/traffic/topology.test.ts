import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../draft/example';
import { trafficFixture } from './fixture';
import { buildTopology, formatMetrics, formatShare, listenerTransport, serviceTransport } from './topology';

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
