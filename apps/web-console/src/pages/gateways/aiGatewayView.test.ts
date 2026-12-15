import { describe, expect, it } from 'vitest';
import { filterModels, flowTotals, formatCount, formatLatency, formatPercent, formatUsd } from './aiGatewayView';
import { dashboardFor, flowAgents, flowProviders, flowRequests, sampleModels } from './fixtures/aiGateway';

describe('AI gateway view model', () => {
  it('filters models by provider or model name and by gateway', () => {
    expect(filterModels(sampleModels, '', 'all')).toHaveLength(9);
    expect(filterModels(sampleModels, 'openai', 'all').map((m) => m.id)).toEqual(['m3', 'm4']);
    expect(filterModels(sampleModels, 'FLASH', 'all').map((m) => m.id)).toEqual(['m7']);
    expect(filterModels(sampleModels, 'openai', 'gw-prod').map((m) => m.id)).toEqual(['m3']);
    expect(filterModels(sampleModels, 'nothing', 'all')).toEqual([]);
  });

  it('formats numbers the way the cards print them', () => {
    expect(formatCount(1_842_000)).toBe('1,842,000');
    expect(formatPercent(0)).toBe('0%');
    expect(formatPercent(0.004)).toBe('0.4%');
    expect(formatPercent(0.042)).toBe('4.2%');
    expect(formatLatency(0)).toBe('0.00ms');
    expect(formatLatency(912.4)).toBe('912.40ms');
    expect(formatUsd(48.2)).toBe('$48.20');
  });

  it('sums the flow matrix per agent and per provider and drops zero links', () => {
    const totals = flowTotals();
    expect(flowRequests).toHaveLength(flowAgents.length);
    for (const row of flowRequests) expect(row).toHaveLength(flowProviders.length);
    expect(totals.agents[0]).toEqual({ name: 'support-agent', requests: 1640 });
    expect(totals.providers.find((p) => p.id === 'bedrock')!.requests).toBe(0);
    expect(totals.links.every((l) => l.requests > 0)).toBe(true);
    expect(totals.links.reduce((s, l) => s + l.requests, 0)).toBe(totals.agents.reduce((s, a) => s + a.requests, 0));
    expect(totals.max).toBe(1240);
  });

  it('gives every dashboard range the same tiles, scaled, with equal-length series', () => {
    const hour = dashboardFor('1h');
    const day = dashboardFor('24h');
    const week = dashboardFor('7d');
    expect(hour.modelUsage.map((d) => d.label)).toEqual(day.modelUsage.map((d) => d.label));
    expect(week.modelUsage[0]!.value).toBeGreaterThan(day.modelUsage[0]!.value);
    expect(hour.modelUsage[0]!.value).toBeLessThan(day.modelUsage[0]!.value);
    for (const data of [hour, day, week]) {
      for (const s of data.tokens.series) expect(s.values).toHaveLength(data.tokens.times.length);
    }
    expect(dashboardFor('24h')).toEqual(dashboardFor('24h'));
  });
});
