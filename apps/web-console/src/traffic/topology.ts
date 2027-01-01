import type { Backend, GatewayConfig, Listener, Route } from '../contract/native-config';
import { matchSummary } from '../pages/routes/routeView';

/**
 * The traffic map's model: what the draft configures, from clients to upstream instances. Built
 * from the draft only; nothing here is observed traffic. Live numbers arrive through
 * `TrafficFeed` when the console reads a running gateway's telemetry (V7 + U3c, `toTrafficMetrics`).
 */

/** Long-lived stream kinds the gateway proxies (V3, see the repository README). */
export type StreamKind = 'grpc' | 'websocket' | 'sse';

export interface TopoListener {
  id: string;
  address: string;
  protocol: Listener['protocol'];
  http2: boolean;
  /** Stream kinds that can reach an upstream through this listener's routes, in a fixed order. */
  streams: StreamKind[];
}

/**
 * One stage of a route's request pipeline, in the order the map draws them: the authentication policies (JWT,
 * introspection, API key, client certificate), then the local rate limits in the order the route lists them, then
 * the route's plugins in the order it lists them, a run of Lua plugins or of Python plugins being one step
 * (docs/design/specs/2026-12-13-core-v4-and-v5-design.md, "Request pipeline"). The authentication steps are drawn
 * in a fixed order for readability: the gateway checks every credential a route binds, so no one of them is first.
 */
export type PipelineStep =
  | { kind: 'jwt'; ids: string[] }
  | { kind: 'introspection'; ids: string[] }
  | { kind: 'apiKey'; ids: string[] }
  | { kind: 'clientCert'; ids: string[] }
  | { kind: 'rateLimit'; ids: string[] }
  | { kind: 'lua'; ids: string[] }
  | { kind: 'python'; ids: string[] };

export interface TopoBackendRef {
  backendId: string;
  weight: number;
  /** This reference's share of the route's traffic, from the weights (0 to 1). */
  share: number;
}

export interface TopoRoute {
  id: string;
  listenerId: string;
  /** False when the route names a listener that is not in the draft. */
  listenerKnown: boolean;
  hostnames: string[];
  /** First match, as in the routes list: "prefix /api" or "= /health". */
  match: string;
  /** The path of every match, without its kind: "/api", "/health". */
  paths: string[];
  methods: string[];
  pipeline: PipelineStep[];
  backends: TopoBackendRef[];
}

export interface TopoEndpoint {
  address: string;
  weight: number;
  /** This endpoint's share of the upstream's traffic, from the weights (0 to 1). */
  share: number;
}

export interface TopoService {
  id: string;
  /** Null for an upstream a route names but the draft does not define. */
  protocol: Backend['protocol'] | null;
  tls: { enabled: boolean; serverName?: string };
  endpoints: TopoEndpoint[];
  /** A route refers to this upstream, but the draft does not define it. */
  missing: boolean;
  /** IDs of the routes that send traffic here. */
  usedBy: string[];
}

export interface Topology {
  name: string;
  listeners: TopoListener[];
  routes: TopoRoute[];
  services: TopoService[];
}

/**
 * Live numbers for one route or one upstream, from a running gateway's telemetry (V7), read
 * through the console (U3c, `toTrafficMetrics`). Every field is optional: a number the gateway
 * did not measure is left out, never shown as 0.
 */
export interface TrafficMetrics {
  /** Requests per second over the feed's window. */
  requestsPerSecond?: number;
  /** Share of responses that were errors (5xx) over the window, 0 to 1. */
  errorRate?: number;
  /** Share of responses that were 4xx over the window, 0 to 1. */
  clientErrorRate?: number;
  /**
   * Upstreams only: share of requests that got no answer from the upstream (connect, TLS, timeout,
   * deadline), 0 to 1. Not part of `errorRate`.
   */
  upstreamFailureRate?: number;
  /** 95th percentile latency over the window, in milliseconds. */
  p95LatencyMs?: number;
  /** p95 is above the largest bucket the gateway measures; `p95LatencyMs` is that bound. */
  p95Capped?: boolean;
}

export interface TrafficFeed {
  /** When the numbers were read (ISO 8601), and the window they cover. */
  observedAt: string;
  windowSeconds: number;
  /** By route ID. */
  routes?: Record<string, TrafficMetrics>;
  /** By upstream (backend) ID. */
  backends?: Record<string, TrafficMetrics>;
}

const STREAM_ORDER: StreamKind[] = ['grpc', 'websocket', 'sse'];

function shares<T extends { weight: number }>(items: T[]): Array<T & { share: number }> {
  const total = items.reduce((sum, item) => sum + Math.max(0, item.weight), 0);
  return items.map((item) => ({ ...item, share: total > 0 ? Math.max(0, item.weight) / total : 0 }));
}

