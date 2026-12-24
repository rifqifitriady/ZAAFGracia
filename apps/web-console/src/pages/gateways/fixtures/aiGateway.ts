/**
 * SAMPLE DATA for the AI Gateway pages (models, dashboard, consumption flow). This product has no AI gateway
 * backend, so nothing here is measured: every count, latency and cost is invented to preview the layout.
 * Provider and model names are made up (alpha, omega, cobalt, ...); nothing here is a real account or usage.
 */
export interface SampleAiGateway {
  id: string;
  name: string;
}

export const sampleAiGateways: SampleAiGateway[] = [
  { id: 'gw-prod', name: 'ai-gateway-prod' },
  { id: 'gw-staging', name: 'ai-gateway-staging' },
  { id: 'gw-eu', name: 'ai-gateway-eu' },
  { id: 'gw-batch', name: 'ai-gateway-batch' },
];

export interface SampleModel {
  id: string;
  provider: string;
  model: string;
  tokens: number;
  /** 0 to 1. */
  errorRate: number;
  averageLatencyMs: number;
  agents: number;
  gatewayId: string;
}

export const sampleModels: SampleModel[] = [
  { id: 'm1', provider: 'Alpha', model: 'alpha/model-large', tokens: 1_842_000, errorRate: 0.004, averageLatencyMs: 912.4, agents: 3, gatewayId: 'gw-prod' },
  { id: 'm2', provider: 'Alpha', model: 'alpha/model-fast', tokens: 3_260_500, errorRate: 0.002, averageLatencyMs: 311.9, agents: 2, gatewayId: 'gw-prod' },
  { id: 'm3', provider: 'Omega', model: 'omega/general-4', tokens: 2_104_300, errorRate: 0.011, averageLatencyMs: 745.2, agents: 4, gatewayId: 'gw-prod' },
  { id: 'm4', provider: 'Omega', model: 'omega/general-mini', tokens: 5_880_000, errorRate: 0.006, averageLatencyMs: 288.7, agents: 1, gatewayId: 'gw-staging' },
  { id: 'm5', provider: 'Cobalt', model: 'cobalt/chat-deployment-1', tokens: 940_100, errorRate: 0.0, averageLatencyMs: 534.0, agents: 2, gatewayId: 'gw-prod' },
  { id: 'm6', provider: 'Delta', model: 'delta/small', tokens: 412_000, errorRate: 0.019, averageLatencyMs: 402.5, agents: 0, gatewayId: 'gw-staging' },
  { id: 'm7', provider: 'Gamma', model: 'gamma/flash', tokens: 1_230_800, errorRate: 0.003, averageLatencyMs: 356.1, agents: 1, gatewayId: 'gw-prod' },
  { id: 'm8', provider: 'Epsilon', model: 'epsilon/text-express', tokens: 0, errorRate: 0, averageLatencyMs: 0, agents: 0, gatewayId: 'gw-staging' },
  { id: 'm9', provider: 'Zeta', model: 'zeta/instruct-7b', tokens: 76_400, errorRate: 0.042, averageLatencyMs: 1480.3, agents: 0, gatewayId: 'gw-staging' },
  { id: 'm10', provider: 'Alpha', model: 'alpha/embedding-v1', tokens: 8_420_000, errorRate: 0.001, averageLatencyMs: 96.2, agents: 4, gatewayId: 'gw-prod' },
  { id: 'm11', provider: 'Alpha', model: 'alpha/model-vision', tokens: 610_200, errorRate: 0.013, averageLatencyMs: 1320.8, agents: 1, gatewayId: 'gw-eu' },
  { id: 'm12', provider: 'Omega', model: 'omega/general-4-long', tokens: 1_120_400, errorRate: 0.016, averageLatencyMs: 1604.1, agents: 2, gatewayId: 'gw-eu' },
  { id: 'm13', provider: 'Omega', model: 'omega/embed-small', tokens: 6_730_000, errorRate: 0.002, averageLatencyMs: 74.5, agents: 3, gatewayId: 'gw-prod' },
  { id: 'm14', provider: 'Gamma', model: 'gamma/pro', tokens: 905_300, errorRate: 0.007, averageLatencyMs: 868.9, agents: 2, gatewayId: 'gw-prod' },
  { id: 'm15', provider: 'Gamma', model: 'gamma/flash-lite', tokens: 4_115_900, errorRate: 0.004, averageLatencyMs: 241.3, agents: 3, gatewayId: 'gw-eu' },
  { id: 'm16', provider: 'Cobalt', model: 'cobalt/chat-deployment-2', tokens: 1_502_700, errorRate: 0.005, averageLatencyMs: 612.7, agents: 2, gatewayId: 'gw-eu' },
  { id: 'm17', provider: 'Cobalt', model: 'cobalt/embed-deployment', tokens: 3_906_000, errorRate: 0.001, averageLatencyMs: 88.4, agents: 2, gatewayId: 'gw-prod' },
  { id: 'm18', provider: 'Delta', model: 'delta/medium', tokens: 788_900, errorRate: 0.021, averageLatencyMs: 951.6, agents: 1, gatewayId: 'gw-staging' },
  { id: 'm19', provider: 'Delta', model: 'delta/large', tokens: 301_500, errorRate: 0.034, averageLatencyMs: 2210.4, agents: 0, gatewayId: 'gw-batch' },
  { id: 'm20', provider: 'Epsilon', model: 'epsilon/text-lite', tokens: 1_640_000, errorRate: 0.009, averageLatencyMs: 402.2, agents: 1, gatewayId: 'gw-batch' },
  { id: 'm21', provider: 'Sigma', model: 'sigma/summarize-1', tokens: 2_380_100, errorRate: 0.006, averageLatencyMs: 534.9, agents: 2, gatewayId: 'gw-batch' },
  { id: 'm22', provider: 'Sigma', model: 'sigma/classify-1', tokens: 5_012_300, errorRate: 0.003, averageLatencyMs: 143.7, agents: 3, gatewayId: 'gw-batch' },
  { id: 'm23', provider: 'Kappa', model: 'kappa/chat-xl', tokens: 197_800, errorRate: 0.058, averageLatencyMs: 3120.5, agents: 0, gatewayId: 'gw-staging' },
  { id: 'm24', provider: 'Kappa', model: 'kappa/chat-mini', tokens: 2_745_600, errorRate: 0.008, averageLatencyMs: 322.0, agents: 2, gatewayId: 'gw-eu' },
];

