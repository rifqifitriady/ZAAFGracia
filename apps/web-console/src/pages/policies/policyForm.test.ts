import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../../draft/example';
import { checkSchema } from '../../schema/schemaCheck';
import { blankPolicy, fromForm, invalidNumberFields, toForm } from './policyForm';

describe('policyForm', () => {
  it('round-trips the example rate limit', () => {
    const policy = loadExampleConfig().spec.policies[0]!;
    expect(fromForm(toForm(policy), policy)).toEqual(policy);
  });

  it('round-trips a blank JWT policy', () => {
    const policy = blankPolicy('jwt');
    expect(fromForm(toForm(policy), policy)).toEqual(policy);
  });

  it('never coerces a number that is not a whole decimal integer', () => {
    const policy = loadExampleConfig().spec.policies[0]!;
    for (const bad of ['lots', '1.5', '2abc', '', ' ', '-1', '+1', '1e3', '0x10']) {
      const edited = fromForm({ ...toForm(policy), burst: bad }, policy);
      // The saved value stays a number (the original); the editor reports and blocks instead.
      expect(edited).toEqual(policy);
      expect(invalidNumberFields({ ...toForm(policy), burst: bad }, policy.kind)).toEqual(['burst']);
    }
  });

  it('reports invalid integer fields in form order', () => {
    const policy = blankPolicy('jwt');
    const form = { ...toForm(policy), clock_skew_seconds: '3.5', refresh_seconds: 'x' };
    expect(invalidNumberFields(form, 'jwt')).toEqual(['refresh_seconds', 'clock_skew_seconds']);
    expect(invalidNumberFields(toForm(policy), 'jwt')).toEqual([]);
  });

  it('blank JWT policy fails only on the fields the user must fill in', () => {
    const config = loadExampleConfig();
    config.spec.policies = [{ ...blankPolicy('jwt'), id: 'auth' }];
    config.spec.routes[0]!.policy_ids = [];
    const pointers = checkSchema(config).map((i) => i.pointer);
    expect(pointers).toEqual(['/spec/policies/0/issuer', '/spec/policies/0/audience']);
  });

  it('a non-https JWKS URL is a schema issue on jwks_url', () => {
    const config = loadExampleConfig();
    config.spec.policies = [
      { ...blankPolicy('jwt'), id: 'auth', issuer: 'i', audience: 'a', jwks_url: 'http://idp.example.org/jwks' } as never,
    ];
    config.spec.routes[0]!.policy_ids = [];
    expect(checkSchema(config).map((i) => i.pointer)).toEqual(['/spec/policies/0/jwks_url']);
  });
});