const AUTH_STEPS = [
  ['jwt', 'jwt'],
  ['introspection', 'introspection'],
  ['api_key', 'apiKey'],
  ['client_cert', 'clientCert'],
] as const;

function pipeline(route: Route, config: GatewayConfig): PipelineStep[] {
  const kindOf = (id: string) => config.spec.policies.find((p) => p.id === id)?.kind;
  const steps: PipelineStep[] = [];
  // Every credential a route binds must verify, so no one of them comes first: they are drawn in a fixed order.
  for (const [policyKind, stepKind] of AUTH_STEPS) {
    const ids = route.policy_ids.filter((id) => kindOf(id) === policyKind);
    if (ids.length > 0) steps.push({ kind: stepKind, ids });
  }
  const limits = route.policy_ids.filter((id) => kindOf(id) === 'local_rate_limit');
  if (limits.length > 0) steps.push({ kind: 'rateLimit', ids: limits });
  for (const id of route.plugin_ids) {
    // A plugin the draft does not define is shown as the default kind, Lua.
    const kind = config.spec.plugins.find((p) => p.id === id)?.kind === 'python' ? 'python' : 'lua';
    const last = steps.at(-1);
    if (last && last.kind === kind) last.ids.push(id);
    else steps.push({ kind, ids: [id] });
  }
  return steps;
}

/**
 * Which stream kinds a listener can carry to an upstream, following the gateway's rules (README,
 * V3): gRPC needs an `http2: true` listener and an `HTTP2` upstream; WebSocket is HTTP/1.1
 * `Upgrade: websocket` only, so it needs an `HTTP1` upstream; SSE is a streamed HTTP response and
 * works on any route. Only routes on this listener that reach a defined upstream count.
 */
function streamsFor(listener: Listener, config: GatewayConfig): StreamKind[] {
  const protocols = new Set<Backend['protocol']>();
  for (const route of config.spec.routes) {
    if (route.listener_id !== listener.id) continue;
    for (const ref of route.action.backend_refs) {
      const backend = config.spec.backends.find((b) => b.id === ref.backend_id);
      if (backend) protocols.add(backend.protocol);
    }
  }
  const found = new Set<StreamKind>();
  if (listener.http2 && protocols.has('HTTP2')) found.add('grpc');
  if (protocols.has('HTTP1')) found.add('websocket');
  if (protocols.size > 0) found.add('sse');
  return STREAM_ORDER.filter((kind) => found.has(kind));
}

export function buildTopology(config: GatewayConfig): Topology {
  const { spec } = config;
  const listenerIds = new Set(spec.listeners.map((l) => l.id));

  const routes: TopoRoute[] = spec.routes.map((route) => ({
    id: route.id,
    listenerId: route.listener_id,
    listenerKnown: listenerIds.has(route.listener_id),
    hostnames: [...route.hostnames],
    match: matchSummary(route.matches[0]),
    paths: route.matches.map((m) => m.path.value),
    methods: [...new Set(route.matches.flatMap((m) => m.methods))],
    pipeline: pipeline(route, config),
    backends: shares(route.action.backend_refs.map((ref) => ({ backendId: ref.backend_id, weight: ref.weight }))),
  }));

  // Upstreams in the order routes first use them, then the ones no route uses, then any a route
  // names but the draft lacks (so the map shows the broken reference instead of dropping it).
  const order: string[] = [];
  for (const route of routes) for (const ref of route.backends) if (!order.includes(ref.backendId)) order.push(ref.backendId);
  for (const backend of spec.backends) if (!order.includes(backend.id)) order.push(backend.id);

  const services: TopoService[] = order.map((id) => {
    const backend = spec.backends.find((b) => b.id === id);
    const usedBy = routes.filter((r) => r.backends.some((ref) => ref.backendId === id)).map((r) => r.id);
    if (!backend) return { id, protocol: null, tls: { enabled: false }, endpoints: [], missing: true, usedBy };
    return {
      id,
      protocol: backend.protocol,
      tls: backend.tls.enabled ? { enabled: true, serverName: backend.tls.server_name } : { enabled: false },
      endpoints: shares(backend.endpoints.map((e) => ({ address: e.address, weight: e.weight }))),
      missing: false,
      usedBy,
    };
  });

  return {
    name: config.metadata.name,
    listeners: spec.listeners.map((l) => ({
      id: l.id,
      address: l.address,
      protocol: l.protocol,
      http2: l.http2,
      streams: streamsFor(l, config),
    })),
    routes,
    services,
  };
}

/** "HTTP/1.1", "HTTP · h2c", "HTTPS · HTTP/1.1" or "HTTPS · h2" (h2 is offered through ALPN). */
export function listenerTransport(listener: Pick<TopoListener, 'protocol' | 'http2'>): string {
  if (listener.protocol === 'HTTP') return listener.http2 ? 'HTTP · h2c' : 'HTTP/1.1';
  return listener.http2 ? 'HTTPS · h2' : 'HTTPS · HTTP/1.1';
}

