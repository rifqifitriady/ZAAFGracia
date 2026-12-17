import { cleanShort } from './untrusted';

/** An object that can be read by key: not null, not a list. */
export const isRecord = (value: unknown): value is Record<string, unknown> => typeof value === 'object' && value !== null && !Array.isArray(value);

/** A count: a finite number that is not negative. */
export const isCount = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value) && value >= 0;

/** A number or a short string as safe display text; anything else is a dash. Never "[object Object]" or "NaN". */
export function numberText(value: unknown, max = 20): string {
  if (typeof value === 'number') return Number.isFinite(value) ? String(value) : '—';
  if (typeof value === 'string') return cleanShort(value, max);
  return '—';
}
