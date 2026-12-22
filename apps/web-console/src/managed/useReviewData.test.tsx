import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { fakeManagedApi, node, nodesResponse, SET_ID } from '../test/fakeManagedApi';
import { readReview, useReviewData } from './useReviewData';

describe('readReview', () => {
  it('reads the draft, the set, the policy, the current revision and the nodes in one burst', async () => {
    const api = fakeManagedApi({ listNodes: async () => nodesResponse([node('a', { canary: true }), node('b'), node('c', { canary: true })]) });
    const snapshot = await readReview(api, SET_ID, {});
    expect(snapshot.draft.version).toBe(3);
    expect(snapshot.set.generation).toBe(5);
    expect(snapshot.revision?.generation).toBe(5);
    expect(snapshot.policy.canary_soak_seconds).toBe(600);
    expect(snapshot.canary).toEqual({ kind: 'known', count: 2 });
    expect(api.getRevision).toHaveBeenCalledWith(SET_ID, 5, {});
  });

  it('reads no revision for a set that was never published', async () => {
    const api = fakeManagedApi({ getSet: async () => ({ id: SET_ID, name: 'payments', created_at: 't', generation: 0, draft_version: 1 }) });
    const snapshot = await readReview(api, SET_ID, {});
    expect(snapshot.revision).toBeNull();
    expect(api.getRevision).not.toHaveBeenCalled();
  });

  it('says it could not count the canary nodes when the list is longer than what was read', async () => {
    const first = nodesResponse([node('a', { canary: true })], { next_after: 'a' });
    const api = fakeManagedApi({ listNodes: async (_s, paging) => (paging?.after ? Promise.reject(new Error('page 2 failed')) : first) });
    await expect(readReview(api, SET_ID, {})).resolves.toMatchObject({ canary: { kind: 'unknown' } });
  });

  it('says it could not count when the pages do not agree with each other or the cursor does not advance', async () => {
    const summary = { ...nodesResponse().summary, registered: 2 };
    const first = nodesResponse([node('a', { canary: true })], { next_after: 'a', summary });
    // The second page repeats the cursor it was asked for: the list is not whole, so there is no count.
    const api = fakeManagedApi({ listNodes: async (_s, paging) => (paging?.after ? nodesResponse([node('b', { canary: true })], { next_after: 'a', summary }) : first) });
    await expect(readReview(api, SET_ID, {})).resolves.toMatchObject({ canary: { kind: 'unknown' } });
    expect(api.listNodes).toHaveBeenCalledTimes(2);
  });

  it('counts the canary nodes of a list read over several pages', async () => {
    const summary = { ...nodesResponse().summary, registered: 3 };
    const first = nodesResponse([node('a', { canary: true })], { next_after: 'a', summary });
    const second = nodesResponse([node('b', { canary: true }), node('c')], { next_after: null, summary });
    const api = fakeManagedApi({ listNodes: async (_s, paging) => (paging?.after ? second : first) });
    await expect(readReview(api, SET_ID, {})).resolves.toMatchObject({ canary: { kind: 'known', count: 2 } });
  });

  it('fails when the draft cannot be read (the review is of the draft)', async () => {
    const api = fakeManagedApi({ getDraft: async () => Promise.reject(new Error('nope')) });
    await expect(readReview(api, SET_ID, {})).rejects.toThrow('nope');
  });

  it('does not fail when only the node list cannot be read: the count is unknown', async () => {
    const api = fakeManagedApi({ listNodes: async () => Promise.reject(new Error('down')) });
    await expect(readReview(api, SET_ID, {})).resolves.toMatchObject({ canary: { kind: 'unknown' } });
  });
});

describe('useReviewData', () => {
  afterEach(() => vi.useRealTimers());

  it('reads once, never again on its own, and again on refresh', async () => {
    vi.useFakeTimers();
    const api = fakeManagedApi();
    const { result } = renderHook(() => useReviewData(api, SET_ID));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(result.current.data).not.toBeNull();
    expect(api.getDraft).toHaveBeenCalledTimes(1);
    // Days pass: nothing reads the draft again.
    await act(async () => {
      await vi.advanceTimersByTimeAsync(3 * 24 * 60 * 60_000);
    });
    expect(api.getDraft).toHaveBeenCalledTimes(1);
    expect(vi.getTimerCount()).toBe(0);
    await act(async () => {
      await result.current.refresh();
    });
    expect(api.getDraft).toHaveBeenCalledTimes(2);
  });
});
