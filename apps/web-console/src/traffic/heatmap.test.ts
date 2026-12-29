import { describe, expect, it } from 'vitest';
import type { TrafficHistoryHour } from '../api/types';
import { errorStep, foldHeatmap, localParts, requestStep } from './heatmap';

const at = (iso: string) => Date.parse(iso);
const hour = (iso: string, requests: number, r5xx = 0, covered_s = 3600): TrafficHistoryHour => ({
  t_ms: at(iso),
  requests,
  r4xx: 0,
  r5xx,
  covered_s,
});
const cell = (heat: ReturnType<typeof foldHeatmap>, weekday: number, h: number) => heat.cells[weekday]![h]!;

describe('localParts', () => {
  it('numbers Monday 0 to Sunday 6 and reads the local hour and date', () => {
    expect(localParts(at('2026-12-14T09:00:00Z'), 'UTC')).toEqual({ weekday: 0, hour: 9, date: '2026-12-14' });
    expect(localParts(at('2026-12-20T23:00:00Z'), 'UTC')).toEqual({ weekday: 6, hour: 23, date: '2026-12-20' });
  });

  it('counts midnight as hour 0, not 24', () => {
    expect(localParts(at('2026-12-14T00:00:00Z'), 'UTC').hour).toBe(0);
  });

  it('moves to the previous local day in a zone behind UTC', () => {
    // 02:00 UTC on Monday is 21:00 on Sunday in New York (UTC-5 in December).
    expect(localParts(at('2026-12-14T02:00:00Z'), 'America/New_York')).toEqual({ weekday: 6, hour: 21, date: '2026-12-13' });
  });
});

