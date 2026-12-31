import { describe, expect, it } from 'vitest';
import { isEditablePolicyKind, isPolicyKind, isReadOnlyPolicyKind, policyKindLabel, POLICY_KINDS } from './policyKind';

describe('policy kinds', () => {
  it('knows every kind of the schema and labels each one', () => {
    expect(POLICY_KINDS).toContain('api_key');
    for (const kind of POLICY_KINDS) {
      expect(isPolicyKind(kind)).toBe(true);
      expect(policyKindLabel(kind)).not.toBe('');
    }
    expect(policyKindLabel('api_key')).toBe('API key');
  });

  it('edits five kinds and only lists the authorization, API key, client certificate and introspection kinds', () => {
    expect(POLICY_KINDS.filter((kind) => isEditablePolicyKind(kind))).toEqual([
      'local_rate_limit',
      'jwt',
      'ip_access',
      'cors',
      'response_cache',
    ]);
    expect(POLICY_KINDS.filter((kind) => isReadOnlyPolicyKind(kind))).toEqual(['authorization', 'api_key', 'client_cert', 'introspection']);
    expect(isEditablePolicyKind('api_key')).toBe(false);
    expect(isEditablePolicyKind('client_cert')).toBe(false);
    expect(isEditablePolicyKind('introspection')).toBe(false);
    expect(policyKindLabel('introspection')).toBe('Token introspection');
    expect(isEditablePolicyKind('nope')).toBe(false);
  });
});