// ---- Dashboard ---------------------------------------------------------------------------------------------

export type TimeRange = '1h' | '24h' | '7d';
export const timeRanges: TimeRange[] = ['1h', '24h', '7d'];

export interface Datum {
  label: string;
  value: number;
}

export interface SecurityRow {
  route: string;
  /** Rejected requests by status code. */
  status400: number;
  status429: number;
}

export interface TokenSeries {
  /** One label per point, oldest first. */
  times: string[];
  series: Array<{ name: string; values: number[] }>;
}

export interface DashboardData {
  modelUsage: Datum[];
  providerUsage: Datum[];
  statusCodes: Datum[];
  security: SecurityRow[];
  tokens: TokenSeries;
  consumerTokens: Datum[];
  /** US dollars. */
  consumerCost: Datum[];
}

/** Requests per model in the last 24 hours (thousands), with the provider that serves the model. */
const modelRequests: Array<{ label: string; provider: string; value: number }> = [
  { label: 'model-large', provider: 'alpha', value: 18 },
  { label: 'general-4', provider: 'omega', value: 16 },
  { label: 'general-mini', provider: 'omega', value: 4 },
  { label: 'model-fast', provider: 'alpha', value: 4 },
  { label: 'embedding-v1', provider: 'alpha', value: 22 },
  { label: 'embed-small', provider: 'omega', value: 14 },
  { label: 'chat-deployment-1', provider: 'cobalt', value: 12 },
  { label: 'flash', provider: 'gamma', value: 11 },
  { label: 'embed-deployment', provider: 'cobalt', value: 10 },
  { label: 'chat-deployment-2', provider: 'cobalt', value: 9 },
  { label: 'classify-1', provider: 'sigma', value: 9 },
  { label: 'flash-lite', provider: 'gamma', value: 8 },
  { label: 'summarize-1', provider: 'sigma', value: 7 },
  { label: 'pro', provider: 'gamma', value: 6 },
  { label: 'chat-mini', provider: 'kappa', value: 6 },
  { label: 'text-lite', provider: 'epsilon', value: 5 },
  { label: 'general-4-long', provider: 'omega', value: 5 },
  { label: 'medium', provider: 'delta', value: 3 },
  { label: 'model-vision', provider: 'alpha', value: 3 },
  { label: 'small', provider: 'delta', value: 2 },
];

