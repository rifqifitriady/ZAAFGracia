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

/** A count as text; anything that is not a count (null, negative, text, missing) is a dash. */
export const countText = (value: unknown): string => (isCount(value) ? String(value) : '—');

/** The counts of a nodes answer that can be read; `registered` is required, the others are null when they are not counts. */
export interface NodeCounts {
  registered: number;
  connected: number | null;
  converged: number | null;
}

/** The node counts of a nodes answer, or null when the answer has no readable summary (the caller says "unknown"). */
export function nodeCounts(nodes: unknown): NodeCounts | null {
  if (!isRecord(nodes) || !isRecord(nodes.summary)) return null;
  const { summary } = nodes;
  const registered = summary.registered;
  if (!isCount(registered)) return null;
  return {
    registered,
    connected: isCount(summary.connected) ? summary.connected : null,
    converged: isCount(summary.converged) ? summary.converged : null,
  };
}

/**
 * The set a page works with: the polled answer of `GET /deployment-sets/<id>` when it is a readable summary of at
 * least the generation already known, otherwise the set the page started with. An answer without a text id and
 * name, or with a generation that is not a number (`{}`, plain text, a list), is not a set and never reaches a page.
 */
export function currentSet<T extends { generation: number }>(answer: unknown, known: T): T {
  if (!isRecord(answer) || typeof answer.id !== 'string' || typeof answer.name !== 'string' || typeof answer.generation !== 'number') return known;
  return answer.generation >= known.generation ? (answer as unknown as T) : known;
}
