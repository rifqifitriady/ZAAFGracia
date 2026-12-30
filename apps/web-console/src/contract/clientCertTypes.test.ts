import { describe, expect, expectTypeOf, it } from 'vitest';
import type { CertMapping, CertRevocation, ClientAuth, ClientCertPolicy, Listener, Policy } from './native-config';

// The generated types of the client certificate shapes are plain interfaces: a misspelled key is a type
// error, not something an index signature swallows.

describe('client certificate contract types', () => {
  it('names the listener block and the policy, and the listener and policy use them', () => {
    expectTypeOf<Listener['client_auth']>().toEqualTypeOf<ClientAuth | undefined>();
    expectTypeOf<Extract<Policy, { kind: 'client_cert' }>>().toEqualTypeOf<ClientCertPolicy>();
    expectTypeOf<NonNullable<ClientCertPolicy['mappings']>>().toEqualTypeOf<CertMapping[]>();
    expectTypeOf<NonNullable<ClientCertPolicy['credential_set']>>().toEqualTypeOf<string>();
    expectTypeOf<NonNullable<ClientCertPolicy['revoked']>>().toEqualTypeOf<CertRevocation[]>();
    expectTypeOf<NonNullable<CertMapping['scopes']>>().toEqualTypeOf<string[]>();
  });

  it('refuses a key the shapes do not have', () => {
    const auth: ClientAuth = { ca_file: '/etc/gateway/tls/clients.pem', mode: 'required' };
    // @ts-expect-error a misspelled key does not compile
    const typo: ClientAuth = { ca_fil: '/etc/gateway/tls/clients.pem' };
    // @ts-expect-error nor does a key the mapping row does not have
    const row: CertMapping = { san_uri: 'spiffe://acme/orders', consumer: 'orders', consumr: 'x' };
    // @ts-expect-error a revocation row has no consumer
    const revocation: CertRevocation = { cert_sha256: 'a'.repeat(64), consumer: 'x' };
    expect([auth.mode, typo, row, revocation].length).toBe(4);
  });
});
