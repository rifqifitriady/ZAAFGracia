import { describe, expect, it } from 'vitest';
import type { CorsPolicy, Policy } from '../../contract/native-config';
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

  it('starts IP access and CORS policies blank, and CORS with GET', () => {
    expect(blankPolicy('ip_access')).toEqual({ id: '', kind: 'ip_access', allow: [], deny: [] });
    expect(blankPolicy('cors')).toEqual({ id: '', kind: 'cors', allow_origins: [], allow_methods: ['GET'] });
  });

  it('edits lists one entry per line, methods comma-joined and booleans as text', () => {
    const cors = {
      id: 'web',
      kind: 'cors' as const,
      allow_origins: ['https://a.example', 'http://localhost:5173'],
      allow_methods: ['GET' as const, 'POST' as const],
      allow_headers: ['content-type'],
      allow_credentials: true,
      max_age_seconds: 600,
    };
    const form = toForm(cors);
    expect(form).toMatchObject({
      allow_origins: 'https://a.example\nhttp://localhost:5173',
      allow_methods: 'GET,POST',
      allow_headers: 'content-type',
      allow_credentials: 'true',
      max_age_seconds: '600',
    });
    expect(fromForm(form, cors)).toEqual(cors);
  });

  it('trims entries, drops blank lines, lowercases header names and keeps method order', () => {
    const original = blankPolicy('cors');
    const saved = fromForm(
      {
        ...toForm(original),
        id: ' web ',
        allow_origins: '  https://a.example \n\n https://b.example',
        allow_methods: 'POST,GET',
        allow_headers: 'Content-Type\nX-Api-Version',
        allow_credentials: 'false',
      },
      original,
    );
    expect(saved).toEqual({
      id: 'web',
      kind: 'cors',
      allow_origins: ['https://a.example', 'https://b.example'],
      allow_methods: ['GET', 'POST'],
      allow_headers: ['content-type', 'x-api-version'],
      allow_credentials: false,
    });
  });

  it('omits optional lists and an empty max age, keeps the required origins list', () => {
    const ip = blankPolicy('ip_access');
    expect(fromForm({ ...toForm(ip), id: 'office', deny: '203.0.113.66' }, ip)).toEqual({
      id: 'office',
      kind: 'ip_access',
      deny: ['203.0.113.66'],
    });
    const cors: CorsPolicy = {
      id: '',
      kind: 'cors',
      allow_origins: [],
      allow_methods: ['GET'],
      expose_headers: ['x-request-id'],
      max_age_seconds: 600,
    };
    const form = { ...toForm(cors), max_age_seconds: '', expose_headers: '\n' };
    expect(invalidNumberFields(form, 'cors')).toEqual([]);
    expect(fromForm(form, cors)).toEqual({ id: '', kind: 'cors', allow_origins: [], allow_methods: ['GET'] });
    expect(invalidNumberFields({ ...form, max_age_seconds: '1.5' }, 'cors')).toEqual(['max_age_seconds']);
  });
});

describe('policyForm: fields the form does not edit', () => {
  const jwt = {
    ...blankPolicy('jwt'),
    id: 'auth',
    issuer: 'https://idp.example.org',
    audience: 'orders',
    identity: { scope_claims: ['scope'], role_claim: ['realm_access', 'roles'], claims: ['dept'], forward: true },
    allow_any_authenticated: true,
    forward_credential: false,
  } as Policy;

  it('leaves an object or a boolean the form has no field for out of the form', () => {
    const form = toForm(jwt);
    expect(form).not.toHaveProperty('identity');
    expect(form).not.toHaveProperty('allow_any_authenticated');
    expect(form).not.toHaveProperty('forward_credential');
    expect(form.issuer).toBe('https://idp.example.org');
  });

  it('saves the identity block, allow_any_authenticated and forward_credential unchanged after an edit', () => {
    const edited = fromForm({ ...toForm(jwt), audience: 'billing' }, jwt) as unknown as Record<string, unknown>;
    expect(edited.audience).toBe('billing');
    expect(edited.identity).toEqual({
      scope_claims: ['scope'],
      role_claim: ['realm_access', 'roles'],
      claims: ['dept'],
      forward: true,
    });
    expect(edited.allow_any_authenticated).toBe(true);
    // The switch that keeps the token from the upstream must survive an edit of another field.
    expect(edited.forward_credential).toBe(false);
    expect(fromForm(toForm(jwt), jwt)).toEqual(jwt);
  });

  it('saves the token profile and the required claims of a jwt policy unchanged after an edit', () => {
    const profiled = {
      ...jwt,
      token_profile: 'rfc9068',
      required_claims: [
        { name: 'token_use', one_of: ['access'] },
        { name: 'azp', one_of: ['web-app', 'mobile-app'] },
      ],
    } as Policy;
    const form = toForm(profiled);
    expect(form.token_profile).toBe('rfc9068'); // a string the form edits as text
    expect(form).not.toHaveProperty('required_claims'); // a list of objects the form has no field for
    const edited = fromForm({ ...form, audience: 'billing' }, profiled) as unknown as Record<string, unknown>;
    expect(edited.token_profile).toBe('rfc9068');
    expect(edited.required_claims).toEqual([
      { name: 'token_use', one_of: ['access'] },
      { name: 'azp', one_of: ['web-app', 'mobile-app'] },
    ]);
    expect(fromForm(form, profiled)).toEqual(profiled);
  });

  it('keeps editing the booleans it does know', () => {
    const cors = { id: 'web', kind: 'cors' as const, allow_origins: ['https://a.example'], allow_methods: ["GET" as const], allow_credentials: true };
    expect(toForm(cors).allow_credentials).toBe('true');
  });
});
