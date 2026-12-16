import { describe, expect, it } from 'vitest';
import type { Listener } from '../../contract/native-config';
import { clientIpSummary, fromForm, toForm } from './listenerForm';

const plain: Listener = { id: 'http', address: '127.0.0.1:8080', protocol: 'HTTP', http2: false };
const trusted: Listener = { ...plain, client_ip: { trusted_proxies: ['10.0.0.0/8', '2001:db8:10::/48'] } };

describe('listenerForm', () => {
  it('starts untrusted with the defaults when the listener has no client_ip', () => {
    expect(toForm(plain)).toEqual({ trust: false, trustedProxies: '', header: 'x_forwarded_for', maxHops: '1' });
    expect(fromForm(toForm(plain), plain)).toBeNull();
  });

  it('saves an untouched listener unchanged, without writing defaults', () => {
    expect(fromForm(toForm(trusted), trusted)).toEqual(trusted.client_ip);
    const explicit: Listener = {
      ...plain,
      client_ip: { trusted_proxies: ['10.0.0.0/8'], header: 'x_forwarded_for', max_hops: 1 },
    };
    expect(fromForm(toForm(explicit), explicit)).toEqual(explicit.client_ip);
  });

  it('writes one range per line, the header and the hop count', () => {
    const form = { trust: true, trustedProxies: ' 10.0.0.0/8\n\n192.0.2.0/24 ', header: 'forwarded' as const, maxHops: '3' };
    expect(fromForm(form, plain)).toEqual({
      trusted_proxies: ['10.0.0.0/8', '192.0.2.0/24'],
      header: 'forwarded',
      max_hops: 3,
    });
  });

  it('keeps the previous hop count when the text is not a whole number', () => {
    const before: Listener = { ...plain, client_ip: { trusted_proxies: ['10.0.0.0/8'], max_hops: 2 } };
    expect(fromForm({ ...toForm(before), maxHops: '2.5' }, before)?.max_hops).toBe(2);
  });

  it('summarises the client IP source', () => {
    expect(clientIpSummary(plain)).toBe('Connection address');
    expect(clientIpSummary(trusted)).toBe('From X-Forwarded-For via 2 trusted ranges, up to 1 hop');
    expect(
      clientIpSummary({ ...plain, client_ip: { trusted_proxies: ['10.0.0.0/8'], header: 'forwarded', max_hops: 2 } }),
    ).toBe('From Forwarded via 1 trusted range, up to 2 hops');
  });
});
