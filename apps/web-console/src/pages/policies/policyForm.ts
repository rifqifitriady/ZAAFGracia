import type { CorsPolicy, IpAccessPolicy, JwtPolicy, LocalRateLimitPolicy, Policy } from '../../contract/native-config';
import { isWholeNumber } from '../routes/routeForm';

export function blankPolicy(kind: Policy['kind']): Policy {
  return kind === 'jwt'
    ? {
        id: '',
        kind: 'jwt',
        algorithm: 'RS256',
        issuer: '',
        audience: '',
        jwks_url: 'https://',
        refresh_seconds: 300,
        max_stale_seconds: 900,
        clock_skew_seconds: 30,
      }
    : { id: '', kind: 'local_rate_limit', rate_per_second: 100, burst: 200, key: 'client_ip' };
}

/** Integer policy fields, in form order. They are edited as text and checked with `isWholeNumber`. */
export const NUMERIC_FIELDS = {
  local_rate_limit: ['rate_per_second', 'burst'] as const satisfies (keyof LocalRateLimitPolicy)[],
  jwt: ['refresh_seconds', 'max_stale_seconds', 'clock_skew_seconds'] as const satisfies (keyof JwtPolicy)[],
  ip_access: [] as const satisfies (keyof IpAccessPolicy)[],
  cors: [] as const satisfies (keyof CorsPolicy)[],
};

export type PolicyForm = Record<string, string>;

export function toForm(policy: Policy): PolicyForm {
  return Object.fromEntries(Object.entries(policy).map(([k, v]) => [k, String(v)]));
}

/** Integer fields whose text is not a whole decimal integer, in form order. These block saving. */
export function invalidNumberFields(form: PolicyForm, kind: Policy['kind']): string[] {
  return NUMERIC_FIELDS[kind].filter((name) => !isWholeNumber(form[name] ?? ''));
}

/**
 * Applies the form to the original policy. An integer field that is not a whole number is never
 * coerced: the original number is kept here, and the editor reports the field error and blocks
 * saving (see `invalidNumberFields`), so the draft never holds a number the user did not type.
 */
export function fromForm(form: PolicyForm, original: Policy): Policy {
  const numeric = new Set<string>(NUMERIC_FIELDS[original.kind]);
  const applied = Object.fromEntries(
    Object.entries(form).map(([k, v]) => {
      if (numeric.has(k)) {
        return [k, isWholeNumber(v) ? Number(v) : (original as unknown as Record<string, unknown>)[k]];
      }
      return [k, k === 'id' ? v.trim() : v];
    }),
  );
  return { ...original, ...applied } as Policy;
}
