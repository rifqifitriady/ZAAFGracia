import { act, fireEvent, screen } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/client';
import { fakeManagedApi, nodesResponse, revision, rolloutSummary, SET_ID, setSummary } from '../../test/fakeManagedApi';
import { FLEET_POLL_MS } from '../../managed/useSetFleet';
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
    // The first read of the set is the draft boundary's, which must succeed for the page to open at all.
    let reads = 0;
    const api = fakeManagedApi({
      getSet: async () => {
        if ((reads += 1) > 1 && failing) throw unreachable();
        return { id: SET_ID, name: 'payments', created_at: '2026-12-01T09:00:00Z', generation: 5, draft_version: 3 };
      },
      listNodes: async () => nodesResponse([], { desired: { set_id: SET_ID, epoch: 1, generation: 5, content_sha256: revision(5).content_sha256 } }),
    });
    renderManaged('/sets/payments/configuration/revisions', api);
    await tick(0);
    expect(screen.getByRole('table')).toBeInTheDocument();
    expect(screen.queryByText('(Current)', { exact: false })).toBeNull();
    failing = false;
    // A failed read is retried after twice the interval.
    await tick(FLEET_POLL_MS * 2);
    expect(api.getSet.mock.calls.map(flag)).toEqual([false, false, true]);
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
    await tick(FLEET_POLL_MS);
    expect(api.listNodes.mock.calls.map(flag)).toEqual([false, true]);
    expect(screen.getAllByText('(Current)', { exact: false })).toHaveLength(1);
  });
});

describe('Revisions: what is current is read again, and the age of the list is shown', () => {
  it('drops the Current mark when a newer revision is published, and when the read of it fails', async () => {
    let generation = 5;
    let failing = false;
    const api = fakeManagedApi({
      getSet: async () => {
        if (failing) throw unreachable();
        return setSummary({ generation });
      },
      listNodes: async () => nodesResponse([], { desired: { set_id: SET_ID, epoch: 1, generation, content_sha256: revision(generation).content_sha256 } }),
    });
    renderManaged('/sets/payments/configuration/revisions', api);
    await tick(0);
    expect(screen.getAllByText('(Current)', { exact: false })).toHaveLength(1);
    // Someone publishes generation 6: the list on screen does not have it, so no row is the current one.
    generation = 6;
    await tick(FLEET_POLL_MS);
    expect(screen.queryByText('(Current)', { exact: false })).toBeNull();
    // Back to a state in which the list is right, then the read fails: the mark goes (fail closed).
    generation = 5;
    await tick(FLEET_POLL_MS);
    expect(screen.getAllByText('(Current)', { exact: false })).toHaveLength(1);
    failing = true;
    await tick(FLEET_POLL_MS);
    expect(screen.queryByText('(Current)', { exact: false })).toBeNull();
    // The first read of the set is the draft boundary's, the second the page's own; every one after them is a tick.
    expect(api.getSet.mock.calls.slice(2).every(flag)).toBe(true);
  });

  it('says how old the list is', async () => {
    renderManaged('/sets/payments/configuration/revisions', fakeManagedApi());
    await tick(0);
    expect(screen.getByText('Updated just now')).toBeInTheDocument();
    await tick(30_000);
    expect(screen.getByText('Updated 30 s ago')).toBeInTheDocument();
  });
});

