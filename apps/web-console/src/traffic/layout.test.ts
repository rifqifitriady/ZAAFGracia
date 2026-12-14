import { describe, expect, it } from 'vitest';
import { trafficFixture } from './fixture';
import { GEOMETRY, layoutTopology, type Layout } from './layout';
import { buildTopology, type TrafficFeed } from './topology';

const laid = (feed?: TrafficFeed) => layoutTopology(buildTopology(trafficFixture()), feed);

type Box = { x: number; y: number; w: number; h: number };
const overlaps = (a: Box, b: Box) => a.x < b.x + b.w && b.x < a.x + a.w && a.y < b.y + b.h && b.y < a.y + a.h;
const within = (inner: Box, outer: Box) =>
  inner.x >= outer.x && inner.y >= outer.y && inner.x + inner.w <= outer.x + outer.w && inner.y + inner.h <= outer.y + outer.h;

function allBoxes(layout: Layout): Box[] {
  return [layout.clients, layout.gateway, ...layout.listeners, ...layout.routes, ...layout.services];
}

describe('layoutTopology', () => {
  it('places one node per listener, route and upstream, with an instance per endpoint', () => {
    const layout = laid();
    expect(layout.listeners.map((n) => n.item.id)).toEqual(['edge', 'secure']);
    expect(layout.routes.map((n) => n.item.id)).toEqual(['orders', 'site', 'legacy']);
    expect(layout.services.map((n) => n.item.id)).toEqual(['grpc-orders', 'web', 'ghost', 'spare']);
    expect(layout.services.map((s) => s.instances.map((i) => i.address))).toEqual([
      ['10.0.0.11:50051', '10.0.0.12:50051'],
      ['10.0.0.21:8080'],
      [],
      ['10.0.0.31:8080'],
    ]);
  });

  it('keeps columns left to right and nodes inside the drawing, without overlaps', () => {
    const layout = laid();
    const frame = { x: 0, y: 0, w: layout.width, h: layout.height };
    const boxes = allBoxes(layout);
    for (const box of boxes) expect(within(box, frame)).toBe(true);
    for (let i = 0; i < boxes.length; i++) {
      for (let j = i + 1; j < boxes.length; j++) expect(overlaps(boxes[i]!, boxes[j]!)).toBe(false);
    }
    expect(layout.clients.x + layout.clients.w).toBeLessThan(layout.listeners[0]!.x);
    expect(layout.listeners[0]!.x + GEOMETRY.listener.w).toBeLessThan(layout.gateway.x);
    expect(layout.gateway.x + layout.gateway.w).toBeLessThan(layout.routes[0]!.x);
    expect(layout.routes[0]!.x + GEOMETRY.route.w).toBeLessThan(layout.services[0]!.x);
    for (const service of layout.services) {
      for (const instance of service.instances) expect(within(instance, service)).toBe(true);
      expect(within(service, layout.upstreamBox!)).toBe(true);
    }
  });

  it('connects clients to listeners, listeners to the gateway, the gateway to routes, routes to upstreams', () => {
    const { edges } = laid();
    const ids = (kind: string) => edges.filter((e) => e.kind === kind).map((e) => e.id);
    expect(ids('ingress')).toEqual(['ingress:edge', 'ingress:secure']);
    expect(ids('feed')).toEqual(['feed:edge', 'feed:secure']);
    expect(ids('route')).toEqual(['route:orders', 'route:site', 'route:legacy']);
    expect(ids('balance')).toEqual([
      'balance:orders:grpc-orders:0',
      'balance:orders:web:1',
      'balance:site:web:0',
      'balance:legacy:ghost:0',
    ]);
    for (const edge of edges) expect(edge.path).toMatch(/^M [\d.]+ [\d.]+ C /);
  });

  it('labels each balance edge with its weight and share', () => {
    const labels = laid()
      .edges.filter((e) => e.kind === 'balance')
      .map((e) => e.label?.text);
    expect(labels).toEqual(['weight 3 · 75%', 'weight 1 · 25%', 'weight 1 · 100%', 'weight 1 · 100%']);
  });

  it('ends each balance edge at its upstream group', () => {
    const layout = laid();
    for (const edge of layout.edges.filter((e) => e.kind === 'balance')) {
      const service = layout.services.find((s) => s.item.id === edge.backendId)!;
      expect(edge.to).toEqual(service.inlet);
      expect(edge.to.x).toBe(service.x);
    }
  });
});

describe('traffic metrics props', () => {
  it('draws every edge at the base width and writes no numbers without a feed', () => {
    const { edges } = laid();
    expect(edges.every((e) => e.width === GEOMETRY.edge.base)).toBe(true);
    expect(edges.some((e) => e.metrics)).toBe(false);
  });

  it('writes route and upstream numbers and thickens edges by rate when a feed is given', () => {
    const feed: TrafficFeed = {
      observedAt: '2026-12-13T12:00:00Z',
      windowSeconds: 60,
      routes: { orders: { requestsPerSecond: 400, errorRate: 0.01, p95LatencyMs: 35 }, site: { requestsPerSecond: 100 } },
      backends: { web: { requestsPerSecond: 250, p95LatencyMs: 12 } },
    };
    const { edges } = laid(feed);
    const edge = (id: string) => edges.find((e) => e.id === id)!;

    expect(edge('route:orders').metrics?.text).toBe('400 req/s · 1% errors · p95 35 ms');
    expect(edge('route:orders').width).toBe(GEOMETRY.edge.max);
    expect(edge('route:site').width).toBeCloseTo(GEOMETRY.edge.base + (GEOMETRY.edge.max - GEOMETRY.edge.base) * 0.5);
    // A route the feed does not mention keeps the base width and no label.
    expect(edge('route:legacy').width).toBe(GEOMETRY.edge.base);
    expect(edge('route:legacy').metrics).toBeUndefined();

    expect(edge('balance:site:web:0').metrics?.text).toBe('250 req/s · p95 12 ms');
    expect(edge('balance:orders:grpc-orders:0').metrics).toBeUndefined();
    // Client and listener edges never carry numbers.
    expect(edges.filter((e) => e.kind === 'ingress' || e.kind === 'feed').every((e) => !e.metrics)).toBe(true);
  });
});