/** Rejected requests per route in the last 24 hours. */
const securityRows: SecurityRow[] = [
  { route: 'chat-large', status400: 2, status429: 2 },
  { route: 'chat-general', status400: 2, status429: 0 },
  { route: 'chat-mini', status400: 1, status429: 0 },
  { route: 'chat-cobalt', status400: 1, status429: 0 },
  { route: 'embed-fast', status400: 0, status429: 1 },
  { route: 'embed-cobalt', status400: 0, status429: 1 },
  { route: 'embed-small', status400: 1, status429: 3 },
  { route: 'flash-chat', status400: 2, status429: 1 },
  { route: 'summarize', status400: 0, status429: 2 },
  { route: 'classify', status400: 3, status429: 4 },
  { route: 'vision', status400: 1, status429: 0 },
  { route: 'chat-xl', status400: 2, status429: 0 },
];

/** Tokens per consumer in the last 24 hours. Cost is derived at a flat 20 US dollars per million tokens. */
const consumerUsage: Datum[] = [
  { label: 'storefront-app', value: 2_410_000 },
  { label: 'recommend-engine', value: 2_050_000 },
  { label: 'support-agent', value: 1_730_000 },
  { label: 'fraud-scoring', value: 1_320_000 },
  { label: 'mobile-app', value: 1_180_000 },
  { label: 'email-digest', value: 960_000 },
  { label: 'catalog-enricher', value: 880_000 },
  { label: 'report-job', value: 820_000 },
  { label: 'chat-widget', value: 770_000 },
  { label: 'moderation-queue', value: 690_000 },
  { label: 'translation-service', value: 540_000 },
  { label: 'billing-assistant', value: 470_000 },
  { label: 'analytics-batch', value: 430_000 },
  { label: 'onboarding-bot', value: 360_000 },
  { label: 'search-service', value: 310_000 },
  { label: 'docs-search', value: 290_000 },
  { label: 'notification-ranker', value: 240_000 },
  { label: 'qa-testbench', value: 180_000 },
  { label: 'partner-portal', value: 150_000 },
  { label: 'admin-tools', value: 90_000 },
];

const providerTotals = (): Datum[] => {
  const totals = new Map<string, number>();
  for (const m of modelRequests) totals.set(m.provider, (totals.get(m.provider) ?? 0) + m.value);
  return [...totals].map(([label, value]) => ({ label, value })).sort((a, b) => b.value - a.value);
};

/**
 * Counts for the last 24 hours; the other ranges scale them. The tiles agree with each other: the models,
 * the providers and the status codes all add up to the same number of requests, the 4xx answers are the
 * rejections of the security report, and the cost of a consumer follows from its tokens.
 */
const base24h = (() => {
  const total = modelRequests.reduce((sum, m) => sum + m.value, 0);
  const rejected = securityRows.reduce((sum, r) => sum + r.status400 + r.status429, 0);
  const serverErrors = 9;
  return {
    modelUsage: modelRequests.map(({ label, value }) => ({ label, value })),
    providerUsage: providerTotals(),
    statusCodes: [
      { label: '2xx', value: total - rejected - serverErrors },
      { label: '4xx', value: rejected },
      { label: '5xx', value: serverErrors },
    ],
    security: securityRows,
    consumerTokens: consumerUsage,
    consumerCost: consumerUsage.map((d) => ({ label: d.label, value: Number(((d.value / 1_000_000) * 20).toFixed(2)) })),
  };
})();

const FACTOR: Record<TimeRange, number> = { '1h': 0.05, '24h': 1, '7d': 6.5 };
const POINTS: Record<TimeRange, number> = { '1h': 12, '24h': 24, '7d': 28 };
const STEP_MINUTES: Record<TimeRange, number> = { '1h': 5, '24h': 60, '7d': 360 };

const scale = (data: Datum[], factor: number, round = true): Datum[] =>
  data.map((d) => ({ ...d, value: round ? Math.max(1, Math.round(d.value * factor)) : Number((d.value * factor).toFixed(2)) }));

/** A deterministic wave with a few spikes, so the sample line chart looks like traffic and never changes. */
function wave(points: number, phase: number, amplitude: number): number[] {
  return Array.from({ length: points }, (_, i) => {
    const spike = (i + phase) % 9 === 0 ? 2.4 : 1;
    return Math.round(amplitude * (0.35 + 0.3 * Math.sin((i + phase) / 2.3) ** 2) * spike);
  });
}

