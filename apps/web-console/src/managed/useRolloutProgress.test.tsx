import { act, renderHook } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../api/client';
import { fakeManagedApi, node, nodesResponse, rolloutDetail, rolloutSummary, SET_ID, SHA } from '../test/fakeManagedApi';
import { Aborted } from './ManagedApi';
import type { NodesResponse } from './types';
import { FLEET_POLL_MS } from './useSetFleet';
import { useRolloutProgress } from './useRolloutProgress';

const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

beforeEach(() => vi.useFakeTimers());
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

/** The nodes answer of a set whose every node runs `generation`, with the newest rollout on it. */
const at = (generation: number, over: Partial<NodesResponse> = {}, state: 'canary' | 'promoted' = 'canary') =>
  nodesResponse(
    [node('a', { canary: true, active: { epoch: 1, generation, content_sha256: SHA }, desired: { epoch: 1, generation, content_sha256: SHA } })],
    {
      desired: { set_id: SET_ID, epoch: 1, generation, content_sha256: SHA },
      rollout: { id: 'r1', state, mode: 'canary', target_generation: generation, baseline_generation: generation - 1 },
      summary: { registered: 1, connected: 1, converged: 1, nacked: 0, cohort: 1, generations: [{ epoch: 1, generation, nodes: 1 }] },
      ...over,
    },
  );
const newest = (target_generation: number, state: 'canary' | 'promoted' = 'canary') => ({
  items: [rolloutSummary({ target_generation, state })],
  next_before: null,
});
const detailOf = (generation: number) => ({
  rollout: rolloutDetail({ state: 'canary', target: { generation, content_sha256: SHA, kind: 'publish', rollback_of: null } }),
  etag: '"1"',
  serverNow: null,
});

