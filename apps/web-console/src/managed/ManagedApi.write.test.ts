import { afterEach, describe, expect, it, vi } from 'vitest';
import { ApiError, BackendUnavailable, TimedOut } from '../api/client';
import { createManagedHttpApi, READ_TIMEOUT_MS, WRITE_TIMEOUT_MS } from './ManagedApi';

const json = (body: unknown, init: ResponseInit = {}) =>
  new Response(JSON.stringify(body), { status: 200, ...init, headers: { 'content-type': 'application/json', ...(init.headers as Record<string, string>) } });

function recorder(answer: (url: string, init: RequestInit) => Response | Promise<Response>) {
  const calls: { url: string; init: RequestInit }[] = [];
  const fetchImpl = (async (url: string, init: RequestInit) => {
    calls.push({ url, init });
    return answer(url, init);
  }) as unknown as typeof fetch;
  return { calls, api: createManagedHttpApi(fetchImpl) };
}

const SAVED = { version: 4, content_sha256: 'ab'.repeat(32), updated_by: 'ed', updated_at: '2026-12-21T10:00:00Z' };
const REVISION = {
  set_id: 's',
  generation: 6,
  content_sha256: 'ab'.repeat(32),
  draft_version: 4,
  published_by: 'pub',
  published_at: '2026-12-21T10:01:00Z',
  kind: 'publish',
  rollback_of: null,
  max_stale_seconds: null,
  rollout: { id: 'r1', mode: 'canary', state: 'canary', cohort_size: 2, soak_seconds: 600 },
};

afterEach(() => vi.useRealTimers());