describe('Rollouts list: the age of what it shows', () => {
  it('says how old the list is, and the Refresh button reads it again', async () => {
    const api = fakeManagedApi({ listRollouts: async () => ({ items: [rolloutSummary({ state: 'canary' })], next_before: null }) });
    renderManaged('/sets/payments/configuration/rollouts', api);
    await tick(0);
    await tick(30_000);
    expect(screen.getByText('Updated 30 s ago')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await tick(0);
    expect(api.listRollouts).toHaveBeenCalledTimes(2);
    expect(screen.getByText('Updated just now')).toBeInTheDocument();
  });
});

describe('Revision viewer: the retry of a failed read is a background read', () => {
  it('marks every call after the first load as a poll, and reads the revision itself no more once it answered', async () => {
    let failing = true;
    // The first read of a revision is the draft boundary's, which must succeed for the page to open at all.
    let first = true;
    const api = fakeManagedApi({
      getRevision: async (_id, generation) => {
        const boundary = first;
        first = false;
        if (failing && !boundary) throw unreachable();
        return { ...revision(generation), document: { spec: { routes: [{ id: 'r1' }] } } };
      },
    });
    renderManaged('/sets/payments/configuration/revisions/4', api);
    await tick(0);
    expect(screen.getByRole('alert')).toHaveTextContent('The control plane is not reachable.');
    failing = false;
    await tick(60_000);
    expect(screen.getByText('Routes: 1')).toBeInTheDocument();
    // Only the first call of each read is the user's own: everything after it is a background read.
    // The first read of the set is the draft boundary's, the second the page's own.
    expect(api.getSet.mock.calls.slice(2).every(flag)).toBe(true);
    expect(api.listNodes.mock.calls.slice(1).every(flag)).toBe(true);
    const ofRevision = (generation: number) => api.getRevision.mock.calls.filter((c) => c[1] === generation);
    expect(flag(ofRevision(4)[0]!)).toBe(false);
    expect(ofRevision(4).slice(1).every(flag)).toBe(true);
    expect(ofRevision(5).length).toBeGreaterThan(0);
    // Reading the revision stops once it answered; what decides "current" goes on every 10 s.
    const revisionReads = api.getRevision.mock.calls.length;
    const setReads = api.getSet.mock.calls.length;
    await tick(FLEET_POLL_MS * 3);
    expect(api.getRevision.mock.calls.length).toBe(revisionReads);
    expect(api.getSet.mock.calls.length).toBe(setReads + 3);
  });

  it('says a revision is current only while the set says so, and fails closed when the read of it fails', async () => {
    let generation = 5;
    let failing = false;
    const api = fakeManagedApi({
      getSet: async () => {
        if (failing) throw unreachable();
        return setSummary({ generation });
      },
      listNodes: async () => nodesResponse([], { desired: { set_id: SET_ID, epoch: 1, generation, content_sha256: revision(generation).content_sha256 } }),
    });
    renderManaged('/sets/payments/configuration/revisions/5', api);
    await tick(0);
    expect(screen.getByText('This is the current revision.')).toBeInTheDocument();
    expect(screen.getByText('Updated just now')).toBeInTheDocument();
    generation = 6;
    await tick(FLEET_POLL_MS);
    await tick(0);
    expect(screen.queryByText('This is the current revision.')).toBeNull();
    // It now reads the newer revision to compare with.
    expect(api.getRevision.mock.calls.map((c) => c[1])).toContain(6);
    generation = 5;
    await tick(FLEET_POLL_MS);
    expect(screen.getByText('This is the current revision.')).toBeInTheDocument();
    failing = true;
    await tick(FLEET_POLL_MS);
    expect(screen.queryByText('This is the current revision.')).toBeNull();
  });

  it('does not keep asking for a revision that does not exist, and reads again only when the user asks', async () => {
    const api = fakeManagedApi({ getRevision: async (_i, g) => (g === 99 ? Promise.reject(new ApiError(404, 'revision_not_found', 'x', {})) : { ...revision(g), document: { version: 1 } }) });
    renderManaged('/sets/payments/configuration/revisions/99', api);
    await tick(0);
    expect(screen.getByRole('alert')).toHaveTextContent('That revision does not exist.');
    await tick(600_000);
    // Nothing more is asked about it, nor about the set it would be compared with.
    expect(api.getRevision.mock.calls.filter((c) => c[1] === 99)).toHaveLength(1);
    // The draft boundary's read of the set, and the page's own.
    expect(api.getSet).toHaveBeenCalledTimes(2);
  });
});
