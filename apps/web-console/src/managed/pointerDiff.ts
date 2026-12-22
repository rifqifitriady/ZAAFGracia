import { MASKED, maskSecrets } from './untrusted';

/**
 * The pointer-level diff of two configuration documents, in the shape and order of the local console's
 * `python/local-console/src/zaaf_console/diff.py` (objects by key in code point order, arrays by index).
 * Both are tested against `contracts/diff/golden.json`.
 *
 * One difference cannot be tested: Python tells `1` from `1.0`, and JSON.parse cannot. A document that came
 * through JSON.parse has no such pair, so the fixtures leave it out.
 */
export type ChangeOp = 'add' | 'remove' | 'replace';

export interface PointerChange {
  op: ChangeOp;
  pointer: string;
  before?: unknown;
  after?: unknown;
}

export const escapeToken = (token: string): string => token.replaceAll('~', '~0').replaceAll('/', '~1');
export const unescapeToken = (token: string): string => token.replaceAll('~1', '/').replaceAll('~0', '~');

/** Past this depth two subtrees are compared as a whole, so a hostile document cannot overflow the stack. */
const MAX_DEPTH = 200;

type Kind = 'object' | 'array' | 'null' | 'string' | 'number' | 'boolean' | 'other';
const kindOf = (value: unknown): Kind => {
  if (value === null) return 'null';
  if (Array.isArray(value)) return 'array';
  const type = typeof value;
  return type === 'object' ? 'object' : type === 'string' || type === 'number' || type === 'boolean' ? type : 'other';
};

/**
 * Orders keys by code point, as Python's `sorted` does. The default sort compares UTF-16 units, which puts a
 * character outside the first plane (a surrogate pair) before U+E000 to U+FFFF.
 */
function byCodePoint(a: string, b: string): number {
  let i = 0;
  let j = 0;
  while (i < a.length && j < b.length) {
    const x = a.codePointAt(i)!;
    const y = b.codePointAt(j)!;
    if (x !== y) return x < y ? -1 : 1;
    i += x > 0xffff ? 2 : 1;
    j += y > 0xffff ? 2 : 1;
  }
  if (i < a.length) return 1;
  return j < b.length ? -1 : 0;
}

const sortedKeys = (a: Record<string, unknown>, b: Record<string, unknown>): string[] =>
  [...new Set([...Object.keys(a), ...Object.keys(b)])].sort(byCodePoint);

function wholeEqual(a: unknown, b: unknown): boolean {
  const canonical = (value: unknown) =>
    JSON.stringify(value, (_key, inner: unknown) =>
      kindOf(inner) === 'object' ? Object.fromEntries(Object.entries(inner as Record<string, unknown>).sort(([x], [y]) => byCodePoint(x, y))) : inner,
    );
  try {
    return canonical(a) === canonical(b);
  } catch {
    return false;
  }
}

export function pointerDiff(base: unknown, draft: unknown, pointer = '', depth = 0): PointerChange[] {
  const kind = kindOf(base);
  if (kind !== kindOf(draft)) return [{ op: 'replace', pointer, before: base, after: draft }];
  if (kind === 'object' || kind === 'array') {
    if (depth >= MAX_DEPTH) return wholeEqual(base, draft) ? [] : [{ op: 'replace', pointer, before: base, after: draft }];
  }
  if (kind === 'object') {
    const a = base as Record<string, unknown>;
    const b = draft as Record<string, unknown>;
    const changes: PointerChange[] = [];
    for (const key of sortedKeys(a, b)) {
      const child = `${pointer}/${escapeToken(key)}`;
      if (!Object.hasOwn(b, key)) changes.push({ op: 'remove', pointer: child, before: a[key] });
      else if (!Object.hasOwn(a, key)) changes.push({ op: 'add', pointer: child, after: b[key] });
      else changes.push(...pointerDiff(a[key], b[key], child, depth + 1));
    }
    return changes;
  }
  if (kind === 'array') {
    const a = base as unknown[];
    const b = draft as unknown[];
    const changes: PointerChange[] = [];
    for (let index = 0; index < Math.max(a.length, b.length); index += 1) {
      const child = `${pointer}/${index}`;
      if (index >= b.length) changes.push({ op: 'remove', pointer: child, before: a[index] });
      else if (index >= a.length) changes.push({ op: 'add', pointer: child, after: b[index] });
      else changes.push(...pointerDiff(a[index], b[index], child, depth + 1));
    }
    return changes;
  }
  return base === draft ? [] : [{ op: 'replace', pointer, before: base, after: draft }];
}

