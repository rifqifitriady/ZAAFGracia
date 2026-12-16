import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, NoAnswer, TimedOut } from '../api/client';
import { createManagedHttpApi, POLL_HEADER, READ_TIMEOUT_MS } from './ManagedApi';
import * as fixtures from './testFixtures';

const json = (body: unknown, init: ResponseInit = {}, type = 'application/json') =>
  new Response(JSON.stringify(body), { status: 200, ...init, headers: { 'content-type': type, ...(init.headers as Record<string, string>) } });

function recorder(answer: (url: string, init: RequestInit) => Response | Promise<Response>) {
  const calls: { url: string; init: RequestInit }[] = [];
  const fetchImpl = (async (url: string, init: RequestInit) => {
    calls.push({ url, init });
    return answer(url, init);
  }) as unknown as typeof fetch;
  return { calls, api: createManagedHttpApi(fetchImpl) };
}

afterEach(() => vi.useRealTimers());

describe('createManagedHttpApi', () => {
  it('calls the allow-listed paths with same-origin credentials and no custom headers on a user call', async () => {
    const { api, calls } = recorder(() => json({ items: [], next_before: null }));
    await api.getSession();
    await api.getMe();
    await api.listSets();
    await api.getSet('a b');
    await api.listRevisions('S', { before: 9, limit: 50 });
    await api.getRevision('S', 3);
    await api.listRollouts('S');
    await api.getRollout('S', 'R');
    await api.getRollout('S', 'a b/c');
    await api.listRollouts('S', { before: 5, limit: 10 });
    await api.getPolicy('S');
    await api.listNodes('S', { after: 'n1', limit: 100 });
    await api.listAudit({ set_id: 'S', action: 'revision.publish', before: 7, limit: 50 });
    expect(calls.map((c) => c.url)).toEqual([
      '/api/auth/session',
      '/api/managed/me',
      '/api/managed/sets',
      '/api/managed/sets/a%20b',
      '/api/managed/sets/S/revisions?before=9&limit=50',
      '/api/managed/sets/S/revisions/3',
      '/api/managed/sets/S/rollouts',
      '/api/managed/sets/S/rollouts/R',
      '/api/managed/sets/S/rollouts/a%20b%2Fc',
      '/api/managed/sets/S/rollouts?before=5&limit=10',
      '/api/managed/sets/S/policy',
      '/api/managed/sets/S/nodes?after=n1&limit=100',
      '/api/managed/audit?set_id=S&action=revision.publish&before=7&limit=50',
    ]);
    for (const call of calls) {
      expect(call.init.credentials).toBe('same-origin');
      expect(call.init.method).toBe('GET');
      expect(call.init.headers).toEqual({});
    }
  });

  it('marks a background read with X-ZAAF-Poll: 1 on every read and never marks a user call', async () => {
    expect(POLL_HEADER).toBe('X-ZAAF-Poll');
    const { api, calls } = recorder(() => json({ items: [], next_before: null }));
    const poll = { poll: true };
    await api.getSession(poll);
    await api.getMe(poll);
    await api.listSets(poll);
    await api.getSet('S', poll);
    await api.listRevisions('S', { limit: 5 }, poll);
    await api.getRevision('S', 3, poll);
    await api.listRollouts('S', {}, poll);
    await api.getRollout('S', 'R', poll);
    await api.getPolicy('S', poll);
    await api.listNodes('S', {}, poll);
    await api.listAudit({ limit: 5 }, poll);
    expect(calls).toHaveLength(11);
    for (const call of calls) expect(call.init.headers).toEqual({ 'X-ZAAF-Poll': '1' });

    const user = recorder(() => json({}));
    await user.api.getMe({});
    await user.api.getMe({ poll: false });
    await user.api.getSession(undefined);
    for (const call of user.calls) expect(call.init.headers).toEqual({});
  });

  it('never marks a logout as a poll', async () => {
    const { api, calls } = recorder(() => json({ logout_url: null }));
    await api.logout('tok');
    expect(Object.keys(calls[0]!.init.headers as object)).not.toContain('X-ZAAF-Poll');
  });

  it('leaves out empty paging and filter values and encodes the rest', async () => {
    const { api, calls } = recorder(() => json({ items: [], next_before: null }));
    await api.listRevisions('S', { before: undefined, limit: undefined });
    await api.listAudit({ actor: '', action: 'a&b=c d', result: 'ok' });
    await api.listNodes('S', {});
    expect(calls.map((c) => c.url)).toEqual([
      '/api/managed/sets/S/revisions',
      '/api/managed/audit?action=a%26b%3Dc+d&result=ok',
      '/api/managed/sets/S/nodes',
    ]);
  });

  it('reads the ETag and the Date header of a rollout', async () => {
    const { api } = recorder(() => json({ id: 'R', version: 4 }, { headers: { etag: '"4"', date: 'Tue, 15 Dec 2026 10:00:00 GMT' } }));
    const read = await api.getRollout('S', 'R');
    expect(read.etag).toBe('"4"');
    expect(read.serverNow).toBe(Date.UTC(2026, 11, 15, 10, 0, 0));
    expect(read.rollout.id).toBe('R');
  });

  it('reports a missing ETag as null and an absent or unreadable Date as null', async () => {
    const none = recorder(() => json({ id: 'R' }));
    const missing = await none.api.getRollout('S', 'R');
    expect(missing.etag).toBeNull();
    expect(missing.serverNow).toBeNull();
    const bad = recorder(() => json({ id: 'R' }, { headers: { date: 'not a date' } }));
    expect((await bad.api.getRollout('S', 'R')).serverNow).toBeNull();
  });

  it('returns the real control plane shapes untouched', async () => {
    const answers: Record<string, unknown> = {
      '/api/managed/me': fixtures.me,
      '/api/managed/sets': { items: [fixtures.setSummary] },
      [`/api/managed/sets/${fixtures.SET_ID}`]: fixtures.setSummary,
      [`/api/managed/sets/${fixtures.SET_ID}/revisions`]: fixtures.revisionPage,
      [`/api/managed/sets/${fixtures.SET_ID}/revisions/12`]: fixtures.revision,
      [`/api/managed/sets/${fixtures.SET_ID}/rollouts`]: fixtures.rolloutPage,
      [`/api/managed/sets/${fixtures.SET_ID}/rollouts/${fixtures.ROLLOUT_ID}`]: fixtures.rolloutDetail,
      [`/api/managed/sets/${fixtures.SET_ID}/policy`]: fixtures.policy,
      [`/api/managed/sets/${fixtures.SET_ID}/nodes`]: fixtures.nodesResponse,
      '/api/managed/audit': fixtures.auditPage,
    };
    const { api } = recorder((url) => json(answers[url]));
    expect(await api.getMe()).toEqual(fixtures.me);
    expect(await api.listSets()).toEqual({ items: [fixtures.setSummary] });
    expect(await api.getSet(fixtures.SET_ID)).toEqual(fixtures.setSummary);
    expect(await api.listRevisions(fixtures.SET_ID)).toEqual(fixtures.revisionPage);
    expect(await api.getRevision(fixtures.SET_ID, 12)).toEqual(fixtures.revision);
    expect(await api.listRollouts(fixtures.SET_ID)).toEqual(fixtures.rolloutPage);
    expect((await api.getRollout(fixtures.SET_ID, fixtures.ROLLOUT_ID)).rollout).toEqual(fixtures.rolloutDetail);
    expect(await api.getPolicy(fixtures.SET_ID)).toEqual(fixtures.policy);
    expect(await api.listNodes(fixtures.SET_ID)).toEqual(fixtures.nodesResponse);
    expect(await api.listAudit()).toEqual(fixtures.auditPage);
  });

  it('logs out with the CSRF token and the console marker, and returns the logout URL', async () => {
    const { api, calls } = recorder(() => json({ logout_url: 'https://idp.example/logout?x=1' }));
    expect(await api.logout('tok')).toBe('https://idp.example/logout?x=1');
    expect(calls[0]!.url).toBe('/api/auth/logout');
    expect(calls[0]!.init.method).toBe('POST');
    expect(calls[0]!.init.credentials).toBe('same-origin');
    expect(calls[0]!.init.headers).toEqual({ 'X-ZAAF-Console': '1', 'X-CSRF-Token': 'tok' });
    const none = recorder(() => json({ logout_url: null }));
    expect(await none.api.logout('tok')).toBeNull();
    const odd = recorder(() => json({ logout_url: 42 }));
    expect(await odd.api.logout('tok')).toBeNull();
    const empty = recorder(() => json({}));
    expect(await empty.api.logout('tok')).toBeNull();
  });

  it('takes a 204 answer to a logout as no logout URL', async () => {
    const { api } = recorder(() => new Response(null, { status: 204 }));
    expect(await api.logout('tok')).toBeNull();
  });

  it('maps problem+json to ApiError with the code, status and body', async () => {
    const { api } = recorder(() =>
      json({ code: 'forbidden', required_role: 'admin', request_id: 'r1' }, { status: 403 }, 'application/problem+json'),
    );
    await expect(api.getPolicy('S')).rejects.toMatchObject({ status: 403, code: 'forbidden', body: { required_role: 'admin', request_id: 'r1' } });
  });

  it('keeps Retry-After seconds on the error and ignores any other form', async () => {
    const wait = recorder(() => json({ code: 'idp_unavailable' }, { status: 503, headers: { 'retry-after': '5' } }, 'application/problem+json'));
    await expect(wait.api.getMe()).rejects.toMatchObject({ status: 503, code: 'idp_unavailable', retryAfter: 5 });
    const date = recorder(() => json({ code: 'console_busy' }, { status: 429, headers: { 'retry-after': 'Wed, 21 Oct 2026 07:28:00 GMT' } }, 'application/problem+json'));
    await expect(date.api.getMe()).rejects.toMatchObject({ code: 'console_busy', retryAfter: null });
    const none = recorder(() => json({ code: 'console_busy' }, { status: 429 }, 'application/problem+json'));
    await expect(none.api.getMe()).rejects.toMatchObject({ retryAfter: null });
  });

  it('falls back to http_error when the code is missing, empty or not a string', async () => {
    for (const body of [{}, { code: '' }, { code: 5 }, { code: null }, []]) {
      const { api } = recorder(() => json(body, { status: 500 }, 'application/problem+json'));
      await expect(api.getMe()).rejects.toMatchObject({ status: 500, code: 'http_error' });
    }
    const nul = recorder(() => json(null, { status: 502 }, 'application/problem+json'));
    const error = (await nul.api.getMe().catch((e: unknown) => e)) as ApiError;
    expect(error).toMatchObject({ status: 502, code: 'http_error' });
    expect(error.body).toEqual({});
  });

  it('uses its own sentence when a problem has no code and never the local console text', async () => {
    const { api } = recorder(() => json({}, { status: 500 }, 'application/problem+json'));
    const error = (await api.getMe().catch((e: unknown) => e)) as ApiError;
    expect(error).toMatchObject({ status: 500, code: 'http_error' });
    expect(error.message).toBe('The console server answered with HTTP 500.');
    expect(error.message).not.toMatch(/local/i);
  });

  it('reads the media type without regard to case', async () => {
    const { api } = recorder(() => new Response('{"code":"forbidden"}', { status: 403, headers: { 'content-type': 'Application/Problem+JSON; charset=utf-8' } }));
    await expect(api.getMe()).rejects.toMatchObject({ status: 403, code: 'forbidden' });
  });

  it('maps a non-JSON 5xx to http_error and any other non-JSON answer to BackendUnavailable', async () => {
    const down = recorder(() => new Response('<html>bad gateway</html>', { status: 502, headers: { 'content-type': 'text/html' } }));
    await expect(down.api.getMe()).rejects.toMatchObject({ status: 502, code: 'http_error' });
    const page = recorder(() => new Response('<html></html>', { status: 200, headers: { 'content-type': 'text/html' } }));
    await expect(page.api.getMe()).rejects.toMatchObject({ name: 'BackendUnavailable' });
    const missing = recorder(() => new Response('nope', { status: 404, headers: { 'content-type': 'text/plain' } }));
    await expect(missing.api.getMe()).rejects.toMatchObject({ name: 'BackendUnavailable' });
  });

  it('reports a failed fetch and a broken body as no answer', async () => {
    const refused = createManagedHttpApi((() => Promise.reject(new TypeError('refused'))) as unknown as typeof fetch);
    await expect(refused.getMe()).rejects.toBeInstanceOf(NoAnswer);
    const broken = recorder(() => new Response('{"a":', { status: 200, headers: { 'content-type': 'application/json' } }));
    await expect(broken.api.getMe()).rejects.toBeInstanceOf(NoAnswer);
  });

  it('gives up after the read deadline of 10 seconds and aborts the fetch', async () => {
    expect(READ_TIMEOUT_MS).toBe(10_000);
    vi.useFakeTimers();
    let signal: AbortSignal | undefined;
    const { api } = recorder((_url, init) => {
      signal = init.signal as AbortSignal;
      return new Promise<Response>(() => undefined);
    });
    const pending = api.getMe();
    const assertion = expect(pending).rejects.toBeInstanceOf(TimedOut);
    await vi.advanceTimersByTimeAsync(READ_TIMEOUT_MS - 1);
    expect(signal?.aborted).toBe(false);
    await vi.advanceTimersByTimeAsync(2);
    await assertion;
    expect(signal?.aborted).toBe(true);
  });

  it('leaves no timer behind after an answer', async () => {
    vi.useFakeTimers();
    const { api } = recorder(() => json({}));
    await api.getMe();
    expect(vi.getTimerCount()).toBe(0);
  });

  it('keeps a 401 an ApiError so the guard can end the session', async () => {
    const { api } = recorder(() => json({ code: 'session_expired' }, { status: 401 }, 'application/problem+json'));
    const error = await api.getMe().catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect((error as ApiError).status).toBe(401);
  });
});
