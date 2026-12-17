import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { fakeManagedApi, node, nodesResponse, rolloutDetail, rolloutSummary, SET_ID, SHA } from '../test/fakeManagedApi';
import { deriveFleetState } from './fleet';
import { guardManaged } from './guard';
import { createLimiter } from './limiter';
import { createManagedHttpApi, POLL_HEADER } from './ManagedApi';
import type { FleetNode } from './types';
import { FLEET_POLL_MS, loadFleet, MAX_NODE_PAGES, NODES_PAGE, useSetFleet } from './useSetFleet';

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

const many = (from: number, to: number): FleetNode[] => Array.from({ length: to - from }, (_, i) => node(`n${String(from + i).padStart(4, '0')}`));

/** A node list of `total` nodes served `size` at a time, the way `?after=&limit=` pages it. */
const paged = (total: number, size: number) => {
  const all = many(0, total);
  return async (_id: string, paging: { after?: string; limit?: number } = {}) => {
    const start = paging.after ? all.findIndex((n) => n.node_id === paging.after) + 1 : 0;
    const items = all.slice(start, start + size);
    const more = start + size < total;
    return nodesResponse(items, {
      next_after: more ? items[items.length - 1]!.node_id : null,
      summary: { ...nodesResponse(all).summary },
    });
  };
};

const derive = (snapshot: Awaited<ReturnType<typeof loadFleet>>) =>
  deriveFleetState({ generation: 5, rollout: snapshot.rollout, nodes: snapshot.nodes, now: 0, gateSince: undefined });

