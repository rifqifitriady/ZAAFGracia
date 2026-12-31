import type { Policy } from '../../contract/native-config';
import { strings } from '../../i18n/strings';

export type PolicyKind = Policy['kind'];

/** Every policy kind, in the order of the schema's `$defs/policy/oneOf` branches. */
export const POLICY_KINDS: readonly PolicyKind[] = [
  'local_rate_limit',
  'jwt',
  'ip_access',
  'cors',
  'authorization',
  'response_cache',
  'api_key',
  'client_cert',
  'introspection',
];

/**
 * The kinds the console creates and edits. An `authorization` or `api_key` policy is listed and kept
 * as it is in a draft, and written in the configuration file or through the API: it is not edited here.
 * A `client_cert` policy is kept the same way: its mappings and revocations are certificate data that
 * belongs in a file or the API, not in a form. An `introspection` policy is kept the same way: its
 * endpoint and client credential are written in the configuration file or through the API.
 */
export type EditablePolicyKind = Exclude<PolicyKind, 'authorization' | 'api_key' | 'client_cert' | 'introspection'>;

/** The kinds the console shows and keeps but does not edit. */
export function isReadOnlyPolicyKind(value: PolicyKind): boolean {
  return value === 'authorization' || value === 'api_key' || value === 'client_cert' || value === 'introspection';
}

export function isEditablePolicyKind(value: unknown): value is EditablePolicyKind {
  return isPolicyKind(value) && !isReadOnlyPolicyKind(value);
}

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
    case 'authorization':
      return strings.policies.kindAuthorization;
    case 'api_key':
      return strings.policies.kindApiKey;
    case 'response_cache':
      return strings.policies.kindResponseCache;
    case 'client_cert':
      return strings.policies.kindClientCert;
    case 'introspection':
      return strings.policies.kindIntrospection;
  }
}