describe('foldHeatmap', () => {
  it('returns 7 rows of 24 cells, Monday first, all "no data", for an empty input', () => {
    const heat = foldHeatmap([], 'UTC');
    expect(heat.cells).toHaveLength(7);
    expect(heat.cells.every((row) => row.length === 24)).toBe(true);
    expect(heat.cells.flat().every((c) => c.coveredSeconds === 0 && c.perHour === null && c.errorRate === null && c.days === 0)).toBe(true);
    expect(heat.maxPerHour).toBe(0);
    expect(heat.coveredDays).toBe(0);
    expect(heat.weeks).toBe(5);
    expect(cell(heat, 0, 0)).toMatchObject({ weekday: 0, hour: 0 });
    expect(cell(heat, 6, 23)).toMatchObject({ weekday: 6, hour: 23 });
  });

  it('puts an hour in the cell of its local weekday and hour and averages by coverage', () => {
    const heat = foldHeatmap([hour('2026-12-14T09:00:00Z', 1200)], 'UTC');
    expect(cell(heat, 0, 9)).toMatchObject({ requests: 1200, coveredSeconds: 3600, days: 1, perHour: 1200 });
    expect(heat.maxPerHour).toBe(1200);
    expect(heat.coveredDays).toBe(1);
  });

  it('weights by coverage: a part hour counts for what it covered', () => {
    const heat = foldHeatmap(
      [hour('2026-12-14T09:00:00Z', 600, 0, 1800), hour('2026-12-21T09:00:00Z', 3600, 0, 3600)],
      'UTC',
    );
    // (600 + 3600) requests over (1800 + 3600) seconds, as requests per hour.
    expect(cell(heat, 0, 9).perHour).toBeCloseTo((4200 / 5400) * 3600, 6);
    expect(cell(heat, 0, 9).days).toBe(2);
  });

  it('adds 5xx and requests for the error rate, and has no rate when there were no requests', () => {
    const heat = foldHeatmap(
      [hour('2026-12-15T10:00:00Z', 2480, 10), hour('2026-12-22T10:00:00Z', 2480, 11), hour('2026-12-16T10:00:00Z', 0, 0)],
      'UTC',
    );
    expect(cell(heat, 1, 10).errorRate).toBeCloseTo(21 / 4960, 10);
    expect(cell(heat, 2, 10)).toMatchObject({ requests: 0, coveredSeconds: 3600, perHour: 0, errorRate: null });
  });

  it('ignores an hour without coverage, so a stretch nobody measured is not a zero', () => {
    const heat = foldHeatmap([hour('2026-12-14T09:00:00Z', 50, 0, 0)], 'UTC');
    expect(cell(heat, 0, 9)).toMatchObject({ coveredSeconds: 0, perHour: null, days: 0 });
  });

  it('a day with a restart reads as the hours that were measured: a quiet hour is a zero, a lost hour is absent', () => {
    const heat = foldHeatmap(
      [
        hour('2026-12-14T09:00:00Z', 1000), // an ordinary Monday
        hour('2026-12-21T09:00:00Z', 0), // the gateway restarted and counted nothing yet this hour
        // 2026-12-28T09:00Z was lost (the console was off): no hour at all
      ],
      'UTC',
    );
    expect(cell(heat, 0, 9)).toMatchObject({ requests: 1000, coveredSeconds: 7200, perHour: 500, days: 2 });
    expect(Number.isFinite(cell(heat, 0, 9).perHour!)).toBe(true);
  });

  it('places the two hours of a DST change in the same local hour when clocks go back', () => {
    // Europe/Amsterdam, 2026-10-25: 02:00 CEST (00:00Z) and 02:00 CET (01:00Z) are both local hour 2 on a Sunday.
    const heat = foldHeatmap([hour('2026-10-25T00:00:00Z', 100), hour('2026-10-25T01:00:00Z', 300)], 'Europe/Amsterdam');
    expect(cell(heat, 6, 2)).toMatchObject({ requests: 400, coveredSeconds: 7200, days: 1, perHour: 200 });
  });

  it('leaves the skipped local hour empty when clocks go forward', () => {
    // Europe/Amsterdam, 2026-03-29: 00:00Z is 01:00 CET, 01:00Z is 03:00 CEST; local hour 2 does not exist.
    const heat = foldHeatmap([hour('2026-03-29T00:00:00Z', 100), hour('2026-03-29T01:00:00Z', 300)], 'Europe/Amsterdam');
    expect(cell(heat, 6, 1).requests).toBe(100);
    expect(cell(heat, 6, 3).requests).toBe(300);
    expect(cell(heat, 6, 2).coveredSeconds).toBe(0);
  });

  it('counts an hour of a +05:30 zone in the local hour that contains its start', () => {
    // 00:00Z on Monday is 05:30 in Asia/Kolkata: local hour 5; 00:30Z does not exist as an hour start.
    const heat = foldHeatmap([hour('2026-12-14T00:00:00Z', 70), hour('2026-12-14T01:00:00Z', 90)], 'Asia/Kolkata');
    expect(cell(heat, 0, 5).requests).toBe(70);
    expect(cell(heat, 0, 6).requests).toBe(90);
  });

  it('uses `days` for the number of matching weeks', () => {
    expect(foldHeatmap([], 'UTC', 28).weeks).toBe(4);
  });

  it('averages over exactly the last 35 days: the hour 35 days before the newest one is dropped', () => {
    // The server window holds the hour 35 days back and the current hour, so one weekday-hour cell sees six Mondays.
    const heat = foldHeatmap(
      [
        hour('2026-11-23T10:00:00Z', 1000, 50),
        hour('2026-11-30T10:00:00Z', 100),
        hour('2026-12-07T10:00:00Z', 100),
        hour('2026-12-14T10:00:00Z', 100),
        hour('2026-12-21T10:00:00Z', 100),
        hour('2026-12-28T10:00:00Z', 100),
      ],
      'UTC',
    );
    expect(cell(heat, 0, 10)).toMatchObject({ days: 5, requests: 500, r5xx: 0, coveredSeconds: 5 * 3600, perHour: 100, errorRate: 0 });
    expect(heat.weeks).toBe(5);
    expect(heat.coveredDays).toBe(5);
  });

  it('keeps an hour that is just inside the 35 day window', () => {
    const heat = foldHeatmap([hour('2026-11-23T11:00:00Z', 40), hour('2026-12-28T10:00:00Z', 60)], 'UTC');
    expect(cell(heat, 0, 11)).toMatchObject({ days: 1, requests: 40 });
    expect(cell(heat, 0, 10)).toMatchObject({ days: 1, requests: 60 });
  });

  it('never reports more matching days than weeks, even when a DST change fits six matching dates in the window', () => {
    // Berlin springs forward on 2026-03-29, so Monday 10:00 local is 09:00Z on 23 March and 08:00Z on 27 April:
    // 839 hours apart, which is inside the 840 hour window, and six Mondays share the cell.
    const heat = foldHeatmap(
      [
        hour('2026-03-23T09:00:00Z', 10),
        hour('2026-03-30T08:00:00Z', 10),
        hour('2026-04-06T08:00:00Z', 10),
        hour('2026-04-13T08:00:00Z', 10),
        hour('2026-04-20T08:00:00Z', 10),
        hour('2026-04-27T08:00:00Z', 10),
      ],
      'Europe/Berlin',
    );
    expect(cell(heat, 0, 10).days).toBeLessThanOrEqual(heat.weeks);
    expect(cell(heat, 0, 10).days).toBe(5);
  });
});

describe('colour steps', () => {
  it('maps the share of the largest cell to five steps at 20, 40, 60, 80 and 100 %', () => {
    expect([1, 20, 21, 40, 41, 60, 61, 80, 81, 100].map((v) => requestStep(v, 100))).toEqual([1, 1, 2, 2, 3, 3, 4, 4, 5, 5]);
  });

  it('puts a cell without requests, or a map without traffic, in the lightest step', () => {
    expect(requestStep(0, 100)).toBe(1);
    expect(requestStep(0, 0)).toBe(1);
    expect(requestStep(5, 0)).toBe(1);
  });

  it('puts "no data" in step 0 so it can be drawn as an empty outline', () => {
    expect(requestStep(null, 100)).toBe(0);
  });

  it('maps the error rate to fixed thresholds: 0, under 0.1 %, under 1 %, under 5 %, 5 % and over', () => {
    expect([0, 0.0001, 0.00099, 0.001, 0.00999, 0.01, 0.0499, 0.05, 0.5].map(errorStep)).toEqual([1, 2, 2, 3, 3, 4, 4, 5, 5]);
  });
});
