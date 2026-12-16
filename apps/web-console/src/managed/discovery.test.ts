import { describe, expect, it } from 'vitest';
import { basenameFor, discoverMode, setNameOf } from './discovery';

const answer = (body: string, status: number, type: string) => (async () => new Response(body, { status, headers: { 'content-type': type } })) as unknown as typeof fetch;

describe('discoverMode', () => {
  it('asks the session endpoint with same-origin credentials and no poll mark', async () => {
    const calls: { url: string; init: RequestInit }[] = [];
    const fetchImpl = (async (url: string, init: RequestInit) => {
      calls.push({ url, init });
      return new Response('{"csrf_token":"t"}', { status: 200, headers: { 'content-type': 'application/json' } });
    }) as unknown as typeof fetch;
    await discoverMode(fetchImpl);
    expect(calls).toHaveLength(1);
    expect(calls[0]!.url).toBe('/api/auth/session');
    expect(calls[0]!.init.credentials).toBe('same-origin');
    expect(JSON.stringify(calls[0]!.init.headers)).not.toMatch(/poll/i);
  });

  it('recognises the managed console server by a 401 with mode managed or a 200 with a csrf token', async () => {
    expect(await discoverMode(answer('{"mode":"managed","login_url":"/auth/login"}', 401, 'application/problem+json'))).toEqual({ mode: 'managed' });
    expect(await discoverMode(answer('{"code":"session_expired","mode":"managed","login_url":"/auth/login"}', 401, 'application/problem+json'))).toEqual({ mode: 'managed' });
    expect(await discoverMode(answer('{"csrf_token":"t","subject":"s"}', 200, 'application/json'))).toEqual({ mode: 'managed' });
  });

  it('recognises the local console and example mode', async () => {
    expect(await discoverMode(answer('{"user":"admin"}', 200, 'application/json'))).toEqual({ mode: 'local' });
    expect(await discoverMode(answer('{"code":"unauthenticated"}', 401, 'application/problem+json'))).toEqual({ mode: 'local' });
    expect(await discoverMode(answer('{"csrf_token":5}', 200, 'application/json'))).toEqual({ mode: 'local' });
    expect(await discoverMode(answer('{"mode":"local"}', 401, 'application/problem+json'))).toEqual({ mode: 'local' });
    expect(await discoverMode(answer('null', 200, 'application/json'))).toEqual({ mode: 'local' });
    expect(await discoverMode(answer('<html></html>', 200, 'text/html'))).toEqual({ mode: 'example' });
    expect(await discoverMode(answer('missing', 404, 'text/plain'))).toEqual({ mode: 'example' });
  });

  it('never falls back to example mode when nothing answers or the server fails', async () => {
    expect(await discoverMode((() => Promise.reject(new TypeError('x'))) as unknown as typeof fetch)).toEqual({ mode: 'unreachable' });
    expect(await discoverMode(answer('oops', 502, 'text/html'))).toEqual({ mode: 'unreachable' });
    expect(await discoverMode(answer('{"a":', 200, 'application/json'))).toEqual({ mode: 'unreachable' });
  });

  it('treats a JSON failure answer as unreachable, not as a local console', async () => {
    expect(await discoverMode(answer('{"code":"internal"}', 500, 'application/problem+json'))).toEqual({ mode: 'unreachable' });
    expect(await discoverMode(answer('{"code":"idp_unavailable"}', 503, 'application/problem+json'))).toEqual({ mode: 'unreachable' });
    expect(await discoverMode(answer('{"code":"console_busy"}', 429, 'application/problem+json'))).toEqual({ mode: 'unreachable' });
    expect(await discoverMode(answer('slow down', 429, 'text/html'))).toEqual({ mode: 'unreachable' });
  });
});

describe('set basename', () => {
  it('is /sets/<name> inside a set and empty elsewhere', () => {
    expect(basenameFor('/sets/payments/configuration/rollouts')).toBe('/sets/payments');
    expect(basenameFor('/sets/payments')).toBe('/sets/payments');
    expect(basenameFor('/sets/pay%20x/')).toBe('/sets/pay%20x');
    expect(basenameFor('/')).toBe('');
    expect(basenameFor('/settings')).toBe('');
    expect(basenameFor('/sets')).toBe('');
    expect(basenameFor('/sets/')).toBe('');
    expect(basenameFor('/other/sets/payments')).toBe('');
  });

  it('decodes the set name', () => {
    expect(setNameOf('/sets/payments')).toBe('payments');
    expect(setNameOf('/sets/a%20b')).toBe('a b');
    expect(setNameOf('/sets/%E0%A4%A')).toBeNull();
    expect(setNameOf('')).toBeNull();
    expect(setNameOf('/sets/a/b')).toBeNull();
    expect(setNameOf('/other/a')).toBeNull();
    expect(setNameOf('/x/sets/payments')).toBeNull();
  });
});
