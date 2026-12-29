import { describe, expect, it } from 'vitest';
import { trafficFixture } from './fixture';
import { columnGap, GEOMETRY, layoutTopology, type Layout } from './layout';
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
    expect(layout.listeners.map((n) => n.item.id)).toEqual(['secure', 'edge']);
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
    expect(ids('ingress')).toEqual(['ingress:secure', 'ingress:edge']);
    expect(ids('feed')).toEqual(['feed:secure', 'feed:edge']);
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

function withRoutes(count: number) {
  const config = trafficFixture();
  const template = config.spec.routes[0]!;
  config.spec.routes = Array.from({ length: count }, (_, i) => ({
    ...structuredClone(template),
    id: `r${i + 1}`,
    listener_id: 'edge',
  }));
  return config;
}

function withListeners(count: number) {
  const config = trafficFixture();
  config.spec.listeners = Array.from({ length: count }, (_, i) => ({
    id: `l${i + 1}`,
    address: `0.0.0.0:${9000 + i}`,
    protocol: 'HTTP' as const,
    http2: false,
  }));
  return config;
}

const gapsOf = (layout: Layout) => ({
  clients: layout.listeners[0]!.x - (layout.clients.x + layout.clients.w),
  listeners: layout.gateway.x - (layout.listeners[0]!.x + layout.listeners[0]!.w),
  gateway: layout.routes[0]!.x - (layout.gateway.x + layout.gateway.w),
  upstreams: layout.services[0]!.x - (layout.routes[0]!.x + layout.routes[0]!.w),
});

describe('column gaps', () => {
  it('pins the base gap, the growth per extra edge and the cap', () => {
    expect(GEOMETRY.gap).toEqual({ base: 120, perExtraEdge: 8, freeEdges: 4, max: 240, upstream: 120 });
  });

  it('grows by 8 px for every edge over 4 and stops at 240 px', () => {
    expect(columnGap(0)).toBe(120);
    expect(columnGap(4)).toBe(120);
    expect(columnGap(5)).toBe(128);
    expect(columnGap(10)).toBe(168);
    expect(columnGap(19)).toBe(240);
    expect(columnGap(20)).toBe(240);
    expect(columnGap(500)).toBe(240);
  });

  it('keeps every gap at 120 px for a small map', () => {
    expect(gapsOf(laid())).toEqual({ clients: 120, listeners: 120, gateway: 120, upstreams: 120 });
    expect(laid().gaps).toEqual({ clients: 120, listeners: 120, gateway: 120 });
  });

  it('computes each gap from its own edge count', () => {
    // Eight routes: the gateway to routes gap carries 8 edges, the two listener gaps carry 2.
    expect(gapsOf(layoutTopology(buildTopology(withRoutes(8))))).toEqual({
      clients: 120,
      listeners: 120,
      gateway: 152,
      upstreams: 120,
    });
    // Seven listeners: both gaps next to the listeners carry 7 edges, the routes gap carries 3.
    expect(gapsOf(layoutTopology(buildTopology(withListeners(7))))).toEqual({
      clients: 144,
      listeners: 144,
      gateway: 120,
      upstreams: 120,
    });
  });

  it('never widens past 240 px', () => {
    expect(gapsOf(layoutTopology(buildTopology(withRoutes(40)))).gateway).toBe(240);
  });

  it('reports the routes to upstreams gap for the "Load balancing" caption', () => {
    const layout = laid();
    expect(layout.upstreamGap).toEqual({ from: layout.routes[0]!.x + GEOMETRY.route.w, to: layout.services[0]!.x });
  });
});

describe('listener groups', () => {
  it('draws the groups in the order HTTPS, HTTP, gRPC / HTTP/2 and lists listeners in that order', () => {
    const layout = laid();
    expect(layout.groups.map((g) => g.key)).toEqual(['https', 'grpc']);
    expect(layout.listeners.map((n) => n.item.id)).toEqual(['secure', 'edge']);
  });

  it('wraps each group around its listeners with a 12 px pad and keeps 20 px between boxes', () => {
    const layout = laid();
    expect(GEOMETRY.group).toEqual({ pad: 12, gap: 20, header: 28 });
    for (const group of layout.groups) {
      const inside = layout.listeners.filter((n) => within(n, group));
      expect(inside.length).toBeGreaterThan(0);
      const first = inside[0]!;
      const last = inside.at(-1)!;
      expect(first.x - group.x).toBe(GEOMETRY.group.pad);
      expect(group.x + group.w - (first.x + first.w)).toBe(GEOMETRY.group.pad);
      expect(first.y - group.y).toBe(GEOMETRY.group.header);
      expect(group.y + group.h - (last.y + last.h)).toBe(GEOMETRY.group.pad);
    }
    const [one, two] = layout.groups;
    expect(two!.y - (one!.y + one!.h)).toBe(GEOMETRY.group.gap);
    expect(overlaps(one!, two!)).toBe(false);
  });

  it('sorts listeners inside a group by address and draws no empty group', () => {
    const config = trafficFixture();
    config.spec.listeners = [
      { id: 'c', address: '10.0.0.1:80', protocol: 'HTTP', http2: false },
      { id: 'a', address: '0.0.0.0:80', protocol: 'HTTP', http2: false },
      { id: 'b', address: '0.0.0.0:8081', protocol: 'HTTP', http2: false },
    ];
    const layout = layoutTopology(buildTopology(config));
    expect(layout.groups.map((g) => g.key)).toEqual(['http']);
    expect(layout.listeners.map((n) => n.item.id)).toEqual(['a', 'b', 'c']);
    const ys = layout.listeners.map((n) => n.y);
    expect(ys).toEqual([...ys].sort((x, y) => x - y));
  });

  it('draws no group box for a draft without listeners', () => {
    const config = trafficFixture();
    config.spec.listeners = [];
    expect(layoutTopology(buildTopology(config)).groups).toEqual([]);
  });

  it('tells each client and feed edge which listener it belongs to', () => {
    const { edges } = laid();
    expect(edges.filter((e) => e.kind === 'ingress').map((e) => e.listenerId)).toEqual(['secure', 'edge']);
    expect(edges.filter((e) => e.kind === 'feed').map((e) => e.listenerId)).toEqual(['secure', 'edge']);
  });
});