describe('useRolloutProgress', () => {
  it('says nothing about the fleet while the answers are about an older generation', async () => {
    const api = fakeManagedApi({ listNodes: async () => at(5), listRollouts: async () => newest(5, 'promoted') });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    expect(result.current.data).not.toBeNull();
    expect(result.current.reported).toBe(false);
    expect(result.current.fleet).toBeNull();
  });

  it('does not accept the nodes of generation 6 with the rollout of generation 5, or the reverse', async () => {
    const half = fakeManagedApi({ listNodes: async () => at(6), listRollouts: async () => newest(5, 'promoted') });
    const a = renderHook(() => useRolloutProgress(half, { id: SET_ID }, 6));
    await tick(0);
    expect(a.result.current.data).not.toBeNull();
    expect(a.result.current.reported).toBe(false);
    expect(a.result.current.fleet).toBeNull();
    const other = fakeManagedApi({ listNodes: async () => at(5), listRollouts: async () => newest(6) });
    const b = renderHook(() => useRolloutProgress(other, { id: SET_ID }, 6));
    await tick(0);
    expect(b.result.current.data).not.toBeNull();
    expect(b.result.current.reported).toBe(false);
    expect(b.result.current.fleet).toBeNull();
  });

  it('reports the fleet once both the nodes and the rollout have caught up', async () => {
    const api = fakeManagedApi({ listNodes: async () => at(6), listRollouts: async () => newest(6), getRollout: async () => detailOf(6) });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    expect(result.current.reported).toBe(true);
    expect(result.current.superseded).toBe(false);
    expect(result.current.fleet).not.toBeNull();
  });

  it('is not reported when there is no rollout at all', async () => {
    const api = fakeManagedApi({ listNodes: async () => at(6), listRollouts: async () => ({ items: [], next_before: null }) });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    expect(result.current.data).not.toBeNull();
    expect(result.current.reported).toBe(false);
    expect(result.current.fleet).toBeNull();
  });

  it('answers for a newer generation than the target without ever turning green for the target', async () => {
    const api = fakeManagedApi({ listNodes: async () => at(7, {}, 'promoted'), listRollouts: async () => newest(7, 'promoted') });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    expect(result.current.reported).toBe(true);
    expect(result.current.superseded).toBe(true);
    // Every node is on generation 7 and the rollout is promoted: that says nothing good about generation 6.
    expect(result.current.fleet?.success).toBe(false);
    expect(result.current.fleet?.key).not.toBe('active');
  });

  it('is not reported when the nodes name a newer generation than the rollout (a mixed read)', async () => {
    const api = fakeManagedApi({ listNodes: async () => at(7), listRollouts: async () => newest(6, 'promoted') });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    expect(result.current.data).not.toBeNull();
    expect(result.current.reported).toBe(false);
    expect(result.current.fleet).toBeNull();
  });

  it('is not reported when the rollout is on a newer generation than the nodes (the reverse mixed read)', async () => {
    const api = fakeManagedApi({ listNodes: async () => at(6), listRollouts: async () => newest(7, 'promoted') });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    expect(result.current.data).not.toBeNull();
    expect(result.current.reported).toBe(false);
    expect(result.current.fleet).toBeNull();
  });

  it('is not reported when the rollout of the nodes answer is on another generation than its desired one', async () => {
    const odd = at(6, { rollout: { id: 'r1', state: 'canary', mode: 'canary', target_generation: 5, baseline_generation: 4 } });
    const api = fakeManagedApi({ listNodes: async () => odd, listRollouts: async () => newest(6, 'promoted') });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    expect(result.current.reported).toBe(false);
    expect(result.current.fleet).toBeNull();
  });

  it.each([
    ['no rollout of its own', null],
    ['a rollout that is not an object', 'r1'],
  ])('is not reported when the nodes answer carries %s', async (_name, own) => {
    const odd = at(6, { rollout: own as never });
    const api = fakeManagedApi({ listNodes: async () => odd, listRollouts: async () => newest(6), getRollout: async () => detailOf(6) });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    expect(result.current.data).not.toBeNull();
    expect(result.current.reported).toBe(false);
    expect(result.current.fleet).toBeNull();
  });

  it('is not reported when the detail of a canary is about another generation than the rollout', async () => {
    const api = fakeManagedApi({ listNodes: async () => at(6), listRollouts: async () => newest(6), getRollout: async () => detailOf(5) });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    expect(result.current.data).not.toBeNull();
    expect(result.current.reported).toBe(false);
    expect(result.current.fleet).toBeNull();
  });

  it.each([0, -1, 1.5, Number.NaN, Number.POSITIVE_INFINITY])('never reports for a target of %s', async (target) => {
    const api = fakeManagedApi({ listNodes: async () => at(6), listRollouts: async () => newest(6), getRollout: async () => detailOf(6) });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, target));
    await tick(0);
    expect(result.current.reported).toBe(false);
    expect(result.current.fleet).toBeNull();
  });

  it('does not report a list that is only one page of the nodes as an Active fleet', async () => {
    const api = fakeManagedApi({
      listNodes: async () => at(6, { next_after: 'a' }),
      listRollouts: async () => newest(6, 'promoted'),
    });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    expect(result.current.fleet?.success ?? false).toBe(false);
  });

  it('does not throw on an answer that is not shaped like one, and does not report it', async () => {
    const api = fakeManagedApi({
      listNodes: async () => ({ items: [], next_after: null }) as unknown as NodesResponse,
      listRollouts: async () => newest(6),
    });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    expect(result.current.reported).toBe(false);
    expect(result.current.fleet).toBeNull();
  });

  it('shows no progress for a first read that failed, and none for one that was cancelled, and says which', async () => {
    const failing = fakeManagedApi({
      listNodes: async () => {
        throw new ApiError(502, 'control_plane_unreachable', 'x', {});
      },
      listRollouts: async () => newest(6),
    });
    const a = renderHook(() => useRolloutProgress(failing, { id: SET_ID }, 6));
    await tick(0);
    expect(a.result.current.error).not.toBeNull();
    expect(a.result.current.reported).toBe(false);
    expect(a.result.current.fleet).toBeNull();
    const cancelled = fakeManagedApi({
      listNodes: async () => {
        throw new Aborted();
      },
      listRollouts: async () => newest(6),
    });
    const b = renderHook(() => useRolloutProgress(cancelled, { id: SET_ID }, 6));
    await tick(0);
    // A cancelled read is neither an answer nor a failure: nothing is shown, and it is still loading.
    expect(b.result.current.error).toBeNull();
    expect(b.result.current.loading).toBe(true);
    expect(b.result.current.reported).toBe(false);
    expect(b.result.current.fleet).toBeNull();
  });

  it('turns an Active fleet into Unknown as soon as a later read fails, and back when an answer comes', async () => {
    let fail: ApiError | null = null;
    const api = fakeManagedApi({
      listNodes: async () => {
        if (fail) throw fail;
        return at(6, {}, 'promoted');
      },
      listRollouts: async () => newest(6, 'promoted'),
    });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    expect(result.current.fleet?.key).toBe('active');
    expect(result.current.fleet?.success).toBe(true);
    fail = new ApiError(502, 'control_plane_unreachable', 'x', {});
    await tick(FLEET_POLL_MS);
    expect(result.current.error).not.toBeNull();
    // The data of the last good read is still there, but it is not a green badge any more.
    expect(result.current.data).not.toBeNull();
    expect(result.current.fleet?.success).toBe(false);
    expect(result.current.fleet?.key).toBe('unknown');
    await tick(FLEET_POLL_MS * 2);
    expect(result.current.stale).toBe(true);
    expect(result.current.fleet?.success).toBe(false);
    fail = null;
    await tick(FLEET_POLL_MS * 4);
    expect(result.current.fleet?.key).toBe('active');
  });

  it('keeps a state that is not a success when a later read fails (the reading is marked, not hidden)', async () => {
    let fail = false;
    const api = fakeManagedApi({
      listNodes: async () => {
        if (fail) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return at(6);
      },
      listRollouts: async () => newest(6),
      getRollout: async () => detailOf(6),
    });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6));
    await tick(0);
    const before = result.current.fleet?.key;
    expect(before).toBeDefined();
    expect(before).not.toBe('active');
    fail = true;
    await tick(FLEET_POLL_MS);
    expect(result.current.fleet?.key).toBe(before);
  });

  it('never shows the reading of the old target under a new one, in any render', async () => {
    let published = 5;
    const api = fakeManagedApi({
      listNodes: async () => at(published, {}, 'promoted'),
      listRollouts: async () => newest(published, 'promoted'),
    });
    const seen: { target: number; reported: boolean; fleetKey: string | undefined; data: number | undefined }[] = [];
    const { rerender } = renderHook(
      ({ target }) => {
        const progress = useRolloutProgress(api, { id: SET_ID }, target);
        seen.push({ target, reported: progress.reported, fleetKey: progress.fleet?.key, data: progress.data?.nodes.desired.generation });
        return progress;
      },
      { initialProps: { target: 5 } },
    );
    await tick(0);
    expect(seen[seen.length - 1]).toMatchObject({ target: 5, reported: true, fleetKey: 'active' });
    // Generation 6 is published: the nodes have not caught up yet.
    published = 5;
    seen.length = 0;
    rerender({ target: 6 });
    // The render of the new target never carries the old reading, whatever it says.
    expect(seen.every((s) => s.target !== 6 || (!s.reported && s.fleetKey === undefined && s.data === undefined))).toBe(true);
    await tick(0);
    expect(seen[seen.length - 1]).toMatchObject({ target: 6, reported: false, fleetKey: undefined });
    // And it is reported when the control plane has caught up.
    published = 6;
    await tick(FLEET_POLL_MS);
    expect(seen[seen.length - 1]).toMatchObject({ target: 6, reported: true });
  });

  it('reads nothing and says nothing while it is not enabled', async () => {
    const api = fakeManagedApi({ listNodes: async () => at(6), listRollouts: async () => newest(6) });
    const { result } = renderHook(() => useRolloutProgress(api, { id: SET_ID }, 6, false));
    await tick(FLEET_POLL_MS);
    expect(api.listNodes).not.toHaveBeenCalled();
    expect(result.current.reported).toBe(false);
    expect(result.current.fleet).toBeNull();
  });
});
