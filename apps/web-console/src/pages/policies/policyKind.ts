import type { Policy } from '../../contract/native-config';
import { strings } from '../../i18n/strings';

export type PolicyKind = Policy['kind'];

/** Every policy kind, in the order of the schema's `$defs/policy/oneOf` branches. */
export const POLICY_KINDS: readonly PolicyKind[] = ['local_rate_limit', 'jwt', 'ip_access', 'cors', 'response_cache'];

export function isPolicyKind(value: unknown): value is PolicyKind {
  return POLICY_KINDS.includes(value as PolicyKind);
}

/** The display name of a policy kind, shared by every page that names one. */
export function policyKindLabel(kind: PolicyKind): string {
  switch (kind) {
    case 'local_rate_limit':
      return strings.policies.kindRateLimit;
    case 'jwt':
      return strings.policies.kindJwt;
    case 'ip_access':
      return strings.policies.kindIpAccess;
    case 'cors':
      return strings.policies.kindCors;
    case 'response_cache':
      return strings.policies.kindResponseCache;
  }
}
