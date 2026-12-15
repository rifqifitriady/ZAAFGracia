/**
 * SAMPLE DATA for the AI Gateway pages (models, dashboard, consumption flow). This product has no AI gateway
 * backend, so nothing here is measured: every count, latency and cost is invented to preview the layout.
 * Provider names are the public names of model providers; nothing here is a real account or usage.
 */
export interface SampleAiGateway {
  id: string;
  name: string;
}

export const sampleAiGateways: SampleAiGateway[] = [
  { id: 'gw-prod', name: 'ai-gateway-prod' },
  { id: 'gw-staging', name: 'ai-gateway-staging' },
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
  { id: 'm1', provider: 'Anthropic', model: 'anthropic/model-large', tokens: 1_842_000, errorRate: 0.004, averageLatencyMs: 912.4, agents: 3, gatewayId: 'gw-prod' },
  { id: 'm2', provider: 'Anthropic', model: 'anthropic/model-fast', tokens: 3_260_500, errorRate: 0.002, averageLatencyMs: 311.9, agents: 2, gatewayId: 'gw-prod' },
  { id: 'm3', provider: 'OpenAI', model: 'openai/general-4', tokens: 2_104_300, errorRate: 0.011, averageLatencyMs: 745.2, agents: 4, gatewayId: 'gw-prod' },
  { id: 'm4', provider: 'OpenAI', model: 'openai/general-mini', tokens: 5_880_000, errorRate: 0.006, averageLatencyMs: 288.7, agents: 1, gatewayId: 'gw-staging' },
  { id: 'm5', provider: 'Azure', model: 'azure/chat-deployment-1', tokens: 940_100, errorRate: 0.0, averageLatencyMs: 534.0, agents: 2, gatewayId: 'gw-prod' },
  { id: 'm6', provider: 'Mistral', model: 'mistral/small', tokens: 412_000, errorRate: 0.019, averageLatencyMs: 402.5, agents: 0, gatewayId: 'gw-staging' },
  { id: 'm7', provider: 'Gemini', model: 'gemini/flash', tokens: 1_230_800, errorRate: 0.003, averageLatencyMs: 356.1, agents: 1, gatewayId: 'gw-prod' },
  { id: 'm8', provider: 'Bedrock', model: 'bedrock/text-express', tokens: 0, errorRate: 0, averageLatencyMs: 0, agents: 0, gatewayId: 'gw-staging' },
  { id: 'm9', provider: 'HuggingFace', model: 'huggingface/instruct-7b', tokens: 76_400, errorRate: 0.042, averageLatencyMs: 1480.3, agents: 0, gatewayId: 'gw-staging' },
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

/** Counts for the last 24 hours; the other ranges scale them. */
const base24h = {
  modelUsage: [
    { label: 'model-large', value: 18 },
    { label: 'general-4', value: 16 },
    { label: 'general-mini', value: 4 },
    { label: 'model-fast', value: 4 },
  ],
  providerUsage: [
    { label: 'azure', value: 21 },
    { label: 'openai', value: 17 },
    { label: 'anthropic', value: 9 },
  ],
  statusCodes: [
    { label: '2xx', value: 38 },
    { label: '4xx', value: 6 },
    { label: '5xx', value: 3 },
  ],
  security: [
    { route: 'chat-large', status400: 2, status429: 2 },
    { route: 'chat-general', status400: 2, status429: 0 },
    { route: 'chat-mini', status400: 1, status429: 0 },
    { route: 'chat-azure', status400: 1, status429: 0 },
    { route: 'embed-fast', status400: 0, status429: 1 },
    { route: 'embed-azure', status400: 0, status429: 1 },
  ],
  consumerTokens: [
    { label: 'storefront-app', value: 2_410_000 },
    { label: 'support-agent', value: 1_730_000 },
    { label: 'report-job', value: 820_000 },
    { label: 'search-service', value: 310_000 },
  ],
  consumerCost: [
    { label: 'storefront-app', value: 48.2 },
    { label: 'support-agent', value: 34.6 },
    { label: 'report-job', value: 16.4 },
    { label: 'search-service', value: 6.2 },
  ],
};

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
        { name: 'openai', values: wave(n, 0, 3200) },
        { name: 'azure', values: wave(n, 4, 1900) },
        { name: 'anthropic', values: wave(n, 7, 1400) },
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

export const flowAgents: string[] = ['support-agent', 'billing-agent', 'search-agent', 'report-agent'];

export const flowProviders: FlowProvider[] = [
  { id: 'openai', name: 'openai', averageLatencyMs: 745 },
  { id: 'azure', name: 'azure', averageLatencyMs: 534 },
  { id: 'mistral', name: 'mistral', averageLatencyMs: 402 },
  { id: 'gemini', name: 'gemini', averageLatencyMs: 356 },
  { id: 'bedrock', name: 'bedrock', averageLatencyMs: 0 },
  { id: 'huggingface', name: 'huggingface', averageLatencyMs: 1480 },
];

/** Requests in the last 30 days, per agent then per provider (same order as above). Zero draws no line. */
export const flowRequests: number[][] = [
  [1240, 310, 0, 90, 0, 0],
  [420, 880, 55, 0, 0, 0],
  [0, 140, 260, 730, 0, 12],
  [610, 0, 0, 205, 0, 40],
];
