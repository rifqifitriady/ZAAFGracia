import { describe, expect, it } from 'vitest';
import { isReservedIdentityHeader } from './identityPrefix';

describe('isReservedIdentityHeader', () => {
  it('matches every spelling of the prefix after normalisation', () => {
    for (const name of [
      'x-zaaf-auth',
      'x-zaaf-auth-',
      'x-zaaf-auth-consumer',
      'X-Zaaf-Auth-Consumer',
      'x_zaaf_auth_consumer',
      'X_ZAAF_AUTH_CONSUMER',
      'X_Zaaf-Auth_Consumer',
      'x_zaaf_auth',
    ]) {
      expect(isReservedIdentityHeader(name), name).toBe(true);
    }
  });

  it('leaves the neighbours alone', () => {
    for (const name of ['x-zaaf-authx', 'x_zaaf_authx', 'x-zaaf-aut', 'x-zaaf', 'x-zaaf-user', 'y-zaaf-auth-consumer', '']) {
      expect(isReservedIdentityHeader(name), name).toBe(false);
    }
  });
});
