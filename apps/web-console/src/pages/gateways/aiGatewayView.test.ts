import { describe, expect, it } from 'vitest';
import { filterModels, flowTotals, formatCount, formatLatency, formatPercent, formatUsd } from './aiGatewayView';
import { dashboardFor, flowAgents, flowProviders, flowRequests, sampleAiGateways, sampleModels } from './fixtures/aiGateway';

describe('AI gateway view model', () => {
  it('filters models by provider or model name and by gateway', () => {
    expect(filterModels(sampleModels, '', 'all')).toHaveLength(24);
    expect(filterModels(sampleModels, 'omega', 'all').map((m) => m.id)).toEqual(['m3', 'm4', 'm12', 'm13']);
    expect(filterModels(sampleModels, 'FLASH', 'all').map((m) => m.id)).toEqual(['m7', 'm15']);
    expect(filterModels(sampleModels, 'omega', 'gw-prod').map((m) => m.id)).toEqual(['m3', 'm13']);
    expect(filterModels(sampleModels, 'cobalt', 'gw-eu').map((m) => m.id)).toEqual(['m16']);
    expect(filterModels(sampleModels, '', 'gw-batch').map((m) => m.id)).toEqual(['m19', 'm20', 'm21', 'm22']);
    expect(filterModels(sampleModels, 'embed', 'all').map((m) => m.model)).toEqual([
      'alpha/embedding-v1',
      'omega/embed-small',
      'cobalt/embed-deployment',
    ]);
    expect(filterModels(sampleModels, 'nothing', 'all')).toEqual([]);
    expect(filterModels(sampleModels, 'omega', 'gw-batch')).toEqual([]);
  });

  it('has 20 to 30 models with unique IDs and names, each on a listed gateway, and the states a card can be in', () => {
    expect(sampleModels.length).toBeGreaterThanOrEqual(20);
    expect(sampleModels.length).toBeLessThanOrEqual(30);
    expect(new Set(sampleModels.map((m) => m.id)).size).toBe(sampleModels.length);
    expect(new Set(sampleModels.map((m) => m.model)).size).toBe(sampleModels.length);
    const gateways = new Set(sampleAiGateways.map((g) => g.id));
    expect(sampleAiGateways.length).toBeGreaterThanOrEqual(3);
    for (const m of sampleModels) {
      expect(gateways.has(m.gatewayId), m.model).toBe(true);
      expect(m.model.startsWith(`${m.provider.toLowerCase()}/`), m.model).toBe(true);
    }
    // Every gateway has a model; there is a model nobody uses, one without traffic and one with a high error rate.
    for (const id of gateways) expect(sampleModels.some((m) => m.gatewayId === id), id).toBe(true);
    expect(sampleModels.some((m) => m.agents === 0)).toBe(true);
    expect(sampleModels.some((m) => m.agents === 1)).toBe(true);
    expect(sampleModels.some((m) => m.tokens === 0)).toBe(true);
    expect(sampleModels.some((m) => m.errorRate > 0.05)).toBe(true);
    expect(sampleModels.some((m) => m.errorRate === 0)).toBe(true);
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
    expect(flowAgents).toHaveLength(20);
    expect(flowProviders).toHaveLength(9);
    expect(totals.agents[0]).toEqual({ name: 'support-agent', requests: 1790 });
    expect(totals.agents.at(-1)).toEqual({ name: 'admin-agent', requests: 0 });
    expect(totals.providers.find((p) => p.id === 'epsilon')!.requests).toBe(0);
    expect(totals.providers.find((p) => p.id === 'omega')!.requests).toBe(3240);
    expect(totals.links.every((l) => l.requests > 0)).toBe(true);
    expect(totals.links).toHaveLength(60);
    expect(totals.links.reduce((s, l) => s + l.requests, 0)).toBe(totals.agents.reduce((s, a) => s + a.requests, 0));
    expect(totals.links.reduce((s, l) => s + l.requests, 0)).toBe(flowRequests.flat().reduce((s, n) => s + n, 0));
    expect(totals.links.reduce((s, l) => s + l.requests, 0)).toBe(18_667);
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

  it('keeps the tiles of the 24 hour view consistent with each other and with the model list', () => {
    const day = dashboardFor('24h');
    const sum = (rows: Array<{ value: number }>) => rows.reduce((total, row) => total + row.value, 0);
    expect(day.modelUsage).toHaveLength(20);
    expect(day.consumerTokens).toHaveLength(20);
    expect(day.consumerCost).toHaveLength(20);
    expect(day.security).toHaveLength(12);
    expect(new Set(day.modelUsage.map((d) => d.label)).size).toBe(20);
    // The same requests, counted by model, by provider and by status code.
    expect(sum(day.modelUsage)).toBe(174);
    expect(sum(day.providerUsage)).toBe(sum(day.modelUsage));
    expect(sum(day.statusCodes)).toBe(sum(day.modelUsage));
    expect(day.providerUsage[0]).toEqual({ label: 'alpha', value: 47 });
    // Every 4xx answer is a rejection of the security report.
    const rejected = day.security.reduce((total, row) => total + row.status400 + row.status429, 0);
    expect(day.statusCodes.find((d) => d.label === '4xx')!.value).toBe(rejected);
    expect(day.statusCodes.find((d) => d.label === '2xx')!.value).toBe(136);
    // Each model of the usage tile is a model the Models page lists.
    for (const { label } of day.modelUsage) expect(sampleModels.some((m) => m.model.endsWith(`/${label}`)), label).toBe(true);
    // The cost follows from the tokens at 20 US dollars per million, and the biggest consumer comes first.
    day.consumerTokens.forEach((d, i) => {
      expect(day.consumerCost[i]!.label).toBe(d.label);
      expect(day.consumerCost[i]!.value).toBeCloseTo((d.value / 1_000_000) * 20, 2);
    });
    expect(day.consumerTokens.map((d) => d.value)).toEqual([...day.consumerTokens.map((d) => d.value)].sort((a, b) => b - a));
    expect(day.tokens.series.map((s) => s.name)).toEqual(['omega', 'cobalt', 'alpha', 'gamma', 'sigma']);
  });
});
