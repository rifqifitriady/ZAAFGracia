import {
  formatMetrics,
  formatShare,
  groupListeners,
  type ListenerGroupKey,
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
  listener: { w: 184, h: 84 },
  gateway: { w: 144, h: 168 },
  route: { w: 208, h: 96 },
  /** The upstream column; its x follows the routes column, see `gap.upstream`. */
  service: { w: 260, header: 60, pad: 16 },
  instance: { h: 40, gap: 8 },
  /** Dotted box around all upstreams. */
  outerPad: 12,
  edge: { base: 1.5, max: 6 },
  /**
   * Space between columns. The three gaps in front of the routes start at `base` and grow by
   * `perExtraEdge` for every edge over `freeEdges`, up to `max` (see `columnGap`). The gap to the
   * upstreams is wide enough for the weight labels and stays `upstream`.
   */
  gap: { base: 120, perExtraEdge: 8, freeEdges: 4, max: 240, upstream: 120 },
  /** Listener group boxes: inner pad, space to the next box, and the strip that holds the label. */
  group: { pad: 12, gap: 20, header: 28 },
} as const;

/** The gap between two columns that carry `edges` edges. */
export function columnGap(edges: number): number {
  const { base, perExtraEdge, freeEdges, max } = GEOMETRY.gap;
  return Math.min(max, base + perExtraEdge * Math.max(0, edges - freeEdges));
}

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
  /** Listener ID for ingress and feed edges. */
  listenerId?: string;
}

/** The labelled box around the listeners of one group. */
export interface LaidGroup {
  key: ListenerGroupKey;
  x: number;
  y: number;
  w: number;
  h: number;
}

export interface Layout {
  width: number;
  height: number;
  clients: LaidNode<null>;
  gateway: LaidNode<null>;
  listeners: LaidNode<TopoListener>[];
  groups: LaidGroup[];
  routes: LaidNode<TopoRoute>[];
  services: LaidService[];
  /** The dotted box around every upstream group; null when there are none. */
  upstreamBox: { x: number; y: number; w: number; h: number } | null;
  edges: LaidEdge[];
  /** The gaps in front of the listeners, the gateway and the routes, each from its own edge count. */
  gaps: { clients: number; listeners: number; gateway: number };
  /** The span between the routes and the upstream column, where the "Load balancing" caption is centred. */
  upstreamGap: { from: number; to: number };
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
  const grouped = groupListeners(topology.listeners);
  const groupHeights = grouped.map(
    (group) => G.group.header + stack(group.listeners.map(() => G.listener.h)) + G.group.pad,
  );
  const listenerColumn =
    grouped.length === 0 ? 0 : groupHeights.reduce((sum, h) => sum + h, 0) + (grouped.length - 1) * G.group.gap;
  const routeHeights = topology.routes.map(() => G.route.h);
  const serviceHeights = topology.services.map(serviceHeight);
  const upstreamColumn = topology.services.length > 0 ? stack(serviceHeights) + 2 * G.outerPad : 0;
  const content = Math.max(
    G.clients.h,
    G.gateway.h,
    listenerColumn,
    stack(routeHeights),
    upstreamColumn,
  );
  const height = G.top + content + G.bottom;
  const columnTop = (columnHeight: number) => G.top + (content - columnHeight) / 2;
  const gaps = {
    clients: columnGap(topology.listeners.length),
    listeners: columnGap(topology.listeners.length),
    gateway: columnGap(topology.routes.length),
  };
  const listenerX = G.clients.x + G.clients.w + gaps.clients;
  const gatewayX = listenerX + G.listener.w + gaps.listeners;
  const routeX = gatewayX + G.gateway.w + gaps.gateway;
  const serviceX = routeX + G.route.w + G.gap.upstream;

  const place = <T,>(items: T[], heights: number[], x: number, w: number): Array<LaidNode<T>> => {
    let y = columnTop(stack(heights));
    return items.map((item, i) => {
      const node = { x, y, w, h: heights[i]!, item };
      y += heights[i]! + G.rowGap;
      return node;
    });
  };

  const clients: LaidNode<null> = { ...G.clients, y: columnTop(G.clients.h), item: null };
  const gateway: LaidNode<null> = { ...G.gateway, x: gatewayX, y: columnTop(G.gateway.h), item: null };
  const groups: LaidGroup[] = [];
  const listeners: Array<LaidNode<TopoListener>> = [];
  let groupY = columnTop(listenerColumn);
  grouped.forEach((group, i) => {
    groups.push({ key: group.key, x: listenerX - G.group.pad, y: groupY, w: G.listener.w + 2 * G.group.pad, h: groupHeights[i]! });
    let y = groupY + G.group.header;
    for (const item of group.listeners) {
      listeners.push({ x: listenerX, y, w: G.listener.w, h: G.listener.h, item });
      y += G.listener.h + G.rowGap;
    }
    groupY += groupHeights[i]! + G.group.gap;
  });
  const routes = place(topology.routes, routeHeights, routeX, G.route.w);

  const serviceTop = columnTop(upstreamColumn) + G.outerPad;
  let sy = serviceTop;
  const services: LaidService[] = topology.services.map((service, i) => {
    const h = serviceHeights[i]!;
    const x = serviceX;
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
          x: serviceX - G.outerPad,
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
    edges.push({ id: `ingress:${listener.item.id}`, kind: 'ingress', from, to, path: curve(from, to), width: G.edge.base, listenerId: listener.item.id });
    const feedFrom = { x: right(listener), y: middle(listener) };
    const feedTo = { x: gateway.x, y: spread(gateway.y, gateway.h, listeners.length, i) };
    edges.push({ id: `feed:${listener.item.id}`, kind: 'feed', from: feedFrom, to: feedTo, path: curve(feedFrom, feedTo), width: G.edge.base, listenerId: listener.item.id });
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
    width: upstreamBox ? upstreamBox.x + upstreamBox.w : routeX + G.route.w,
    height,
    clients,
    gateway,
    listeners,
    groups,
    routes,
    services,
    upstreamBox,
    edges,
    gaps,
    upstreamGap: { from: routeX + G.route.w, to: serviceX },
    columns: [
      { key: 'clients', x: centre(G.clients.x, G.clients.w) },
      { key: 'listeners', x: centre(listenerX, G.listener.w) },
      { key: 'gateway', x: centre(gatewayX, G.gateway.w) },
      { key: 'routes', x: centre(routeX, G.route.w) },
      { key: 'upstreams', x: centre(serviceX, G.service.w) },
    ],
  };
}
