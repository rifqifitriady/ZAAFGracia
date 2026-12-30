import { describe, expect, it } from 'vitest';
import { foldHeatmap } from './heatmap';
import { exampleHistory } from './historyFixture';

const NOW = Date.parse('2026-12-29T10:30:00Z');
const ROUTES = ['orders', 'site', 'legacy'];

function available(response: ReturnType<typeof exampleHistory>) {
  if (!response.available) throw new Error('expected an available answer');
  return response;
}

describe('exampleHistory', () => {
  it('is deterministic: the same inputs give the same answer', () => {
    expect(exampleHistory(NOW, 'UTC', ROUTES)).toEqual(exampleHistory(NOW, 'UTC', ROUTES));
  });

  it('covers 35 days of whole hours before the current one, with one stretch missing', () => {
    const answer = available(exampleHistory(NOW, 'UTC', ROUTES));
    const end = Date.parse('2026-12-29T10:00:00Z');
    expect(answer.days).toBe(35);
    expect(answer.now_ms).toBe(NOW);
    expect(Math.max(...answer.hours.map((h) => h.t_ms))).toBe(end - 3_600_000);
    expect(Math.min(...answer.hours.map((h) => h.t_ms))).toBe(end - 35 * 24 * 3_600_000);
    expect(answer.hours.length).toBeLessThan(35 * 24);
    expect(answer.hours.length).toBeGreaterThan(35 * 24 - 12);
    expect(answer.hours.every((h) => h.covered_s === 3600)).toBe(true);
    expect(answer.hours.every((h) => h.requests >= 0 && h.r5xx <= h.requests && h.r4xx <= h.requests)).toBe(true);
    expect(answer.routes).toEqual(ROUTES);
  });

  it('has a weekday business-hours pattern and a quiet weekend', () => {
    const heat = foldHeatmap(available(exampleHistory(NOW, 'UTC', ROUTES)).hours, 'UTC');
    const tuesdayNoon = heat.cells[1]![12]!.perHour!;
    const tuesdayNight = heat.cells[1]![3]!.perHour!;
    const sundayNoon = heat.cells[6]![12]!.perHour!;
    expect(tuesdayNoon).toBeGreaterThan(4 * tuesdayNight);
    expect(tuesdayNoon).toBeGreaterThan(4 * sundayNoon);
  });

  it('has exactly one stretch of high error rate', () => {
    const heat = foldHeatmap(available(exampleHistory(NOW, 'UTC', ROUTES)).hours, 'UTC');
    const noisy = heat.cells.flat().filter((cell) => (cell.errorRate ?? 0) >= 0.05);
    expect(noisy.length).toBeGreaterThanOrEqual(1);
    expect(noisy.length).toBeLessThanOrEqual(2);
    expect(heat.cells.flat().filter((cell) => (cell.errorRate ?? 0) > 0 && (cell.errorRate ?? 0) < 0.05).length).toBeGreaterThan(100);
  });

  it('gives one route a share of the traffic, and every route together the whole of it', () => {
    const all = available(exampleHistory(NOW, 'UTC', ROUTES)).hours;
    const one = available(exampleHistory(NOW, 'UTC', ROUTES, 'orders')).hours;
    const sum = (hours: typeof all) => hours.reduce((total, h) => total + h.requests, 0);
    expect(sum(one)).toBeGreaterThan(0);
    expect(sum(one)).toBeLessThan(sum(all));
    const parts = ROUTES.map((id) => sum(available(exampleHistory(NOW, 'UTC', ROUTES, id)).hours));
    expect(Math.abs(parts.reduce((a, b) => a + b, 0) - sum(all))).toBeLessThanOrEqual(ROUTES.length * all.length);
  });

  it('shows business hours in the time zone it is given', () => {
    const utc = foldHeatmap(available(exampleHistory(NOW, 'UTC', ROUTES)).hours, 'UTC');
    const tokyo = foldHeatmap(available(exampleHistory(NOW, 'Asia/Tokyo', ROUTES)).hours, 'Asia/Tokyo');
    const busiest = (heat: typeof utc) => heat.cells[1]!.reduce((best, cell) => ((cell.perHour ?? 0) > (best.perHour ?? 0) ? cell : best)).hour;
    expect(busiest(utc)).toBeGreaterThanOrEqual(9);
    expect(busiest(utc)).toBeLessThanOrEqual(15);
    expect(busiest(tokyo)).toBeGreaterThanOrEqual(9);
    expect(busiest(tokyo)).toBeLessThanOrEqual(15);
  });

  it('works without any route', () => {
    expect(available(exampleHistory(NOW, 'UTC', [])).routes).toEqual([]);
  });
});