describe('loadFleet', () => {
  it('reads every page of nodes and hands the whole list to the fleet state', async () => {
    const api = fakeManagedApi({ listNodes: paged(1200, NODES_PAGE) });
    const snapshot = await loadFleet(api, SET_ID);
    expect(snapshot.nodes.items).toHaveLength(1200);
    expect(snapshot.nodes.next_after).toBeNull();
    expect(api.listNodes).toHaveBeenCalledTimes(3);
    expect(api.listNodes.mock.calls[1]![1]).toEqual({ after: 'n0499', limit: NODES_PAGE });
    expect(derive(snapshot).key).toBe('active');
  });

  it('stops at the page bound with the first page, and the state is Unknown, never Active', async () => {
    const api = fakeManagedApi({ listNodes: paged((MAX_NODE_PAGES + 3) * NODES_PAGE, NODES_PAGE) });
    const snapshot = await loadFleet(api, SET_ID);
    expect(api.listNodes).toHaveBeenCalledTimes(MAX_NODE_PAGES);
    expect(snapshot.nodes.next_after).not.toBeNull();
    expect(derive(snapshot).key).toBe('unknown');
  });

  it('shows Unknown when a later page names another desired revision', async () => {
    const base = paged(30, 10);
    const api = fakeManagedApi({
      listNodes: async (id, paging) => {
        const page = await base(id, paging);
        return paging?.after ? { ...page, desired: { ...page.desired, generation: 6 } } : page;
      },
    });
    const snapshot = await loadFleet(api, SET_ID);
    expect(snapshot.nodes.next_after).not.toBeNull();
    expect(derive(snapshot).key).toBe('unknown');
  });

  it('shows Unknown when a later page repeats a node', async () => {
    const base = paged(30, 10);
    // The second page answers with the first page's nodes again, and a cursor that moves on.
    const api = fakeManagedApi({
      listNodes: async (id, paging) => (paging?.after ? { ...(await base(id, {})), next_after: 'n0019' } : base(id, paging)),
    });
    const snapshot = await loadFleet(api, SET_ID);
    expect(api.listNodes).toHaveBeenCalledTimes(2);
    expect(snapshot.nodes.next_after).not.toBeNull();
    expect(derive(snapshot).key).toBe('unknown');
  });

  it('shows Unknown when the cursor does not move', async () => {
    const base = paged(30, 10);
    const api = fakeManagedApi({ listNodes: async (id, paging) => ({ ...(await base(id, paging)), next_after: 'n0009' }) });
    const snapshot = await loadFleet(api, SET_ID);
    expect(derive(snapshot).key).toBe('unknown');
  });

  it('fails the whole read when a page fails, so the view keeps its old data and is marked stale', async () => {
    const base = paged(30, 10);
    const api = fakeManagedApi({
      listNodes: async (id, paging) => {
        if (paging?.after) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return base(id, paging);
      },
    });
    await expect(loadFleet(api, SET_ID)).rejects.toMatchObject({ code: 'control_plane_unreachable' });
  });

  it('reads the rollout detail only for a canary', async () => {
    const plain = fakeManagedApi({});
    await loadFleet(plain, SET_ID);
    expect(plain.getRollout).not.toHaveBeenCalled();
    const canary = fakeManagedApi({ listRollouts: async () => ({ items: [rolloutSummary({ state: 'canary' })], next_before: null }) });
    const snapshot = await loadFleet(canary, SET_ID);
    expect(canary.getRollout).toHaveBeenCalledTimes(1);
    expect(snapshot.detail).not.toBeNull();
  });

  it('passes the read options to every call it makes, the detail and the later pages included', async () => {
    const api = fakeManagedApi({ listNodes: paged(30, 10), listRollouts: async () => ({ items: [rolloutSummary({ state: 'canary' })], next_before: null }) });
    await loadFleet(api, SET_ID, { poll: true });
    const options = [...api.listNodes.mock.calls.map((c) => c[2]), ...api.listRollouts.mock.calls.map((c) => c[2]), ...api.getRollout.mock.calls.map((c) => c[2])];
    expect(options).toHaveLength(3 + 1 + 1);
    expect(options.every((o) => o?.poll === true)).toBe(true);
    const own = fakeManagedApi({});
    await loadFleet(own, SET_ID);
    expect([...own.listNodes.mock.calls, ...own.listRollouts.mock.calls].every((c) => c[c.length - 1]?.poll !== true)).toBe(true);
  });

  it('keeps every call it makes under the limiter, not only one task per row', async () => {
    let running = 0;
    let peak = 0;
    const slow = async <T,>(value: T) => {
      running += 1;
      peak = Math.max(peak, running);
      await new Promise((r) => setTimeout(r, 3));
      running -= 1;
      return value;
    };
    const base = paged(30, 10);
    const api = fakeManagedApi({
      listNodes: async (id, paging) => slow(await base(id, paging)),
      listRollouts: async () => slow({ items: [rolloutSummary({ state: 'canary' })], next_before: null }),
      getRollout: async () => slow({ rollout: rolloutDetail({ state: 'canary' }), etag: null, serverNow: null }),
    });
    const limiter = createLimiter(2);
    await Promise.all(Array.from({ length: 4 }, () => loadFleet(api, SET_ID, {}, limiter)));
    expect(peak).toBe(2);
    peak = 0;
    await Promise.all(Array.from({ length: 4 }, () => loadFleet(api, SET_ID)));
    expect(peak).toBeGreaterThan(2);
  });
});

const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

