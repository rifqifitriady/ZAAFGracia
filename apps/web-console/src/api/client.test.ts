import { describe, expect, it, vi } from 'vitest';
import { ApiError, BackendUnavailable, createHttpConsoleApi } from './client';

function respond(status: number, body: unknown, type = 'application/json') {
  return new Response(body === undefined ? null : JSON.stringify(body), {
    status,
    headers: { 'content-type': type },
  });
}

describe('console API client', () => {
  it('sends the console header and JSON body on changes, never on reads', async () => {
    const fetchMock = vi.fn<typeof fetch>(async () => respond(200, { user: 'admin', must_change_password: true }));
    const api = createHttpConsoleApi(fetchMock);
    await api.login('admin', 'admin123');
    await api.getSession();
    const [loginUrl, init] = fetchMock.mock.calls[0]!;
    const login = init!;
    expect(loginUrl).toBe('/api/auth/login');
    expect(login.method).toBe('POST');
    expect(login.credentials).toBe('same-origin');
    expect(login.headers).toEqual({ 'X-ZAAF-Console': '1', 'Content-Type': 'application/json' });
    expect(JSON.parse(String(login.body))).toEqual({ username: 'admin', password: 'admin123' });
    expect(fetchMock.mock.calls[1]![1]!.headers).toEqual({});
  });

  it('puts the draft with If-Match', async () => {
    const fetchMock = vi.fn().mockResolvedValue(respond(200, { version: 4 }));
    const result = await createHttpConsoleApi(fetchMock).putDraft('{"a":1}', 3);
    expect(result).toEqual({ version: 4 });
    expect(fetchMock.mock.calls[0]![1]).toMatchObject({ method: 'PUT', body: '{"a":1}' });
    expect(fetchMock.mock.calls[0]![1].headers['If-Match']).toBe('"3"');
  });

  it('turns Problem Details into ApiError', async () => {
    const fetchMock = vi.fn().mockResolvedValue(
      respond(412, { code: 'version_conflict', title: 'Changed', current_version: 7 }, 'application/problem+json'),
    );
    const error = await createHttpConsoleApi(fetchMock).validate().catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 412, code: 'version_conflict', message: 'Changed' });
    expect((error as ApiError).body.current_version).toBe(7);
  });

  it('treats a network failure or an HTML answer as no backend', async () => {
    const offline = createHttpConsoleApi(vi.fn().mockRejectedValue(new TypeError('fetch failed')));
    await expect(offline.getSession()).rejects.toBeInstanceOf(BackendUnavailable);
    const spa = createHttpConsoleApi(vi.fn().mockResolvedValue(new Response('<!doctype html>', { status: 200 })));
    await expect(spa.getSession()).rejects.toBeInstanceOf(BackendUnavailable);
  });

  it('resolves logout (204) without a body', async () => {
    const api = createHttpConsoleApi(vi.fn().mockResolvedValue(new Response(null, { status: 204 })));
    await expect(api.logout()).resolves.toBeUndefined();
  });

  it('keeps the server fields of lockout, invalid-request and too-large answers', async () => {
    const locked = vi.fn().mockResolvedValue(
      new Response(
        JSON.stringify({ code: 'login_locked', title: 'Too many failed sign-in attempts.', detail: 'Try again in 30 seconds.', retry_after: 30 }),
        { status: 429, headers: { 'content-type': 'application/problem+json', 'Retry-After': '30' } },
      ),
    );
    const lockout = await createHttpConsoleApi(locked).login('admin', 'x').catch((e: unknown) => e);
    expect(lockout).toMatchObject({ status: 429, code: 'login_locked', message: 'Try again in 30 seconds.' });
    expect((lockout as ApiError).body.retry_after).toBe(30);

    const invalid = vi.fn().mockResolvedValue(
      respond(
        400,
        { code: 'invalid_request', title: 'The request body is not valid.', errors: [{ pointer: '/host', message: 'Field required' }] },
        'application/problem+json',
      ),
    );
    const bad = await createHttpConsoleApi(invalid)
      .explain({ host: '', method: 'GET', path: '/', headers: [] })
      .catch((e: unknown) => e);
    expect(bad).toMatchObject({ status: 400, code: 'invalid_request' });

    const big = vi.fn().mockResolvedValue(
      respond(413, { code: 'request_too_large', title: 'The request is larger than 65536 bytes.' }, 'application/problem+json'),
    );
    const large = await createHttpConsoleApi(big)
      .explain({ host: 'a', method: 'GET', path: '/', headers: [] })
      .catch((e: unknown) => e);
    expect(large).toMatchObject({ status: 413, code: 'request_too_large' });
  });
});
