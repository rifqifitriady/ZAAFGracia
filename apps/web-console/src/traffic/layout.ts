import {
  formatMetrics,
  formatShare,
  type Topology,
  type TopoListener,
  type TopoRoute,
  type TopoService,
  type TrafficFeed,
  type TrafficMetrics,
} from './topology';

/**
 * Left-to-right layout of the traffic map: clients, listeners, the gateway, routes, and upstream
 * groups with their instances. Pure geometry in SVG user units; the page draws it.
 */

export const GEOMETRY = {
  top: 44,
  bottom: 16,
  rowGap: 20,
  clients: { x: 0, w: 88, h: 48 },
  listener: { x: 128, w: 176, h: 84 },
  gateway: { x: 352, w: 152, h: 168 },
  route: { x: 552, w: 208, h: 96 },
  /** Gap between routes and upstreams, wide enough for the weight labels. */
  service: { x: 856, w: 224, header: 60, pad: 16 },
  instance: { h: 40, gap: 8 },
  /** Dotted box around all upstreams. */
  outerPad: 12,
  edge: { base: 1.5, max: 6 },
} as const;

export interface Point {
  x: number;
  y: number;
}

export interface LaidNode<T> {
  x: number;
  y: number;
  w: number;
  h: number;
  item: T;
}

export interface LaidInstance {
  x: number;
  y: number;
  w: number;
  h: number;
  address: string;
  weight: number;
  share: number;
}

export interface LaidService extends LaidNode<TopoService> {
  instances: LaidInstance[];
  /** Where balance edges arrive: the group's left edge, level with its header. */
  inlet: Point;
}

export type EdgeKind = 'ingress' | 'feed' | 'route' | 'balance';

export interface LaidEdge {
  id: string;
  kind: EdgeKind;
  from: Point;
  to: Point;
  /** SVG path data: a horizontal cubic curve from `from` to `to`. */
  path: string;
  /** Stroke width; thicker with more requests per second when metrics are present. */
  width: number;
  /** Weight and share on balance edges ("weight 3 · 75%"). */
  label?: { text: string; x: number; y: number };
  /** Live numbers when a feed is present, written next to the edge. */
  metrics?: { text: string; x: number; y: number; values: TrafficMetrics };
  /** Route ID for route edges and balance edges; upstream ID for balance edges. */
  routeId?: string;
  backendId?: string;
}

export interface Layout {
  width: number;
  height: number;
  clients: LaidNode<null>;
  gateway: LaidNode<null>;
  listeners: LaidNode<TopoListener>[];
  routes: LaidNode<TopoRoute>[];
  services: LaidService[];
  /** The dotted box around every upstream group; null when there are none. */
  upstreamBox: { x: number; y: number; w: number; h: number } | null;
  edges: LaidEdge[];
  /** Column captions, centred over each column. */
  columns: Array<{ key: 'clients' | 'listeners' | 'gateway' | 'routes' | 'upstreams'; x: number }>;
}

/** A horizontal S-curve, like the reference's connectors. */
export function curve(from: Point, to: Point): string {
  const dx = Math.max(24, (to.x - from.x) / 2);
  return `M ${from.x} ${from.y} C ${from.x + dx} ${from.y}, ${to.x - dx} ${to.y}, ${to.x} ${to.y}`;
}

/** Evenly spread `count` points along an edge from `start` over `length`, away from its ends. */
function spread(start: number, length: number, count: number, index: number): number {
  return start + (length * (index + 1)) / (count + 1);
}

function serviceHeight(service: TopoService): number {
  const { header, pad } = GEOMETRY.service;
  const rows = Math.max(1, service.endpoints.length);
  return header + rows * GEOMETRY.instance.h + (rows - 1) * GEOMETRY.instance.gap + pad;
}

function stack(heights: number[]): number {
  return heights.reduce((sum, h) => sum + h, 0) + Math.max(0, heights.length - 1) * GEOMETRY.rowGap;
}

/** Stroke width for an edge: the base width, thicker in proportion to the busiest edge's rate. */
function widthFor(metrics: TrafficMetrics | undefined, busiest: number): number {
  const rate = metrics?.requestsPerSecond;
  if (rate === undefined || busiest <= 0) return GEOMETRY.edge.base;
  const { base, max } = GEOMETRY.edge;
  return base + (max - base) * Math.sqrt(Math.max(0, rate) / busiest);
}