describe('the write calls', () => {
  it('reads the draft like any other read, with the poll mark only when asked', async () => {
    const { api, calls } = recorder(() => json({ set_id: 's', version: 0, document: null, content_sha256: null, updated_by: null, updated_at: '2026-12-21T10:00:00Z', validation: null }));
    await api.getDraft('a b');
    await api.getDraft('S', { poll: true });
    expect(calls.map((c) => c.url)).toEqual(['/api/managed/sets/a%20b/draft', '/api/managed/sets/S/draft']);
    expect(calls[0]!.init.method).toBe('GET');
    expect(calls[0]!.init.headers).toEqual({});
    expect(calls[1]!.init.headers).toEqual({ 'X-ZAAF-Poll': '1' });
  });

  it('saves the draft with PUT, the document in a one-key body, and the version in If-Match', async () => {
    const { api, calls } = recorder(() => json(SAVED));
    const saved = await api.putDraft('csrf-1', 'S', { version: 1 }, 3);
    expect(saved).toEqual(SAVED);
    const [call] = calls;
    expect(call!.url).toBe('/api/managed/sets/S/draft');
    expect(call!.init.method).toBe('PUT');
    expect(call!.init.credentials).toBe('same-origin');
    expect(call!.init.headers).toEqual({ 'X-ZAAF-Console': '1', 'X-CSRF-Token': 'csrf-1', 'Content-Type': 'application/json', 'If-Match': '"3"' });
    expect(JSON.parse(call!.init.body as string)).toEqual({ document: { version: 1 } });
  });

  it('validates with POST and an empty JSON body, because the console server refuses a POST that is not JSON; the version is sent only when given', async () => {
    const answer = { draft_version: 4, content_sha256: 'ab'.repeat(32), valid: true, validation_scope: 'static', errors: [], checked_at: '2026-12-21T10:00:00Z' };
    const { api, calls } = recorder(() => json(answer));
    expect(await api.validateDraft('csrf-1', 'S')).toEqual(answer);
    await api.validateDraft('csrf-1', 'S', 4);
    expect(calls[0]!.url).toBe('/api/managed/sets/S/draft/validate');
    expect(calls[0]!.init.method).toBe('POST');
    expect(calls[0]!.init.body).toBe('{}');
    expect(calls[0]!.init.headers).toEqual({ 'X-ZAAF-Console': '1', 'X-CSRF-Token': 'csrf-1', 'Content-Type': 'application/json' });
    expect(calls[1]!.init.headers).toEqual({ 'X-ZAAF-Console': '1', 'X-CSRF-Token': 'csrf-1', 'Content-Type': 'application/json', 'If-Match': '"4"' });
  });

  it('sends every write as JSON with a body: the console server answers 415 to a POST or PUT that is not', async () => {
    const { api, calls } = recorder((url) => (url.endsWith('/publish') ? json(REVISION, { status: 201 }) : url.endsWith('/sets') ? json({ id: 'x', name: 'n', created_at: 't', generation: 0, draft_version: 0 }, { status: 201 }) : url.endsWith('/validate') ? json({ draft_version: 1, content_sha256: 'ab'.repeat(32), valid: true, validation_scope: 'static', errors: [], checked_at: 't' }) : json(SAVED)));
    await api.putDraft('c', 'S', {}, 1);
    await api.validateDraft('c', 'S');
    await api.publish('c', 'S', { draftVersion: 1, generation: 1 });
    await api.createSet('c', 'n');
    expect(calls).toHaveLength(4);
    for (const call of calls) {
      expect(['POST', 'PUT']).toContain(call.init.method);
      expect((call.init.headers as Record<string, string>)['Content-Type']).toBe('application/json');
      expect(typeof call.init.body).toBe('string');
      expect(() => JSON.parse(call.init.body as string)).not.toThrow();
    }
  });

  it('never retries a write: a failed attempt is made exactly once', async () => {
    for (const answer of [() => Promise.reject(new TypeError('network')), () => new Response('{"code":"control_plane_unreachable"}', { status: 502, headers: { 'content-type': 'application/json' } })]) {
      const { api, calls } = recorder(answer);
      await expect(api.putDraft('c', 'S', {}, 1)).rejects.toBeDefined();
      await expect(api.validateDraft('c', 'S')).rejects.toBeDefined();
      await expect(api.publish('c', 'S', { draftVersion: 1, generation: 1 })).rejects.toBeDefined();
      await expect(api.createSet('c', 'n')).rejects.toBeDefined();
      expect(calls).toHaveLength(4);
    }
  });

  it('publishes with the draft version in the body and the generation in If-Match, and never sends a rollout key', async () => {
    const { api, calls } = recorder(() => json(REVISION, { status: 201, headers: { etag: '"6"' } }));
    const published = await api.publish('csrf-1', 'S', { draftVersion: 4, generation: 5 });
    expect(published.generation).toBe(6);
    expect(published.rollout).toMatchObject({ id: 'r1', mode: 'canary' });
    const [call] = calls;
    expect(call!.url).toBe('/api/managed/sets/S/publish');
    expect(call!.init.method).toBe('POST');
    expect(call!.init.headers).toEqual({ 'X-ZAAF-Console': '1', 'X-CSRF-Token': 'csrf-1', 'Content-Type': 'application/json', 'If-Match': '"5"' });
    expect(JSON.parse(call!.init.body as string)).toEqual({ draft_version: 4 });
  });

  it('creates a deployment set with POST /sets', async () => {
    const { api, calls } = recorder(() => json({ id: 'x', name: 'edge-eu', created_at: '2026-12-21T10:00:00Z', generation: 0, draft_version: 0 }, { status: 201 }));
    expect((await api.createSet('csrf-1', 'edge-eu')).name).toBe('edge-eu');
    expect(calls[0]!.url).toBe('/api/managed/sets');
    expect(calls[0]!.init.method).toBe('POST');
    expect(JSON.parse(calls[0]!.init.body as string)).toEqual({ name: 'edge-eu' });
  });

  it('never marks a write as a background call', async () => {
    const { api, calls } = recorder(() => json(SAVED));
    await api.putDraft('c', 'S', {}, 0);
    expect(Object.keys(calls[0]!.init.headers as object)).not.toContain('X-ZAAF-Poll');
  });

  it('turns an error answer into an ApiError that keeps the code and the body', async () => {
    const { api } = recorder(() => json({ code: 'version_conflict', request_id: 'r-9' }, { status: 412 }));
    await expect(api.putDraft('c', 'S', {}, 1)).rejects.toMatchObject({ status: 412, code: 'version_conflict', body: { request_id: 'r-9' } });
    await expect(api.putDraft('c', 'S', {}, 1)).rejects.toBeInstanceOf(ApiError);
  });

  it('treats a 2xx answer that is not the shape it should be as an unreadable answer, not as success', async () => {
    const { api } = recorder(() => json({ ok: true }, { status: 201 }));
    await expect(api.publish('c', 'S', { draftVersion: 1, generation: 1 })).rejects.toBeInstanceOf(BackendUnavailable);
    await expect(api.putDraft('c', 'S', {}, 1)).rejects.toBeInstanceOf(BackendUnavailable);
    await expect(api.validateDraft('c', 'S')).rejects.toBeInstanceOf(BackendUnavailable);
    await expect(api.createSet('c', 'x')).rejects.toBeInstanceOf(BackendUnavailable);
  });

  it('gives a write 20 s and a read 10 s', async () => {
    vi.useFakeTimers();
    expect(READ_TIMEOUT_MS).toBe(10_000);
    expect(WRITE_TIMEOUT_MS).toBe(20_000);
    const { api } = recorder(() => new Promise<Response>(() => undefined));
    const write = api.putDraft('c', 'S', {}, 1).catch((error: unknown) => error);
    const read = api.getDraft('S').catch((error: unknown) => error);
    await vi.advanceTimersByTimeAsync(10_000);
    expect(await read).toBeInstanceOf(TimedOut);
    let settled = false;
    void write.then(() => (settled = true));
    await vi.advanceTimersByTimeAsync(9_999);
    expect(settled).toBe(false);
    await vi.advanceTimersByTimeAsync(1);
    expect(await write).toBeInstanceOf(TimedOut);
  });
});
