/**
 * Live traffic copy (U3c). Kept out of the eager `strings.ts` on purpose: it is only used by the lazy
 * traffic chunk (the Overview and route cards, the charts and the traffic map).
 */
const t_cappedSteps = (n: number) =>
  `${n} ${n === 1 ? 'step is' : 'steps are'} above the largest latency bucket the gateway measures, so ${n === 1 ? 'its value is' : 'their values are'} a lower bound.`;

export const liveTraffic = {
  window: 'Window',
  windows: { '1m': '1 min', '5m': '5 min', '15m': '15 min' },
  unavailable: {
    telemetry_disabled: 'Traffic needs telemetry.metrics_address in the applied configuration.',
    metrics_not_loopback: 'The metrics address is not a loopback address, so the console does not read it.',
    metrics_port_unknown: 'The metrics port is chosen at startup (port 0), so the console cannot find it.',
    metrics_unreachable: 'The gateway metrics endpoint is not answering.',
    metrics_invalid: 'The gateway metrics could not be read.',
    metrics_too_large: 'The gateway metrics answer is too large.',
    warming_up: 'Collecting the first samples…',
    // Browser-side: the console itself did not answer the traffic request.
    request_failed: 'The console did not answer the traffic request. Trying again every 5 seconds.',
  } as Record<string, string>,
  unknownReason: (reason: string) => `Traffic is not available (${reason}).`,
  rps: 'Requests per second',
  p95: 'p95 latency',
  ratio4xx: '4xx share',
  ratio5xx: '5xx share',
  ratioError: 'Upstream failures',
  routes: 'Routes',
  upstreams: 'Upstreams',
  route: 'Route',
  upstream: 'Upstream',
  routeNames: { _none: 'No route matched', _other: 'Other routes' } as Record<string, string>,
  routes5xxNote:
    'A route’s 5xx share is what clients received. It includes the 502 and 504 the gateway answered itself when an upstream failed.',
  upstreamFailuresNote:
    'Upstream failures are requests that got no answer from the upstream: connection refused or reset, a TLS error, a timeout or the request deadline. They are not counted in the 5xx share, which only counts 5xx answers the upstream sent.',
  showTable: 'Show data table',
  hideTable: 'Hide data table',
  tableRegion: (title: string) => `${title}: data`,
  time: 'Time',
  noData: 'No requests in this window.',
  // A capped p95 is a lower bound: the real value is at least this.
  capped: (ms: string) => `≥ ${ms}`,
  cappedNote:
    'Some p95 values are above the largest latency bucket the gateway measures (30 s). They are marked on the chart and shown as a lower bound (≥), not as a measurement.',
  notMeasured: 'not measured',
  noResponses: 'no responses',
  noRequests: 'no requests',
  summary: (title: string, latest: string, max: string, gaps: boolean, cappedSteps = 0, measuredAt?: string) =>
    `${title}: latest ${latest}${measuredAt ? ` (measured at ${measuredAt}; the newest step has no measurement)` : ''}, maximum ${max}${gaps ? ', with gaps where nothing was measured' : ''}.${cappedSteps > 0 ? ` ${t_cappedSteps(cappedSteps)}` : ''}`,
  summaryEmpty: (title: string) => `${title}: nothing was measured in this window.`,
  section: (routeId: string) => `Traffic: ${routeId}`,
  routeIntro: 'The last 15 minutes, measured by the running gateway.',
} as const;
