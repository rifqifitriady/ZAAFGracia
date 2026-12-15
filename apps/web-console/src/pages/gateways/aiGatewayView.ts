import { strings } from '../../i18n/strings';
import { flowAgents, flowProviders, flowRequests, type SampleModel } from './fixtures/aiGateway';

const locale = strings.shell.locale;

/** Filter text matches provider and model name (case-insensitive); 'all' keeps every gateway. */
export function filterModels(models: SampleModel[], query: string, gatewayId: string): SampleModel[] {
  const needle = query.trim().toLowerCase();
  return models.filter(
    (model) =>
      (gatewayId === 'all' || model.gatewayId === gatewayId) &&
      (needle === '' || `${model.provider} ${model.model}`.toLowerCase().includes(needle)),
  );
}

export const formatCount = (value: number) => value.toLocaleString(locale);
export const formatPercent = (ratio: number) => `${Number((ratio * 100).toFixed(1))}%`;
export const formatLatency = (ms: number) => `${ms.toFixed(2)}ms`;
export const formatUsd = (value: number) => `$${value.toFixed(2)}`;

export interface FlowTotals {
  agents: Array<{ name: string; requests: number }>;
  providers: Array<{ id: string; name: string; requests: number; averageLatencyMs: number }>;
  /** Every non-zero connection, for drawing and for the table. */
  links: Array<{ agent: number; provider: number; requests: number }>;
  max: number;
}

/** Sums of the flow matrix, from the fixtures. */
export function flowTotals(): FlowTotals {
  const links = flowRequests.flatMap((row, agent) =>
    row.flatMap((requests, provider) => (requests > 0 ? [{ agent, provider, requests }] : [])),
  );
  return {
    agents: flowAgents.map((name, i) => ({ name, requests: flowRequests[i]!.reduce((a, b) => a + b, 0) })),
    providers: flowProviders.map((p, j) => ({ ...p, requests: flowRequests.reduce((sum, row) => sum + (row[j] ?? 0), 0) })),
    links,
    max: Math.max(1, ...links.map((l) => l.requests)),
  };
}
