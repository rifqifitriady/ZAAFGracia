import type { TrafficHistoryHour, TrafficHistoryResponse } from '../api/types';
import { localParts } from './heatmap';

const HOUR_MS = 3_600_000;
const DAYS = 35;
/** The recorder was off for these hours of day 20 of the window (an uncovered stretch is absent, not a zero). */
const GAP = { day: 20, from: 6, to: 12 };
/** One short outage: these hours of day 12 of the window answer mostly with 5xx. */
const SPIKE = { day: 12, from: 13, to: 15 };

function curve(weekday: number, hour: number): number {
  if (weekday >= 5) return hour >= 10 && hour < 20 ? 60 : 12;
  if (hour >= 8 && hour < 18) return 400 + 600 * Math.sin((Math.PI * (hour - 8)) / 10);
  return hour >= 6 && hour < 22 ? 120 : 30;
}

/**
 * The odd failing request outside the outage. A plain rounding would turn every quiet hour into zero errors, so
 * the fraction is carried over with a fixed pattern instead (no randomness).
 */
function background5xx(requests: number, day: number, hour: number): number {
  const carry = ((day * 13 + hour * 7) % 10) / 10;
  return Math.floor(requests * 0.005 + carry);
}

/** The share of all traffic one route carries: its place in the list, heavier toward the end. */
function share(routeIds: readonly string[], route: string | undefined): number {
  if (route === undefined || routeIds.length === 0) return 1;
  const index = routeIds.indexOf(route);
  if (index < 0) return 0.02;
  const total = (routeIds.length * (routeIds.length + 1)) / 2;
  return (index + 1) / total;
}

/**
 * A made-up but fixed 35-day history for the example mode, which has no console behind it: weekday business
 * hours in `timeZone`, a quiet weekend, one gap and one error spike. Nothing is random: the same `nowMs` gives the
 * same history, which is what the tests rely on. The weekday pattern follows local time, but the gap and the
 * spike are placed relative to the window, which ends at the current hour, so they move by one cell with each
 * hour that passes. The current, unfinished hour is left out.
 */
export function exampleHistory(nowMs: number, timeZone: string, routeIds: readonly string[], route?: string): TrafficHistoryResponse {
  const end = Math.floor(nowMs / HOUR_MS) * HOUR_MS;
  const start = end - DAYS * 24 * HOUR_MS;
  const weight = share(routeIds, route);
  const hours: TrafficHistoryHour[] = [];
  for (let t = start; t < end; t += HOUR_MS) {
    const index = (t - start) / HOUR_MS;
    const day = Math.floor(index / 24);
    const clock = index % 24;
    if (day === GAP.day && clock >= GAP.from && clock < GAP.to) continue;
    const local = localParts(t, timeZone);
    const wobble = 1 + (((day * 31 + local.hour * 7) % 11) - 5) * 0.02;
    const requests = Math.round(curve(local.weekday, local.hour) * wobble * weight);
    const failing = day === SPIKE.day && clock >= SPIKE.from && clock < SPIKE.to;
    hours.push({
      t_ms: t,
      requests,
      r4xx: Math.round(requests * 0.03),
      r5xx: failing ? Math.round(requests * 0.4) : background5xx(requests, day, local.hour),
      covered_s: 3600,
    });
  }
  return { available: true, days: DAYS, now_ms: nowMs, hours, routes: [...routeIds] };
}
