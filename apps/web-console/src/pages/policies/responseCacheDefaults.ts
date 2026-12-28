/**
 * What the gateway uses for a response cache policy field that is left out. The numbers are the
 * `default` of the same fields in the configuration schema (`$defs/policy`, the `response_cache`
 * branch); `PoliciesPage.test.tsx` fails if they drift apart. They are shown, never saved.
 */
export const RESPONSE_CACHE_DEFAULTS = {
  maxTtlSeconds: 300,
  maxBodyBytes: 1048576,
  revision: 0,
} as const;
