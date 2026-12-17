import { act, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/client';
import { fakeManagedApi, nodesResponse, revision, SET_ID } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

const timers = ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] as const;
beforeEach(() => vi.useFakeTimers({ toFake: [...timers] }));
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});
const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
const flag = (call: unknown[]) => (call[call.length - 1] as { poll?: boolean } | undefined)?.poll === true;
const unreachable = () => new ApiError(502, 'control_plane_unreachable', 'x', {});

describe('Revisions: the retry of a failed read is a background read', () => {
  it('retries what decides the Current mark with the poll mark on every call, and marks the revision once it answers', async () => {
    let failing = true;
    const api = fakeManagedApi({
      getSet: async () => {
        if (failing) throw unreachable();
        return { id: SET_ID, name: 'payments', created_at: '2026-12-01T09:00:00Z', generation: 5, draft_version: 3 };
      },
      listNodes: async () => nodesResponse([], { desired: { set_id: SET_ID, epoch: 1, generation: 5, content_sha256: revision(5).content_sha256 } }),
    });
    renderManaged('/sets/payments/configuration/revisions', api);
    await tick(0);
    expect(screen.getByRole('table')).toBeInTheDocument();
    expect(screen.queryByText('(Current)', { exact: false })).toBeNull();
    failing = false;
    await tick(60_000);
    expect(api.getSet.mock.calls.map(flag)).toEqual([false, true]);
    expect(api.listNodes.mock.calls.map(flag)).toEqual([false, true]);
    expect(screen.getAllByText('(Current)', { exact: false })).toHaveLength(1);
    // The list itself is read on open and on demand only.
    expect(api.listRevisions).toHaveBeenCalledTimes(1);
  });
});

describe('Revisions: a nodes read that failed is read again', () => {
  it('reads the desired revision again when the set was read but the nodes were not, and then marks the current revision', async () => {
    let failing = true;
    const api = fakeManagedApi({
      listNodes: async () => {
        if (failing) throw unreachable();
        return nodesResponse([], { desired: { set_id: SET_ID, epoch: 1, generation: 5, content_sha256: revision(5).content_sha256 } });
      },
    });
    renderManaged('/sets/payments/configuration/revisions', api);
    await tick(0);
    expect(screen.queryByText('(Current)', { exact: false })).toBeNull();
    failing = false;
    await tick(60_000);
    expect(api.listNodes.mock.calls.map(flag)).toEqual([false, true]);
    expect(screen.getAllByText('(Current)', { exact: false })).toHaveLength(1);
  });
});

describe('Revision viewer: the retry of a failed read is a background read', () => {
  it('marks every call of the retry as a poll, and every call of the first read as the user\'s own', async () => {
    let failing = true;
    const api = fakeManagedApi({
      getRevision: async (_id, generation) => {
        if (failing) throw unreachable();
        return { ...revision(generation), document: { spec: { routes: [{ id: 'r1' }] } } };
      },
    });
    renderManaged('/sets/payments/configuration/revisions/4', api);
    await tick(0);
    expect(screen.getByRole('alert')).toHaveTextContent('The control plane is not reachable.');
    failing = false;
    await tick(60_000);
    expect(screen.getByText('Routes: 1')).toBeInTheDocument();
    const calls = [...api.getRevision.mock.calls, ...api.getSet.mock.calls, ...api.listNodes.mock.calls];
    const marked = calls.filter(flag);
    // First read: getRevision 4, getSet, listNodes (unmarked). Retry: the same three plus the current revision (marked).
    expect(calls.length - marked.length).toBe(3);
    expect(marked).toHaveLength(4);
    expect(api.getRevision.mock.calls.filter(flag).map((c) => c[1])).toEqual([4, 5]);
    // Reading stops once the revision answered: nothing more a minute later.
    await tick(120_000);
    expect(api.getRevision.mock.calls.length).toBe(3);
  });

  it('does not keep asking for a revision that does not exist, and reads again only when the user asks', async () => {
    const api = fakeManagedApi({ getRevision: async () => Promise.reject(new ApiError(404, 'revision_not_found', 'x', {})) });
    renderManaged('/sets/payments/configuration/revisions/99', api);
    await tick(0);
    expect(screen.getByRole('alert')).toHaveTextContent('That revision does not exist.');
    await tick(600_000);
    expect(api.getRevision).toHaveBeenCalledTimes(1);
    expect(api.getSet).toHaveBeenCalledTimes(1);
  });
});