describe('useSetFleet', () => {
  beforeEach(() => vi.useFakeTimers());

  it('marks the first load and refresh() as the user\'s own and every tick as a poll, on every call', async () => {
    const api = fakeManagedApi({ listRollouts: async () => ({ items: [rolloutSummary({ state: 'canary' })], next_before: null }) });
    const { result } = renderHook(() => useSetFleet(api, { id: SET_ID, generation: 5 }));
    await tick(0);
    const polled = (calls: unknown[][], from: number) => calls.slice(from).map((c) => (c[c.length - 1] as { poll?: boolean } | undefined)?.poll === true);
    const all = () => [...api.listNodes.mock.calls, ...api.listRollouts.mock.calls, ...api.getRollout.mock.calls];
    expect(all()).toHaveLength(3);
    expect(polled(all(), 0)).toEqual([false, false, false]);
    await tick(FLEET_POLL_MS);
    expect(all()).toHaveLength(6);
    expect(polled(api.listNodes.mock.calls, 1)).toEqual([true]);
    expect(polled(api.listRollouts.mock.calls, 1)).toEqual([true]);
    expect(polled(api.getRollout.mock.calls, 1)).toEqual([true]);
    await act(async () => void (await result.current.refresh()));
    expect(polled(api.listNodes.mock.calls, 2)).toEqual([false]);
    expect(polled(api.getRollout.mock.calls, 2)).toEqual([false]);
  });

  it('puts X-ZAAF-Poll on the requests of a tick and never on the first load, a refresh or a call of the user', async () => {
    const requests: { url: string; poll: boolean }[] = [];
    const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { 'content-type': 'application/json' } });
    const fetchImpl = (async (url: string, init: { headers?: Record<string, string> }) => {
      requests.push({ url, poll: init.headers?.[POLL_HEADER] === '1' });
      if (url.includes('/nodes')) return json(nodesResponse());
      if (url.includes('/rollouts/')) return json(rolloutDetail({ state: 'canary' }));
      if (url.includes('/rollouts')) return json({ items: [rolloutSummary({ state: 'canary' })], next_before: null });
      throw new Error(`unexpected ${url}`);
    }) as unknown as typeof fetch;
    const api = guardManaged(createManagedHttpApi(fetchImpl), { onSessionEnded: () => undefined, onForbidden: () => undefined });
    const { result } = renderHook(() => useSetFleet(api, { id: SET_ID, generation: 5 }));
    await tick(0);
    expect(requests.map((r) => r.poll)).toEqual([false, false, false]);
    requests.length = 0;
    await tick(FLEET_POLL_MS);
    expect(requests).toHaveLength(3);
    expect(requests.every((r) => r.poll)).toBe(true);
    requests.length = 0;
    await act(async () => void (await result.current.refresh()));
    expect(requests.some((r) => r.poll)).toBe(false);
    expect(requests.length).toBeGreaterThan(0);
  });

  it('restarts the reading at once when the set\'s generation changes, so the badge does not stay Unknown after a newer publish', async () => {
    let published = 5;
    const sha = SHA;
    const api = fakeManagedApi({
      listNodes: async () => nodesResponse([node('a'), node('b')], { desired: { set_id: SET_ID, epoch: 1, generation: published, content_sha256: sha } }),
      listRollouts: async () => ({ items: [rolloutSummary({ state: 'promoted', target_generation: published })], next_before: null }),
    });
    const { result, rerender } = renderHook(({ generation }) => useSetFleet(api, { id: SET_ID, generation }), { initialProps: { generation: 5 } });
    await tick(0);
    expect(result.current.fleet?.key).toBe('active');
    // A newer revision is published; the set's summary now says generation 6, while the old reading still says 5.
    published = 6;
    rerender({ generation: 6 });
    expect(result.current.fleet).toBeNull();
    await tick(0);
    expect(api.listNodes).toHaveBeenCalledTimes(2);
    // The nodes are still on generation 5: Pending, a real answer, not the Unknown of a mixed reading.
    expect(result.current.fleet?.key).toBe('pending');
  });

  it('keeps the last data and marks it stale after two missed polls, and a 503 from the identity provider is retried', async () => {
    let fail: ApiError | null = null;
    const api = fakeManagedApi({
      listNodes: async () => {
        if (fail) throw fail;
        return nodesResponse();
      },
    });
    const { result } = renderHook(() => useSetFleet(api, { id: SET_ID, generation: 5 }));
    await tick(0);
    expect(result.current.fleet?.key).toBe('active');
    fail = new ApiError(503, 'idp_unavailable', 'x', {});
    await tick(FLEET_POLL_MS);
    await tick(FLEET_POLL_MS * 2);
    expect(result.current.stale).toBe(true);
    expect(result.current.fleet?.key).toBe('active');
    fail = null;
    await tick(FLEET_POLL_MS * 4);
    expect(result.current).toMatchObject({ stale: false, failures: 0 });
  });

  it('stops polling after a 401', async () => {
    let status = 200;
    const api = fakeManagedApi({
      listNodes: async () => {
        if (status === 401) throw new ApiError(401, 'session_expired', 'x', {});
        return nodesResponse();
      },
    });
    const { result } = renderHook(() => useSetFleet(api, { id: SET_ID, generation: 5 }));
    await tick(0);
    status = 401;
    await tick(FLEET_POLL_MS);
    expect(result.current.ended).toBe(true);
    const calls = api.listNodes.mock.calls.length;
    await tick(FLEET_POLL_MS * 10);
    expect(api.listNodes.mock.calls.length).toBe(calls);
  });
});