/** "HTTP/1.1" or "HTTP/2", with "over TLS" when the upstream uses TLS (h2c without TLS). */
export function serviceTransport(service: Pick<TopoService, 'protocol' | 'tls'>): string {
  if (service.protocol === null) return '';
  const version = service.protocol === 'HTTP2' ? (service.tls.enabled ? 'HTTP/2' : 'HTTP/2 · h2c') : 'HTTP/1.1';
  return service.tls.enabled ? `${version} over TLS` : version;
}

/**
 * "120 req/s · 0.5% errors · 2% 4xx · p95 42 ms" (plus "· 1% upstream failures" for upstreams), with
 * only the numbers the feed has; null when it has none.
 */
export function formatMetrics(metrics: TrafficMetrics | undefined): string | null {
  if (!metrics) return null;
  const parts: string[] = [];
  if (metrics.requestsPerSecond !== undefined) parts.push(`${formatNumber(metrics.requestsPerSecond)} req/s`);
  if (metrics.errorRate !== undefined) parts.push(`${formatNumber(metrics.errorRate * 100)}% errors`);
  if (metrics.clientErrorRate !== undefined) parts.push(`${formatNumber(metrics.clientErrorRate * 100)}% 4xx`);
  if (metrics.upstreamFailureRate !== undefined) parts.push(`${formatNumber(metrics.upstreamFailureRate * 100)}% upstream failures`);
  // A capped p95 is the largest finite latency bucket bound: the real value is at least that.
  if (metrics.p95LatencyMs !== undefined) parts.push(`p95 ${metrics.p95Capped ? '≥ ' : ''}${formatNumber(metrics.p95LatencyMs)} ms`);
  return parts.length > 0 ? parts.join(' · ') : null;
}

/** One decimal below 100; a small non-zero value is "< 0.1", never "0". Exact zero stays "0". */
export function formatNumber(value: number): string {
  if (value > 0 && value < 0.1) return '< 0.1';
  if (value >= 100) return String(Math.round(value));
  return String(Math.round(value * 10) / 10);
}

/** Share as a whole percent, "100%" or "33%". */
export function formatShare(share: number): string {
  return `${Math.round(share * 100)}%`;
}

/** The three groups the map and the table draw listeners in, in this order. */
export type ListenerGroupKey = 'https' | 'http' | 'grpc';
export const LISTENER_GROUP_ORDER: readonly ListenerGroupKey[] = ['https', 'http', 'grpc'];

/**
 * Which group a listener is drawn in. A listener whose streams include gRPC, or that serves h2c (plain
 * HTTP with `http2`), is "gRPC / HTTP/2", also when it has TLS; other TLS listeners are "HTTPS" and the
 * remaining plain ones "HTTP".
 */
export function listenerGroup(listener: Pick<TopoListener, 'protocol' | 'http2' | 'streams'>): ListenerGroupKey {
  if (listener.streams.includes('grpc')) return 'grpc';
  if (listener.protocol === 'HTTP') return listener.http2 ? 'grpc' : 'http';
  return 'https';
}

const byAddress = (a: TopoListener, b: TopoListener) =>
  a.address.localeCompare(b.address, 'en', { numeric: true }) || a.id.localeCompare(b.id, 'en', { numeric: true });

/** Listeners by group in the fixed group order, each group sorted by address; a group without listeners is left out. */
export function groupListeners(listeners: readonly TopoListener[]): Array<{ key: ListenerGroupKey; listeners: TopoListener[] }> {
  return LISTENER_GROUP_ORDER.map((key) => ({
    key,
    listeners: listeners.filter((l) => listenerGroup(l) === key).sort(byAddress),
  })).filter((group) => group.listeners.length > 0);
}

/** What a hover or a selection lights up on the map: the routes, the listeners they sit on and the upstreams they send to. */
export interface Highlight {
  routes: ReadonlySet<string>;
  listeners: ReadonlySet<string>;
  backends: ReadonlySet<string>;
}

export function highlightFor(topology: Topology, routeIds: ReadonlySet<string>): Highlight {
  const routes = new Set<string>();
  const listeners = new Set<string>();
  const backends = new Set<string>();
  for (const route of topology.routes) {
    if (!routeIds.has(route.id)) continue;
    routes.add(route.id);
    listeners.add(route.listenerId);
    for (const ref of route.backends) backends.add(ref.backendId);
  }
  return { routes, listeners, backends };
}

/** The table's search: route id, host name, the path of any match or upstream id, ignoring case; a blank query matches every route. */
export function routeMatchesQuery(route: TopoRoute, query: string): boolean {
  const needle = query.trim().toLowerCase();
  if (needle === '') return true;
  return [route.id, ...route.hostnames, ...route.paths, ...route.backends.map((ref) => ref.backendId)].some((text) =>
    text.toLowerCase().includes(needle),
  );
}
