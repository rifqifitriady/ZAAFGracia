import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  APPLY_REQUEST_TIMEOUT_MS,
  ApiError,
  BackendUnavailable,
  createHttpConsoleApi,
  endsSession,
  NoAnswer,
  REQUEST_TIMEOUT_MS,
  RUNTIME_REQUEST_TIMEOUT_MS,
  TRAFFIC_REQUEST_TIMEOUT_MS,
} from './client';

const OP1 = '00000000-0000-4000-8000-000000000001';
const OP2 = '00000000-0000-4000-8000-000000000002';
const OP3 = '00000000-0000-4000-8000-000000000003';
const OP4 = '00000000-0000-4000-8000-000000000004';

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

  it('treats only a non-JSON answer below 500 as no backend', async () => {
    const spa = createHttpConsoleApi(vi.fn().mockResolvedValue(new Response('<!doctype html>', { status: 200 })));
    await expect(spa.getSession()).rejects.toBeInstanceOf(BackendUnavailable);
    const notFound = createHttpConsoleApi(
      vi.fn().mockResolvedValue(new Response('Not found', { status: 404, headers: { 'content-type': 'text/plain' } })),
    );
    await expect(notFound.getSession()).rejects.toBeInstanceOf(BackendUnavailable);
  });

  it('reports no answer and a non-JSON server error as failures, not as no backend', async () => {
    const offline = createHttpConsoleApi(vi.fn().mockRejectedValue(new TypeError('fetch failed')));
    const noAnswer = await offline.getSession().catch((e: unknown) => e);
    expect(noAnswer).toBeInstanceOf(NoAnswer);
    expect(noAnswer).not.toBeInstanceOf(BackendUnavailable);

    const proxy = createHttpConsoleApi(
      vi.fn().mockResolvedValue(new Response('<h1>Bad Gateway</h1>', { status: 502, headers: { 'content-type': 'text/html' } })),
    );
    const badGateway = await proxy.getSession().catch((e: unknown) => e);
    expect(badGateway).toBeInstanceOf(ApiError);
    expect(badGateway).toMatchObject({ status: 502, code: 'http_error', message: 'The local console answered with HTTP 502.' });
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
    expect(lockout).toMatchObject({ status: 429, code: 'login_locked', message: 'Try again in 30 seconds.', retryAfter: 30 });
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

  it('reads Retry-After only when it is a number of seconds', async () => {
    const answer = (retryAfter: string) =>
      createHttpConsoleApi(
        vi.fn().mockResolvedValue(
          new Response(JSON.stringify({ code: 'login_locked' }), {
            status: 429,
            headers: { 'content-type': 'application/problem+json', 'Retry-After': retryAfter },
          }),
        ),
      )
        .login('admin', 'x')
        .then(
          () => null,
          (e: unknown) => e as ApiError,
        );
    expect((await answer('7'))?.retryAfter).toBe(7);
    expect((await answer('soon'))?.retryAfter).toBeNull();
    expect((await answer('Wed, 21 Oct 2026 07:28:00 GMT'))?.retryAfter).toBeNull();
  });

  it('applies with If-Match, the draft version, the operation id and the optional password and restart acknowledgement', async () => {
    const fetchMock = vi.fn().mockImplementation(async () => respond(200, { state: 'active' }));
    const api = createHttpConsoleApi(fetchMock);
    await api.apply(5, OP1);
    await api.apply(5, OP2, { password: 'pw', acknowledgeRestart: true });
    const [url, first] = fetchMock.mock.calls[0]!;
    expect(url).toBe('/api/console/apply');
    expect(first).toMatchObject({ method: 'POST' });
    expect(first.headers['If-Match']).toBe('"5"');
    expect(JSON.parse(first.body)).toEqual({ operation_id: OP1, draft_version: 5 });
    expect(JSON.parse(fetchMock.mock.calls[1]![1].body)).toEqual({
      operation_id: OP2,
      draft_version: 5,
      password: 'pw',
      acknowledge: 'restart_pending',
    });
  });

  it('rolls back with the applied seq in If-Match and the history id in the body', async () => {
    const fetchMock = vi.fn().mockImplementation(async () => respond(200, { state: 'active' }));
    await createHttpConsoleApi(fetchMock).rollback('1700000000001-aaaaaaaaaaaa', 9, OP3);
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe('/api/console/rollback');
    expect(init.headers['If-Match']).toBe('"9"');
    expect(JSON.parse(init.body)).toEqual({ operation_id: OP3, history_id: '1700000000001-aaaaaaaaaaaa' });
  });

  it('adopts the live file, reads operations and filters the activity list', async () => {
    const fetchMock = vi.fn().mockImplementation(async () => respond(200, { records: [] }));
    const api = createHttpConsoleApi(fetchMock);
    await api.adoptLive(4, OP4);
    await api.getApplyOperation('a/b');
    await api.getActivity();
    await api.getActivity({ kind: 'apply', state: 'rejected', before: 12 });
    const urls = fetchMock.mock.calls.map((c) => c[0]);
    expect(urls).toEqual([
      '/api/console/adopt-live',
      '/api/console/apply/a%2Fb',
      '/api/console/activity',
      '/api/console/activity?kind=apply&state=rejected&before=12',
    ]);
    expect(fetchMock.mock.calls[0]![1].headers['If-Match']).toBe('"4"');
    expect(JSON.parse(fetchMock.mock.calls[0]![1].body)).toEqual({ operation_id: OP4 });
  });

  it('builds the activity query without URLSearchParams.size, which older browsers lack', async () => {
    const size = Object.getOwnPropertyDescriptor(URLSearchParams.prototype, 'size');
    Object.defineProperty(URLSearchParams.prototype, 'size', { configurable: true, get: () => undefined });
    try {
      const fetchMock = vi.fn().mockImplementation(async () => respond(200, { records: [] }));
      await createHttpConsoleApi(fetchMock).getActivity({ kind: 'apply', state: 'rejected', before: 12 });
      expect(fetchMock.mock.calls[0]![0]).toBe('/api/console/activity?kind=apply&state=rejected&before=12');
    } finally {
      if (size) Object.defineProperty(URLSearchParams.prototype, 'size', size);
    }
  });

  it('reads live traffic for a window with a plain GET', async () => {
    const fetchMock = vi.fn().mockImplementation(async () => respond(200, { available: false, reason: 'warming_up' }));
    const answer = await createHttpConsoleApi(fetchMock).getTraffic('15m');
    expect(answer).toEqual({ available: false, reason: 'warming_up' });
    const [url, init] = fetchMock.mock.calls[0]!;
    expect(url).toBe('/api/runtime/traffic?window=15m');
    expect(init.method).toBe('GET');
    expect(init.headers['X-ZAAF-Console']).toBeUndefined();
  });

  it('reads the traffic history for all routes or one route with a plain GET', async () => {
    const fetchMock = vi.fn<typeof fetch>(async () => respond(200, { available: true, days: 35, now_ms: 1, hours: [], routes: [] }));
    const api = createHttpConsoleApi(fetchMock);
    await api.getTrafficHistory();
    await api.getTrafficHistory('orders & more');
    expect(fetchMock.mock.calls[0]![0]).toBe('/api/runtime/traffic/history');
    expect(fetchMock.mock.calls[0]![1]!.method).toBe('GET');
    expect(fetchMock.mock.calls[1]![0]).toBe('/api/runtime/traffic/history?route=orders%20%26%20more');
    expect(fetchMock.mock.calls[1]![1]!.headers).toEqual({});
  });

  it('does not treat a 403 re-auth answer as a lost session', () => {
    expect(endsSession(new ApiError(403, 'reauth_required', 'x', {}))).toBe(false);
    expect(endsSession(new ApiError(403, 'reauth_failed', 'x', {}))).toBe(false);
    expect(endsSession(new ApiError(401, 'unauthenticated', 'x', {}))).toBe(true);
  });

  describe('request deadlines', () => {
    beforeEach(() => vi.useFakeTimers());
    afterEach(() => vi.useRealTimers());

    /** A fetch that never answers, like a black-holed connection; it records the abort signal. */
    function hanging() {
      const signals: AbortSignal[] = [];
      const fetchMock = vi.fn((_url: RequestInfo | URL, init?: RequestInit) => {
        signals.push(init!.signal!);
        return new Promise<Response>(() => undefined);
      });
      return { fetchMock, signals };
    }

    it('gives up on a runtime poll after 10 s, so one hung request cannot stop polling', async () => {
      const { fetchMock, signals } = hanging();
      const outcome = createHttpConsoleApi(fetchMock).getRuntime().catch((e: unknown) => e);
      let settled = false;
      void outcome.then(() => (settled = true));
      await vi.advanceTimersByTimeAsync(RUNTIME_REQUEST_TIMEOUT_MS - 1);
      expect(settled).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      expect(await outcome).toBeInstanceOf(NoAnswer);
      expect(signals[0]!.aborted).toBe(true);
    });

    it('gives Apply and Rollback 60 s, then reports no answer (an unknown outcome)', async () => {
      const { fetchMock, signals } = hanging();
      const api = createHttpConsoleApi(fetchMock);
      const apply = api.apply(1, OP1).catch((e: unknown) => e);
      const rollback = api.rollback('1700000000001-aaaaaaaaaaaa', 3, OP2).catch((e: unknown) => e);
      let settled = false;
      void apply.then(() => (settled = true));
      await vi.advanceTimersByTimeAsync(APPLY_REQUEST_TIMEOUT_MS - 1);
      expect(settled).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      expect(await apply).toBeInstanceOf(NoAnswer);
      expect(await rollback).toBeInstanceOf(NoAnswer);
      expect(signals.every((signal) => signal.aborted)).toBe(true);
    });

    it('gives up on a traffic poll after 10 s, so one hung request cannot stop the 5 s polling', async () => {
      const { fetchMock, signals } = hanging();
      const outcome = createHttpConsoleApi(fetchMock).getTraffic('5m').catch((e: unknown) => e);
      let settled = false;
      void outcome.then(() => (settled = true));
      await vi.advanceTimersByTimeAsync(TRAFFIC_REQUEST_TIMEOUT_MS - 1);
      expect(settled).toBe(false);
      await vi.advanceTimersByTimeAsync(1);
      expect(await outcome).toBeInstanceOf(NoAnswer);
      expect(signals[0]!.aborted).toBe(true);
      expect(TRAFFIC_REQUEST_TIMEOUT_MS).toBe(10_000);
    });

    it('gives every other call a deadline too', async () => {
      const { fetchMock, signals } = hanging();
      const outcome = createHttpConsoleApi(fetchMock).getDraft().catch((e: unknown) => e);
      await vi.advanceTimersByTimeAsync(REQUEST_TIMEOUT_MS);
      expect(await outcome).toBeInstanceOf(NoAnswer);
      expect(signals[0]!.aborted).toBe(true);
    });

    it('clears the deadline once the answer is in', async () => {
      const api = createHttpConsoleApi(vi.fn().mockResolvedValue(respond(200, { version: 1 })));
      await api.getDraft();
      expect(vi.getTimerCount()).toBe(0);
    });
  });
});