function timeLabels(range: TimeRange): string[] {
  // A fixed "now" of 16 Dec 2025 12:00 UTC, so labels do not depend on the clock.
  const end = Date.UTC(2025, 11, 16, 12, 0);
  const step = STEP_MINUTES[range] * 60_000;
  return Array.from({ length: POINTS[range] }, (_, i) => {
    const at = new Date(end - (POINTS[range] - 1 - i) * step);
    const day = `${at.getUTCDate()} Dec`;
    const hhmm = `${String(at.getUTCHours()).padStart(2, '0')}:${String(at.getUTCMinutes()).padStart(2, '0')}`;
    return range === '7d' ? `${day} ${hhmm}` : hhmm;
  });
}

export function dashboardFor(range: TimeRange): DashboardData {
  const f = FACTOR[range];
  const n = POINTS[range];
  return {
    modelUsage: scale(base24h.modelUsage, f),
    providerUsage: scale(base24h.providerUsage, f),
    statusCodes: scale(base24h.statusCodes, f),
    security: base24h.security.map((row) => ({
      route: row.route,
      status400: Math.round(row.status400 * f),
      status429: Math.round(row.status429 * f),
    })),
    tokens: {
      times: timeLabels(range),
      series: [
        { name: 'omega', values: wave(n, 0, 3200) },
        { name: 'cobalt', values: wave(n, 4, 1900) },
        { name: 'alpha', values: wave(n, 7, 1400) },
        { name: 'gamma', values: wave(n, 2, 1100) },
        { name: 'sigma', values: wave(n, 5, 800) },
      ],
    },
    consumerTokens: scale(base24h.consumerTokens, f),
    consumerCost: scale(base24h.consumerCost, f, false),
  };
}

// ---- Consumption flow --------------------------------------------------------------------------------------

export interface FlowProvider {
  id: string;
  name: string;
  averageLatencyMs: number;
}

export const flowAgents: string[] = [
  'support-agent',
  'billing-agent',
  'search-agent',
  'report-agent',
  'storefront-agent',
  'recommend-agent',
  'fraud-agent',
  'mobile-agent',
  'digest-agent',
  'catalog-agent',
  'widget-agent',
  'moderation-agent',
  'translate-agent',
  'analytics-agent',
  'onboarding-agent',
  'docs-agent',
  'ranking-agent',
  'qa-agent',
  'partner-agent',
  'admin-agent',
];

export const flowProviders: FlowProvider[] = [
  { id: 'omega', name: 'omega', averageLatencyMs: 745 },
  { id: 'cobalt', name: 'cobalt', averageLatencyMs: 534 },
  { id: 'delta', name: 'delta', averageLatencyMs: 402 },
  { id: 'gamma', name: 'gamma', averageLatencyMs: 356 },
  { id: 'epsilon', name: 'epsilon', averageLatencyMs: 0 },
  { id: 'zeta', name: 'zeta', averageLatencyMs: 1480 },
  { id: 'alpha', name: 'alpha', averageLatencyMs: 612 },
  { id: 'sigma', name: 'sigma', averageLatencyMs: 338 },
  { id: 'kappa', name: 'kappa', averageLatencyMs: 1260 },
];

/**
 * Requests in the last 30 days, per agent then per provider (same order as above). Zero draws no line:
 * epsilon has no traffic at all and the last agent has none.
 */
export const flowRequests: number[][] = [
  [1240, 310, 0, 90, 0, 0, 150, 0, 0],
  [420, 880, 55, 0, 0, 0, 0, 95, 0],
  [0, 140, 260, 730, 0, 12, 320, 0, 0],
  [610, 0, 0, 205, 0, 40, 0, 410, 25],
  [0, 0, 15, 28, 0, 0, 810, 0, 0],
  [0, 0, 0, 0, 0, 960, 15, 0, 0],
  [160, 0, 0, 60, 0, 0, 0, 0, 28],
  [340, 0, 0, 0, 0, 0, 0, 810, 0],
  [0, 0, 0, 455, 0, 0, 340, 0, 0],
  [15, 0, 0, 0, 0, 0, 0, 60, 0],
  [0, 340, 0, 28, 0, 280, 0, 0, 0],
  [455, 0, 340, 0, 0, 60, 0, 0, 0],
  [0, 28, 0, 0, 0, 340, 15, 0, 0],
  [0, 0, 0, 0, 0, 120, 690, 0, 160],
  [0, 690, 42, 0, 0, 0, 0, 520, 690],
  [0, 280, 960, 0, 0, 215, 0, 0, 0],
  [0, 0, 28, 0, 0, 280, 0, 0, 28],
  [0, 15, 960, 0, 0, 0, 0, 215, 160],
  [0, 0, 120, 0, 0, 0, 520, 0, 0],
  [0, 0, 0, 0, 0, 0, 0, 0, 0],
];