/** The base of a set that was never published: its draft shows as additions, grouped like any other change. */
export const EMPTY_BASE = { spec: { listeners: [], routes: [], backends: [], policies: [], plugins: [] } } as const;

const secretKey = (token: string) => maskSecrets('x', token) === MASKED;

/**
 * D21: a value is replaced by the marker when any token of its pointer looks like a secret key, and a secret
 * inside an added or removed object is masked by its own key. A null stays (there is nothing to hide).
 */
export function maskChange(change: PointerChange): PointerChange {
  const hidden = change.pointer
    .split('/')
    .slice(1)
    .some((token) => secretKey(unescapeToken(token)));
  const mask = (value: unknown) => (hidden && value !== null && value !== undefined ? MASKED : maskSecrets(value, '', true));
  const masked: PointerChange = { op: change.op, pointer: change.pointer };
  if ('before' in change) masked.before = mask(change.before);
  if ('after' in change) masked.after = mask(change.after);
  return masked;
}

export type ChangeGroup = 'listener' | 'route' | 'upstream' | 'policy' | 'plugin' | 'setting';
export interface ViewChange extends PointerChange {
  group: ChangeGroup;
  /** The resource id (or `#index`) for a listed resource; the top-level key for a setting. Untrusted text. */
  label: string;
}

const LISTS: Record<string, ChangeGroup> = { listeners: 'listener', routes: 'route', backends: 'upstream', policies: 'policy', plugins: 'plugin' };
const ORDER: ChangeGroup[] = ['listener', 'route', 'upstream', 'policy', 'plugin', 'setting'];

const isRecord = (value: unknown): value is Record<string, unknown> => kindOf(value) === 'object';

function idAt(document: unknown, list: string, index: number): string | null {
  if (!isRecord(document) || !isRecord(document.spec)) return null;
  const entries = document.spec[list];
  if (!Array.isArray(entries)) return null;
  const entry: unknown = entries[index];
  return isRecord(entry) && typeof entry.id === 'string' && entry.id !== '' ? entry.id : null;
}

const isEmptyList = (value: unknown): boolean => Array.isArray(value) && value.length === 0;

/**
 * A list that is missing and a list that is empty mean the same thing in a configuration, so a change that
 * only adds or drops an empty list at `/spec/<list>` is not a change the review should show.
 */
const isEmptyListNoise = (change: PointerChange): boolean => {
  const tokens = change.pointer.split('/').slice(1).map(unescapeToken);
  if (tokens.length !== 2 || tokens[0] !== 'spec' || !Object.hasOwn(LISTS, tokens[1]!)) return false;
  return (change.op === 'add' && isEmptyList(change.after)) || (change.op === 'remove' && isEmptyList(change.before));
};

const idOf = (entry: unknown, index: number): string => (isRecord(entry) && typeof entry.id === 'string' && entry.id !== '' ? entry.id : `#${index}`);

export function describeChanges(changes: PointerChange[], base: unknown, draft: unknown): ViewChange[] {
  return changes
    .filter((change) => !isEmptyListNoise(change))
    .map((change) => {
      const tokens = change.pointer.split('/').slice(1).map(unescapeToken);
      const list = tokens[0] === 'spec' && tokens[1] !== undefined && Object.hasOwn(LISTS, tokens[1]) ? tokens[1] : undefined;
      const group = list === undefined ? undefined : LISTS[list];
      if (list !== undefined && group && tokens[2] !== undefined && /^\d+$/.test(tokens[2])) {
        const index = Number(tokens[2]);
        return { ...change, group, label: idAt(draft, list, index) ?? idAt(base, list, index) ?? `#${index}` };
      }
      if (list !== undefined && group && tokens.length === 2) {
        // The whole list was added, dropped or replaced: name the resources it holds.
        const held: unknown = change.op === 'remove' ? change.before : change.after;
        const label = Array.isArray(held) && held.length > 0 ? held.map(idOf).join(', ') : list;
        return { ...change, group, label };
      }
      const label = tokens[0] === 'spec' && tokens[1] !== undefined ? tokens[1] : (tokens[0] ?? 'document');
      return { ...change, group: 'setting', label };
    });
}

export function groupChanges(view: ViewChange[]): { group: ChangeGroup; changes: ViewChange[] }[] {
  return ORDER.map((group) => ({ group, changes: view.filter((change) => change.group === group) })).filter((entry) => entry.changes.length > 0);
}

/** Above this size the review page says that the comparison may take a moment (R13). */
export const SIZE_NOTE_BYTES = 1_048_576;

export const documentBytes = (document: unknown): number => new TextEncoder().encode(JSON.stringify(document) ?? '').length;