export function layoutTopology(topology: Topology, feed?: TrafficFeed): Layout {
  const G = GEOMETRY;
  const listenerHeights = topology.listeners.map(() => G.listener.h);
  const routeHeights = topology.routes.map(() => G.route.h);
  const serviceHeights = topology.services.map(serviceHeight);
  const upstreamColumn = topology.services.length > 0 ? stack(serviceHeights) + 2 * G.outerPad : 0;
  const content = Math.max(
    G.clients.h,
    G.gateway.h,
    stack(listenerHeights),
    stack(routeHeights),
    upstreamColumn,
  );
  const height = G.top + content + G.bottom;
  const columnTop = (columnHeight: number) => G.top + (content - columnHeight) / 2;

  const place = <T,>(items: T[], heights: number[], x: number, w: number): Array<LaidNode<T>> => {
    let y = columnTop(stack(heights));
    return items.map((item, i) => {
      const node = { x, y, w, h: heights[i]!, item };
      y += heights[i]! + G.rowGap;
      return node;
    });
  };

  const clients: LaidNode<null> = { ...G.clients, y: columnTop(G.clients.h), item: null };
  const gateway: LaidNode<null> = { ...G.gateway, y: columnTop(G.gateway.h), item: null };
  const listeners = place(topology.listeners, listenerHeights, G.listener.x, G.listener.w);
  const routes = place(topology.routes, routeHeights, G.route.x, G.route.w);

  const serviceTop = columnTop(upstreamColumn) + G.outerPad;
  let sy = serviceTop;
  const services: LaidService[] = topology.services.map((service, i) => {
    const h = serviceHeights[i]!;
    const x = G.service.x;
    const instances = service.endpoints.map((endpoint, j) => ({
      x: x + G.service.pad,
      y: sy + G.service.header + j * (G.instance.h + G.instance.gap),
      w: G.service.w - 2 * G.service.pad,
      h: G.instance.h,
      ...endpoint,
    }));
    const laid = { x, y: sy, w: G.service.w, h, item: service, instances, inlet: { x, y: sy + G.service.header / 2 } };
    sy += h + G.rowGap;
    return laid;
  });
  const upstreamBox =
    services.length > 0
      ? {
          x: G.service.x - G.outerPad,
          y: serviceTop - G.outerPad,
          w: G.service.w + 2 * G.outerPad,
          h: upstreamColumn,
        }
      : null;

  const routeRates = Object.values(feed?.routes ?? {}).map((m) => m.requestsPerSecond ?? 0);
  const backendRates = Object.values(feed?.backends ?? {}).map((m) => m.requestsPerSecond ?? 0);
  const busiestRoute = Math.max(0, ...routeRates);
  const busiestBackend = Math.max(0, ...backendRates);

  const edges: LaidEdge[] = [];
  const right = (n: { x: number; w: number }) => n.x + n.w;
  const middle = (n: { y: number; h: number }) => n.y + n.h / 2;

  listeners.forEach((listener, i) => {
    const from = { x: right(clients), y: middle(clients) };
    const to = { x: listener.x, y: middle(listener) };
    edges.push({ id: `ingress:${listener.item.id}`, kind: 'ingress', from, to, path: curve(from, to), width: G.edge.base });
    const feedFrom = { x: right(listener), y: middle(listener) };
    const feedTo = { x: gateway.x, y: spread(gateway.y, gateway.h, listeners.length, i) };
    edges.push({ id: `feed:${listener.item.id}`, kind: 'feed', from: feedFrom, to: feedTo, path: curve(feedFrom, feedTo), width: G.edge.base });
  });

  routes.forEach((route, i) => {
    const from = { x: right(gateway), y: spread(gateway.y, gateway.h, routes.length, i) };
    const to = { x: route.x, y: middle(route) };
    const values = feed?.routes?.[route.item.id];
    const text = formatMetrics(values);
    edges.push({
      id: `route:${route.item.id}`,
      kind: 'route',
      from,
      to,
      path: curve(from, to),
      width: widthFor(values, busiestRoute),
      routeId: route.item.id,
      ...(values && text ? { metrics: { text, x: to.x - 8, y: to.y - 8, values } } : {}),
    });

    route.item.backends.forEach((ref, j) => {
      const service = services.find((s) => s.item.id === ref.backendId);
      if (!service) return;
      const start = { x: right(route), y: spread(route.y, route.h, route.item.backends.length, j) };
      const end = service.inlet;
      const backendValues = feed?.backends?.[ref.backendId];
      const backendText = formatMetrics(backendValues);
      edges.push({
        id: `balance:${route.item.id}:${ref.backendId}:${j}`,
        kind: 'balance',
        from: start,
        to: end,
        path: curve(start, end),
        width: widthFor(backendValues, busiestBackend),
        label: { text: `weight ${ref.weight} · ${formatShare(ref.share)}`, x: start.x + 8, y: start.y - 6 },
        routeId: route.item.id,
        backendId: ref.backendId,
        ...(backendValues && backendText ? { metrics: { text: backendText, x: start.x + 8, y: start.y + 14, values: backendValues } } : {}),
      });
    });
  });

  const centre = (x: number, w: number) => x + w / 2;
  return {
    width: upstreamBox ? upstreamBox.x + upstreamBox.w : right(G.route),
    height,
    clients,
    gateway,
    listeners,
    routes,
    services,
    upstreamBox,
    edges,
    columns: [
      { key: 'clients', x: centre(G.clients.x, G.clients.w) },
      { key: 'listeners', x: centre(G.listener.x, G.listener.w) },
      { key: 'gateway', x: centre(G.gateway.x, G.gateway.w) },
      { key: 'routes', x: centre(G.route.x, G.route.w) },
      { key: 'upstreams', x: centre(G.service.x, G.service.w) },
    ],
  };
}
