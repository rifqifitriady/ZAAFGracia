import type { BackendTrafficRow, RouteTrafficRow, TrafficResponse } from '../api/types';
import type { TrafficFeed, TrafficMetrics } from './topology';

/** Only the numbers the gateway measured: a null stays out of the feed, so the map never shows it as 0. */
function metrics(row: RouteTrafficRow | BackendTrafficRow): TrafficMetrics {
  const out: TrafficMetrics = {};
  if (row.rps !== null) out.requestsPerSecond = row.rps;
  if (row.ratio_5xx !== null) out.errorRate = row.ratio_5xx;
  if (row.ratio_4xx !== null) out.clientErrorRate = row.ratio_4xx;
  if ('ratio_error' in row && row.ratio_error !== null) out.upstreamFailureRate = row.ratio_error;
  if (row.p95_ms !== null) {
    out.p95LatencyMs = row.p95_ms;
    if (row.p95_capped) out.p95Capped = true;
  }
  return out;
}

/**
 * The traffic map's feed (`TrafficFeed` with `TrafficMetrics` per route and upstream, the names the
 * redesign's map uses) from `GET /api/runtime/traffic`. Null when traffic is unavailable: the map then
 * keeps its notice instead of drawing invented numbers.
 */
export function toTrafficMetrics(response: TrafficResponse | null): TrafficFeed | null {
  if (!response?.available) return null;
  return {
    observedAt: new Date(response.to_ms).toISOString(),
    windowSeconds: response.window_s,
    routes: Object.fromEntries(response.routes.map((row) => [row.route_id, metrics(row)])),
    backends: Object.fromEntries(response.backends.map((row) => [row.backend_id, metrics(row)])),
  };
}
