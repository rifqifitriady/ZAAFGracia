import schema from '../../../../../contracts/config/native-v1alpha1.schema.json';
import type { RouteFilter, RouteMatch } from '../../contract/native-config';
import { isReservedIdentityHeader } from '../../schema/identityPrefix';

/** At most this many changes per table: one table is one modifier (the schema's and the Rust compiler's `maxItems`). */
export const MAX_CHANGES = 16;

/** The names the gateway owns, read from the shared schema so the console cannot drift from it. */
export const PROTECTED_REQUEST_HEADERS: readonly string[] = schema.$defs.requestHeaderName.not.enum;
export const PROTECTED_RESPONSE_HEADERS: readonly string[] = schema.$defs.responseHeaderName.not.enum;
const MANAGED = 'This header is managed by the gateway and cannot be changed here.';
const TOO_MANY = `At most ${MAX_CHANGES} changes.`;

export type Operation = 'set' | 'add' | 'remove';
export type PathMode = 'keep' | 'prefix' | 'full';
export type TableName = 'requestHeaders' | 'responseHeaders' | 'query';

/** One line of a changes table: the value of a `remove` is ignored. */
export interface ChangeRow {
  op: Operation;
  name: string;
  value: string;
}

/** Form state of a route's `filters`: one rewrite and three tables of changes. */
export interface FiltersForm {
  rewrite: boolean;
  pathMode: PathMode;
  pathValue: string;
  hostname: string;
  requestHeaders: ChangeRow[];
  responseHeaders: ChangeRow[];
  query: ChangeRow[];
}

type PathMatch = Pick<RouteMatch['path'], 'type' | 'value'>;
type Change = { name: string; value: string };
type Modifier = { type: RouteFilter['type']; set?: Change[]; add?: Change[]; remove?: string[] };

export function blankFiltersForm(): FiltersForm {
  return {
    rewrite: false,
    pathMode: 'keep',
    pathValue: '',
    hostname: '',
    requestHeaders: [],
    responseHeaders: [],
    query: [],
  };
}

function rowsOf(filter: Modifier | undefined): ChangeRow[] {
  return [
    ...(filter?.set ?? []).map((c) => ({ op: 'set' as const, name: c.name, value: c.value })),
    ...(filter?.add ?? []).map((c) => ({ op: 'add' as const, name: c.name, value: c.value })),
    ...(filter?.remove ?? []).map((name) => ({ op: 'remove' as const, name, value: '' })),
  ];
}

export function filtersToForm(filters: RouteFilter[] | undefined): FiltersForm {
  const form = blankFiltersForm();
  for (const filter of filters ?? []) {
    if (filter.type === 'url_rewrite') {
      form.rewrite = true;
      form.hostname = filter.hostname ?? '';
      if (filter.path) {
        form.pathMode = filter.path.type === 'replace_prefix_match' ? 'prefix' : 'full';
        form.pathValue = filter.path.value;
      }
    } else if (filter.type === 'request_header_modifier') {
      form.requestHeaders = rowsOf(filter);
    } else if (filter.type === 'response_header_modifier') {
      form.responseHeaders = rowsOf(filter);
    } else if (filter.type === 'request_query_modifier') {
      form.query = rowsOf(filter);
    }
    // Any other `type` is not edited by the form (see filtersFromForm).
  }
  return form;
}

function modifierFrom(rows: ChangeRow[], lowercase: boolean, original: RouteFilter | undefined, type: RouteFilter['type']) {
  if (rows.length === 0) return null;
  const name = (row: ChangeRow) => (lowercase ? row.name.trim().toLowerCase() : row.name.trim());
  const pairs = (op: Operation) => rows.filter((r) => r.op === op).map((r) => ({ name: name(r), value: r.value }));
  const filter: Modifier = { ...(original as Modifier | undefined), type };
  delete filter.set;
  delete filter.add;
  delete filter.remove;
  if (pairs('set').length) filter.set = pairs('set');
  if (pairs('add').length) filter.add = pairs('add');
  const remove = rows.filter((r) => r.op === 'remove').map(name);
  if (remove.length) filter.remove = remove;
  return filter as RouteFilter;
}

