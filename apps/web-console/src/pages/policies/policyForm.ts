import type { CorsPolicy, IpAccessPolicy, JwtPolicy, LocalRateLimitPolicy, Policy } from '../../contract/native-config';
import { listEntries } from '../../ui/listText';
import { ALL_METHODS, isWholeNumber } from '../routes/routeForm';
import type { EditablePolicyKind } from './policyKind';

export function blankPolicy(kind: EditablePolicyKind): Policy {
  switch (kind) {
    case 'jwt':
      return {
        id: '',
        kind: 'jwt',
        algorithm: 'RS256',
        issuer: '',
        audience: '',
        jwks_url: 'https://',
        refresh_seconds: 300,
        max_stale_seconds: 900,
        clock_skew_seconds: 30,
      };
    case 'local_rate_limit':
      return { id: '', kind: 'local_rate_limit', rate_per_second: 100, burst: 200, key: 'client_ip' };
    case 'ip_access':
      return { id: '', kind: 'ip_access', allow: [], deny: [] };
    case 'cors':
      return { id: '', kind: 'cors', allow_origins: [], allow_methods: ['GET'] };
    case 'response_cache':
      return { id: '', kind: 'response_cache' };
  }
}

/** Integer policy fields, in form order. They are edited as text and checked with `isWholeNumber`. */
export const NUMERIC_FIELDS = {
  local_rate_limit: ['rate_per_second', 'burst'] as const satisfies (keyof LocalRateLimitPolicy)[],
  jwt: ['refresh_seconds', 'max_stale_seconds', 'clock_skew_seconds'] as const satisfies (keyof JwtPolicy)[],
  ip_access: [] as const satisfies (keyof IpAccessPolicy)[],
  cors: ['max_age_seconds'] as const satisfies (keyof CorsPolicy)[],
  authorization: [] as const,
  api_key: [] as const,
  response_cache: [] as const,
  client_cert: [] as const,
  introspection: [] as const,
};

/** Integer fields that may be left empty: empty text means the key is absent. */
const OPTIONAL_NUMBERS = new Set<string>(['max_age_seconds']);
/** Array fields edited as text, one entry per line. */
export const LIST_FIELDS = new Set<string>(['allow', 'deny', 'allow_origins', 'allow_headers', 'expose_headers']);
/** List fields left out of the policy when they end up empty (`allow_origins` is required). */
const OPTIONAL_LISTS = new Set<string>(['allow', 'deny', 'allow_headers', 'expose_headers']);
/** Header-name lists: names are lowercased on save. */
const HEADER_LISTS = new Set<string>(['allow_headers', 'expose_headers']);
/** Method lists, edited as a comma-joined set of checked methods. */
const METHOD_FIELDS = new Set<string>(['allow_methods']);
/** Booleans, edited as "true" or "false". */
const BOOLEAN_FIELDS = new Set<string>(['allow_credentials']);

/**
 * Every value as text: lists newline-joined, `allow_methods` comma-joined, booleans "true"/"false".
 * An absent optional field has no key (an empty input).
 */
export type PolicyForm = Record<string, string>;

export function toForm(policy: Policy): PolicyForm {
  // The cache policy has nested and list fields the form cannot show; only the id is edited and
  // `fromForm` keeps every other field of the original untouched.
  if (policy.kind === 'response_cache') return { id: policy.id };
  return Object.fromEntries(
    Object.entries(policy)
      .filter(([k, v]) => isFormValue(k, v))
      .map(([k, v]) => [k, Array.isArray(v) ? v.join(METHOD_FIELDS.has(k) ? ',' : '\n') : String(v)]),
  );
}

/**
 * Whether the form edits this field. An object (`identity`), a list of objects, or a boolean the
 * form has no checkbox for (`allow_any_authenticated`) is not text: turning it into text and back
 * would save "[object Object]" or the string "true" over it. Such a field has no key in the form,
 * and `fromForm` keeps it from the original policy.
 */
function isFormValue(key: string, value: unknown): boolean {
  if (Array.isArray(value)) return value.every((entry) => typeof entry === 'string');
  if (typeof value === 'boolean') return BOOLEAN_FIELDS.has(key);
  return typeof value !== 'object' || value === null;
}

/** Integer fields whose text is not a whole decimal integer, in form order. These block saving. */
export function invalidNumberFields(form: PolicyForm, kind: Policy['kind']): string[] {
  return (NUMERIC_FIELDS[kind] as readonly string[]).filter((name) => {
    const text = form[name] ?? '';
    return !isWholeNumber(text) && !(OPTIONAL_NUMBERS.has(name) && text.trim() === '');
  });
}

/**
 * Applies the form to the original policy. An integer field that is not a whole number is never
 * coerced: the original number is kept here, and the editor reports the field error and blocks
 * saving (see `invalidNumberFields`), so the draft never holds a number the user did not type.
 * Lists are trimmed with blank lines dropped, header names lowercased, and an optional list or
 * number left empty is removed from the policy.
 */
export function fromForm(form: PolicyForm, original: Policy): Policy {
  const numeric = new Set<string>(NUMERIC_FIELDS[original.kind]);
  const result: Record<string, unknown> = { ...original };
  for (const [k, v] of Object.entries(form)) {
    if (numeric.has(k)) {
      if (OPTIONAL_NUMBERS.has(k) && v.trim() === '') delete result[k];
      else if (isWholeNumber(v)) result[k] = Number(v);
    } else if (LIST_FIELDS.has(k)) {
      const entries = listEntries(v).map((entry) => (HEADER_LISTS.has(k) ? entry.toLowerCase() : entry));
      if (entries.length === 0 && OPTIONAL_LISTS.has(k)) delete result[k];
      else result[k] = entries;
    } else if (METHOD_FIELDS.has(k)) {
      const checked = v.split(',');
      result[k] = ALL_METHODS.filter((method) => checked.includes(method));
    } else if (BOOLEAN_FIELDS.has(k)) {
      result[k] = v === 'true';
    } else {
      result[k] = k === 'id' ? v.trim() : v;
    }
  }
  return result as unknown as Policy;
}
