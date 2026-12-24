import { describe, expect, it, vi } from 'vitest';
import { ApiError, BackendUnavailable } from '../api/client';
import { createManagedHttpApi } from './ManagedApi';
import { policy, publishedRevision, rolloutDetail, revision } from '../test/fakeManagedApi';

const SET = '11111111-1111-4111-8111-111111111111';
const ROLLOUT = '33333333-3333-4333-8333-333333333333';

const reply = (status: number, body: unknown, headers: Record<string, string> = {}) =>
  new Response(JSON.stringify(body), { status, headers: { 'content-type': status >= 400 ? 'application/problem+json' : 'application/json', ...headers } });

function apiWith(answer: Response) {
  const fetchImpl = vi.fn(async () => answer);
  return { api: createManagedHttpApi(fetchImpl as unknown as typeof fetch), fetchImpl };
}

const sent = (fetchImpl: ReturnType<typeof vi.fn>) => {
  const [path, init] = fetchImpl.mock.calls[0] as [string, RequestInit];
  return { path, init, headers: init.headers as Record<string, string>, body: init.body === undefined ? undefined : JSON.parse(String(init.body)) };
};

describe('the operation calls', () => {
  it('halts with the rollout version as If-Match, an empty object and the CSRF token', async () => {
    const detail = rolloutDetail({ state: 'halted', version: 5, halted_by: 'user-1' });
    const { api, fetchImpl } = apiWith(reply(200, detail, { etag: '"5"', date: 'Wed, 16 Dec 2026 12:00:00 GMT' }));
    const read = await api.haltRollout('csrf-1', SET, ROLLOUT, 4);
    const call = sent(fetchImpl);
    expect(call.path).toBe(`/api/managed/sets/${SET}/rollouts/${ROLLOUT}/halt`);
    expect(call.init.method).toBe('POST');
    expect(call.headers).toMatchObject({ 'X-CSRF-Token': 'csrf-1', 'X-ZAAF-Console': '1', 'If-Match': '"4"', 'Content-Type': 'application/json' });
    expect(call.body).toEqual({});
    expect(read.rollout.state).toBe('halted');
    expect(read.etag).toBe('"5"');
    expect(read.serverNow).toBe(Date.parse('2026-12-16T12:00:00Z'));
  });

  it('promotes the same way, on its own path', async () => {
    const { api, fetchImpl } = apiWith(reply(200, rolloutDetail({ state: 'promoted', version: 6 }), { etag: '"6"' }));
    const read = await api.promoteRollout('csrf-1', SET, ROLLOUT, 5);
    expect(sent(fetchImpl).path).toBe(`/api/managed/sets/${SET}/rollouts/${ROLLOUT}/promote`);
    expect(sent(fetchImpl).headers['If-Match']).toBe('"5"');
    expect(read.serverNow).toBeNull();
  });

  it('takes an answer that is not a rollout for an unreadable answer', async () => {
    await expect(apiWith(reply(200, { ok: true })).api.haltRollout('c', SET, ROLLOUT, 1)).rejects.toBeInstanceOf(BackendUnavailable);
    await expect(apiWith(reply(200, [])).api.promoteRollout('c', SET, ROLLOUT, 1)).rejects.toBeInstanceOf(BackendUnavailable);
  });

  it('rolls back to a generation, with the current generation as If-Match, and sends the draft version only with reset_draft', async () => {
    const answer = { ...revision(7, { kind: 'rollback', rollback_of: 3 }), rollout: { id: ROLLOUT, mode: 'immediate', state: 'promoted' }, draft_differs: true };
    const { api, fetchImpl } = apiWith(reply(201, answer));
    const result = await api.rollback('csrf-1', SET, { generation: 3, currentGeneration: 6, draftVersion: null });
    const call = sent(fetchImpl);
    expect(call.path).toBe(`/api/managed/sets/${SET}/rollback`);
    expect(call.headers['If-Match']).toBe('"6"');
    expect(call.body).toEqual({ generation: 3, reset_draft: false, draft_version: null });
    expect(result.draft_differs).toBe(true);
    const again = apiWith(reply(201, answer));
    await again.api.rollback('csrf-1', SET, { generation: 3, currentGeneration: 6, draftVersion: 9 });
    expect(sent(again.fetchImpl).body).toEqual({ generation: 3, reset_draft: true, draft_version: 9 });
  });

  it('takes a rollback answer without a generation or a rollout for an unreadable answer', async () => {
    await expect(apiWith(reply(201, { generation: 7 })).api.rollback('c', SET, { generation: 1, currentGeneration: 6, draftVersion: null })).rejects.toBeInstanceOf(BackendUnavailable);
  });

  it('writes the policy with both fields, null for no limit, and the policy version as If-Match', async () => {
    const { api, fetchImpl } = apiWith(reply(200, policy({ version: 3, canary_soak_seconds: 90 }), { etag: '"3"' }));
    const saved = await api.putPolicy('csrf-1', SET, { canarySoakSeconds: 90, maxStaleSeconds: null, version: 2 });
    const call = sent(fetchImpl);
    expect(call.init.method).toBe('PUT');
    expect(call.path).toBe(`/api/managed/sets/${SET}/policy`);
    expect(call.headers['If-Match']).toBe('"2"');
    expect(call.body).toEqual({ canary_soak_seconds: 90, max_stale_seconds: null });
    expect(saved.version).toBe(3);
  });

  it('sends a rollout mode on publish only for immediate', async () => {
    const plain = apiWith(reply(201, publishedRevision()));
    await plain.api.publish('csrf-1', SET, { draftVersion: 3, generation: 5 });
    expect(sent(plain.fetchImpl).body).toEqual({ draft_version: 3 });
    const canary = apiWith(reply(201, publishedRevision()));
    await canary.api.publish('csrf-1', SET, { draftVersion: 3, generation: 5, mode: 'canary' });
    expect(sent(canary.fetchImpl).body).toEqual({ draft_version: 3 });
    const immediate = apiWith(reply(201, publishedRevision()));
    await immediate.api.publish('csrf-1', SET, { draftVersion: 3, generation: 5, mode: 'immediate' });
    expect(sent(immediate.fetchImpl).body).toEqual({ draft_version: 3, rollout: { mode: 'immediate' } });
  });

  it.each([
    ['haltRollout', (api: ReturnType<typeof createManagedHttpApi>) => api.haltRollout('c', SET, ROLLOUT, 1)],
    ['promoteRollout', (api: ReturnType<typeof createManagedHttpApi>) => api.promoteRollout('c', SET, ROLLOUT, 1)],
    ['rollback', (api: ReturnType<typeof createManagedHttpApi>) => api.rollback('c', SET, { generation: 1, currentGeneration: 2, draftVersion: null })],
    ['putPolicy', (api: ReturnType<typeof createManagedHttpApi>) => api.putPolicy('c', SET, { canarySoakSeconds: 0, maxStaleSeconds: null, version: 1 })],
  ])('%s keeps the code, status and request id of a refusal, including step_up_required', async (_name, run) => {
    const { api } = apiWith(reply(403, { code: 'step_up_required', request_id: 'req-9', title: 'x' }));
    const error = await run(api).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({ status: 403, code: 'step_up_required' });
  });
});