/**
 * The route's `filters` for the form, or `undefined` when there is none: a route without a filter
 * has no `filters` key. Filters keep their original order and any field the console does not edit;
 * a type that was added comes after them in a fixed order; header names are lowercased and trimmed,
 * query names are kept as typed (they are case-sensitive).
 */
export function filtersFromForm(form: FiltersForm, original: RouteFilter[] | undefined): RouteFilter[] | undefined {
  const originalOf = (type: RouteFilter['type']) => original?.find((f) => f.type === type);
  let rewrite: RouteFilter | null = null;
  const hostname = form.hostname.trim();
  const hasPath = form.rewrite && form.pathMode !== 'keep';
  if (form.rewrite && (hostname !== '' || hasPath)) {
    const next: Record<string, unknown> = { ...(originalOf('url_rewrite') as object | undefined), type: 'url_rewrite' };
    delete next.hostname;
    delete next.path;
    if (hostname !== '') next.hostname = hostname;
    if (hasPath) {
      next.path = { type: form.pathMode === 'prefix' ? 'replace_prefix_match' : 'replace_full_path', value: form.pathValue };
    }
    rewrite = next as unknown as RouteFilter;
  }
  const built: Record<RouteFilter['type'], RouteFilter | null> = {
    url_rewrite: rewrite,
    request_header_modifier: modifierFrom(form.requestHeaders, true, originalOf('request_header_modifier'), 'request_header_modifier'),
    response_header_modifier: modifierFrom(form.responseHeaders, true, originalOf('response_header_modifier'), 'response_header_modifier'),
    request_query_modifier: modifierFrom(form.query, false, originalOf('request_query_modifier'), 'request_query_modifier'),
  };
  const order: RouteFilter['type'][] = [
    'url_rewrite',
    'request_header_modifier',
    'response_header_modifier',
    'request_query_modifier',
  ];
  // A filter whose `type` the console does not know passes through untouched, in its place.
  const known = (type: string) => Object.prototype.hasOwnProperty.call(built, type);
  const kept = (original ?? [])
    .map((f) => (known(f.type) ? built[f.type] : f))
    .filter((f): f is RouteFilter => f !== null);
  const added = order.filter((t) => !originalOf(t)).map((t) => built[t]).filter((f): f is RouteFilter => f !== null);
  const filters = [...kept, ...added];
  return filters.length === 0 ? undefined : filters;
}

/**
 * What a path rewrite does to a request target (spec 5.3), the TypeScript twin of
 * `CompiledFilters::effective`; `contracts/config/test-vectors/url-rewrite-v1.json` runs against both.
 * The query is never changed here.
 */
export function effectiveTarget(match: PathMatch, mode: PathMode, value: string, target: string): string {
  if (mode === 'keep') return target;
  const cut = target.indexOf('?');
  const path = cut === -1 ? target : target.slice(0, cut);
  const query = cut === -1 ? '' : target.slice(cut);
  if (mode === 'full') return value + query;
  const trimmed = match.value.replace(/\/+$/, '');
  const prefix = trimmed === '' ? '/' : trimmed;
  const rest = prefix === '/' ? (path === '/' ? '' : path) : path.slice(prefix.length);
  const head = value.replace(/\/+$/, '');
  return `${head + rest === '' ? '/' : head + rest}${query}`;
}

/** The example line under the rewrite inputs, or `null` when the path is kept. */
export function rewritePreview(form: FiltersForm, match: PathMatch): string | null {
  if (!form.rewrite || form.pathMode === 'keep') return null;
  // An empty or relative target is not a rewrite the gateway accepts, so there is nothing to preview yet.
  if (!form.pathValue.startsWith('/')) return null;
  const trimmed = match.value.replace(/\/+$/, '');
  const example = match.type === 'Exact' ? match.value : `${trimmed}/example`;
  return `GET ${example} → ${effectiveTarget(match, form.pathMode, form.pathValue, example)}`;
}

