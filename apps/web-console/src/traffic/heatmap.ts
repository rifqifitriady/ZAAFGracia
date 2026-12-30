import type { TrafficHistoryHour } from '../api/types';

/** Monday first, as the chart draws its rows. */
export const WEEKDAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'] as const;

export interface LocalParts {
  /** 0 = Monday ... 6 = Sunday, in the zone. */
  weekday: number;
  /** 0 to 23, the local hour that contains the instant. */
  hour: number;
  /** Local calendar date, `YYYY-MM-DD`; only compared, never parsed. */
  date: string;
}

const formatters = new Map<string, Intl.DateTimeFormat>();

function formatter(timeZone: string): Intl.DateTimeFormat {
  let found = formatters.get(timeZone);
  if (!found) {
    found = new Intl.DateTimeFormat('en-US', {
      timeZone,
      weekday: 'short',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      hourCycle: 'h23',
    });
    formatters.set(timeZone, found);
  }
  return found;
}

/** Weekday, hour and date of `ms` in `timeZone`. A zone with a half-hour offset gives the local hour that contains the instant. */
export function localParts(ms: number, timeZone: string): LocalParts {
  const parts = formatter(timeZone).formatToParts(new Date(ms));
  const get = (type: Intl.DateTimeFormatPartTypes) => parts.find((part) => part.type === type)?.value ?? '';
  return {
    weekday: WEEKDAYS.indexOf(get('weekday') as (typeof WEEKDAYS)[number]),
    hour: Number(get('hour')) % 24,
    date: `${get('year')}-${get('month')}-${get('day')}`,
  };
}

export interface HeatCell {
  weekday: number;
  hour: number;
  requests: number;
  r5xx: number;
  /** Seconds observed in this cell over all its days; 0 means "no data". */
  coveredSeconds: number;
  /** How many different local days contributed. */
  days: number;
  /** Requests per hour, coverage-weighted (`requests / coveredSeconds * 3600`); null without coverage. */
  perHour: number | null;
  /** `r5xx / requests`; null when there were no requests (or no data). */
  errorRate: number | null;
}

export interface Heatmap {
  /** 7 rows (Monday first) of 24 cells. */
  cells: HeatCell[][];
  maxPerHour: number;
  /** Local calendar days with any coverage; the chart notes when this is under 7. */
  coveredDays: number;
  /** How many matching days a cell can hold: `days / 7`. */
  weeks: number;
}

/**
 * Folds the server's hours into 7 x 24 cells in the browser's time zone. Partial hours count for what they
 * covered, an hour without coverage counts for nothing (it is not a zero), and an empty cell is "no data".
 * Only the newest `days` days count: the server's window also holds the hour `days` days back, which would put a
 * sixth matching date in one cell.
 */
export function foldHeatmap(hours: readonly TrafficHistoryHour[], timeZone: string, days = 35): Heatmap {
  const sums = Array.from({ length: 7 * 24 }, () => ({ requests: 0, r5xx: 0, covered: 0, dates: new Set<string>() }));
  const covered = new Set<string>();
  let newest = -Infinity;
  for (const entry of hours) if (entry.t_ms > newest) newest = entry.t_ms;
  const oldestExcluded = newest - days * 86_400_000;
  for (const entry of hours) {
    if (!(entry.covered_s > 0) || entry.t_ms <= oldestExcluded) continue;
    const parts = localParts(entry.t_ms, timeZone);
    const sum = sums[parts.weekday * 24 + parts.hour]!;
    sum.requests += entry.requests;
    sum.r5xx += entry.r5xx;
    sum.covered += entry.covered_s;
    sum.dates.add(parts.date);
    covered.add(parts.date);
  }
  const weeks = days / 7;
  let maxPerHour = 0;
  const cells = WEEKDAYS.map((_, weekday) =>
    Array.from({ length: 24 }, (_unused, hour): HeatCell => {
      const sum = sums[weekday * 24 + hour]!;
      const perHour = sum.covered > 0 ? (sum.requests / sum.covered) * 3600 : null;
      if (perHour !== null && perHour > maxPerHour) maxPerHour = perHour;
      return {
        weekday,
        hour,
        requests: sum.requests,
        r5xx: sum.r5xx,
        coveredSeconds: sum.covered,
        // A DST change can still fit one more matching date into the window; a cell never holds more than `weeks`.
        days: Math.min(sum.dates.size, weeks),
        perHour,
        errorRate: sum.covered > 0 && sum.requests > 0 ? sum.r5xx / sum.requests : null,
      };
    }),
  );
  return { cells, maxPerHour, coveredDays: covered.size, weeks };
}

export type Step = 0 | 1 | 2 | 3 | 4 | 5;

/** 0 = no data; 1 to 5 = the share of the busiest cell: up to 20, 40, 60, 80 and 100 %. A cell with no requests is step 1. */
export function requestStep(perHour: number | null, max: number): Step {
  if (perHour === null) return 0;
  if (perHour <= 0 || max <= 0) return 1;
  const share = perHour / max;
  if (share <= 0.2) return 1;
  if (share <= 0.4) return 2;
  if (share <= 0.6) return 3;
  if (share <= 0.8) return 4;
  return 5;
}

/** Fixed thresholds: exactly 0, under 0.1 %, under 1 %, under 5 %, 5 % and over. */
export function errorStep(rate: number): Exclude<Step, 0> {
  if (rate <= 0) return 1;
  if (rate < 0.001) return 2;
  if (rate < 0.01) return 3;
  if (rate < 0.05) return 4;
  return 5;
}
