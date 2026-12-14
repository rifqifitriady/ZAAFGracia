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
    telemetry_disabled: 'Traffic needs telemetry.metrics_address in the configuration the gateway runs.',
    metrics_not_loopback: 'The metrics address is not a loopback address, so the console does not read it.',
    metrics_port_unknown: 'The metrics port is chosen at startup (port 0), so the console cannot find it.',
    metrics_unreachable: 'The gateway metrics endpoint is not answering.',
    metrics_invalid: 'The gateway metrics could not be read.',
    metrics_too_large: 'The gateway metrics answer is too large.',
    warming_up: 'Collecting the first samples…',
    // Apply mode: the metrics address is read from the configuration gatewayd reports it runs.
    gateway_unreachable:
      'The gateway’s admin socket is not answering, so the console cannot tell which configuration, and which metrics address, it runs.',
    running_config_unknown:
      'The gateway runs a configuration the console does not have (neither the live file nor a kept revision), so the console cannot tell which metrics address to read.',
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
  // `gaps`: steps where the gateway measured nothing. `idle`: steps that measured zero requests, so a ratio or p95 has nothing to divide.
  summary: (
    title: string,
    latest: string,
    max: string,
    holes: { gaps: boolean; idle: boolean },
    cappedSteps = 0,
    newest?: { at: string; idle: boolean },
  ) => {
    const why = [holes.gaps && 'with gaps where nothing was measured', holes.idle && 'with steps without requests'].filter(Boolean).join(', ');
    const note = newest ? ` (measured at ${newest.at}; the newest step ${newest.idle ? 'had no requests' : 'has no measurement'})` : '';
    return `${title}: latest ${latest}${note}, maximum ${max}${why ? `, ${why}` : ''}.${cappedSteps > 0 ? ` ${t_cappedSteps(cappedSteps)}` : ''}`;
  },
  summaryEmpty: (title: string) => `${title}: nothing was measured in this window.`,
  summaryIdle: (title: string) => `${title}: no requests in this window.`,
  section: (routeId: string) => `Traffic: ${routeId}`,
  routeIntro: 'The last 15 minutes, measured by the running gateway.',
} as const;