export interface FilterIssue {
  table: TableName;
  row: number;
  message: string;
}

const TABLES: TableName[] = ['requestHeaders', 'responseHeaders', 'query'];

/** Immediate, non-blocking checks: protected names, a name used twice in one table, line breaks. */
export function filterIssues(form: FiltersForm): FilterIssue[] {
  const issues: FilterIssue[] = [];
  for (const table of TABLES) {
    const seen = new Set<string>();
    form[table].forEach((row, index) => {
      if (index >= MAX_CHANGES) issues.push({ table, row: index, message: TOO_MANY });
      const query = table === 'query';
      const name = query ? row.name.trim() : row.name.trim().toLowerCase();
      const protectedNames = table === 'requestHeaders' ? PROTECTED_REQUEST_HEADERS : PROTECTED_RESPONSE_HEADERS;
      if (!query) {
        const owned =
          protectedNames.includes(name) ||
          (table === 'requestHeaders' && (name.startsWith('x-forwarded-') || isReservedIdentityHeader(name))) ||
          (table === 'responseHeaders' && name.startsWith('access-control-'));
        if (owned) issues.push({ table, row: index, message: MANAGED });
      }
      if (/[\r\n]/.test(row.name) || (row.op !== 'remove' && /[\r\n]/.test(row.value))) {
        issues.push({ table, row: index, message: 'A value cannot contain a line break.' });
      }
      if (name !== '') {
        if (seen.has(name)) issues.push({ table, row: index, message: 'Each name may appear once in this table.' });
        seen.add(name);
      }
    });
  }
  return issues;
}

export type FilterField =
  | { field: 'form' | 'rewrite' | 'hostname' | 'pathMode' | 'pathValue' }
  | { table: TableName; row?: number };

const TABLE_OF: Partial<Record<RouteFilter['type'], TableName>> = {
  request_header_modifier: 'requestHeaders',
  response_header_modifier: 'responseHeaders',
  request_query_modifier: 'query',
};

/**
 * Maps a pointer below a route's `filters` to the rewrite field or table row that edits it, or
 * `null` when it is not under `filters`. `filters` is the array the pointer was computed on, so
 * the filter at index k is the one the issue is about.
 *
 * `form` is the form as it is now. `/set/N`, `/add/N` and `/remove/N` name the Nth change of that
 * operation in the saved modifier, and `filtersFromForm` writes them in the table's row order, so
 * the row is the Nth row of that operation in `form`'s table whatever order the rows are in. When
 * no such row exists (the table changed since the pointer was computed) the table is returned
 * without a row, like a pointer that names no index. A filter of an unknown `type` maps to the
 * whole form.
 */
export function fieldForFilterPointer(
  routePointer: string,
  pointer: string,
  filters: RouteFilter[] | undefined,
  form: FiltersForm,
): FilterField | null {
  const base = `${routePointer}/filters`;
  if (pointer !== base && !pointer.startsWith(`${base}/`)) return null;
  const parts = pointer.slice(base.length).split('/').slice(1);
  const filter = parts[0] === undefined ? undefined : filters?.[Number(parts[0])];
  if (!filter) return { field: 'form' };
  const [, section, index] = parts;
  if (filter.type === 'url_rewrite') {
    if (section === 'hostname') return { field: 'hostname' };
    if (section === 'path') return { field: parts[2] === 'type' ? 'pathMode' : 'pathValue' };
    return { field: 'rewrite' };
  }
  const table = Object.prototype.hasOwnProperty.call(TABLE_OF, filter.type) ? TABLE_OF[filter.type] : undefined;
  if (table === undefined) return { field: 'form' };
  if (section !== 'set' && section !== 'add' && section !== 'remove') return { table };
  if (index === undefined || !/^\d+$/.test(index)) return { table };
  let seen = Number(index);
  const row = form[table].findIndex((r) => r.op === section && seen-- === 0);
  return row === -1 ? { table } : { table, row };
}
