import { act, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/client';
import { FLEET_POLL_MS } from '../../managed/useSetFleet';
import { fakeManagedApi, node, nodesResponse, rolloutSummary, SET_ID, SHA, setSummary } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

const timers = ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] as const;
beforeEach(() => vi.useFakeTimers({ toFake: [...timers] }));
afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});
const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

/** The text of the polite announcement region(s) of the page, not the notices inside the table or the banners. */
const announced = () =>
  screen
    .getAllByRole('status')
    .filter((el) => el.classList.contains('visually-hidden'))
    .map((el) => el.textContent)
    .join('|');

describe('Deployment sets: polling', () => {
  it('announces a state change once and never the start or a poll that brings the same state', async () => {
    let connected = true;
    const api = fakeManagedApi({
      listSets: async () => ({ items: [setSummary()] }),
      listNodes: async () => nodesResponse([node('a'), node('b', { connected })]),
    });
    renderManaged('/', api);
    await tick(0);
    const row = screen.getByRole('link', { name: 'payments' }).closest('tr')!;
    expect(within(row).getByText('Active')).toBeInTheDocument();
    expect(announced()).toBe('');
    await tick(FLEET_POLL_MS);
    await tick(FLEET_POLL_MS);
    expect(announced()).toBe('');
    connected = false;
    await tick(FLEET_POLL_MS);
    expect(within(row).getByText('Stale')).toBeInTheDocument();
    expect(announced()).toBe('payments: Stale');
    await tick(FLEET_POLL_MS);
    await tick(FLEET_POLL_MS);
    expect(announced()).toBe('payments: Stale');
  });

  it('marks every poll with the poll flag and the first load of a row without it', async () => {
    const api = fakeManagedApi({ listSets: async () => ({ items: [setSummary()] }) });
    renderManaged('/', api);
    await tick(0);
    const flag = (call: unknown[]) => (call[call.length - 1] as { poll?: boolean } | undefined)?.poll === true;
    expect(api.listNodes.mock.calls.map(flag)).toEqual([false]);
    await tick(FLEET_POLL_MS);
    expect(api.listNodes.mock.calls.map(flag)).toEqual([false, true]);
    expect(api.listRollouts.mock.calls.map(flag)).toEqual([false, true]);
    // The set list is polled too (the root made the first read; the page reads it once more, then ticks).
    expect(api.listSets.mock.calls.slice(-1).map(flag)).toEqual([true]);
  });

  it('keeps a row\'s last state, marked as of a time, with the stale banner, when two polls fail', async () => {
    let fail = false;
    const api = fakeManagedApi({
      listSets: async () => ({ items: [setSummary()] }),
      listNodes: async () => {
        if (fail) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return nodesResponse();
      },
    });
    renderManaged('/', api);
    await tick(0);
    fail = true;
    await tick(FLEET_POLL_MS);
    await tick(FLEET_POLL_MS * 2);
    expect(screen.getAllByText('Status may be out of date. Retrying…').length).toBeGreaterThan(0);
    const row = screen.getByRole('link', { name: 'payments' }).closest('tr')!;
    expect(within(row).getByText(/^Active · as of /)).toBeInTheDocument();
  });

  it('restarts a row\'s reading when the set list brings a newer generation', async () => {
    let generation = 5;
    const api = fakeManagedApi({
      listSets: async () => ({ items: [setSummary({ generation })] }),
      listNodes: async () => nodesResponse([node('a'), node('b')], { desired: { set_id: SET_ID, epoch: 1, generation, content_sha256: SHA } }),
      listRollouts: async () => ({ items: [rolloutSummary({ target_generation: generation })], next_before: null }),
    });
    renderManaged('/', api);
    await tick(0);
    const row = screen.getByRole('link', { name: 'payments' }).closest('tr')!;
    expect(within(row).getByText('Active')).toBeInTheDocument();
    generation = 6;
    // One interval later the list says 6, and the row reads again at once instead of waiting for its own tick.
    await tick(FLEET_POLL_MS);
    await tick(0);
    expect(within(row).queryByText('Status unavailable')).toBeNull();
    expect(within(row).getByText('Pending')).toBeInTheDocument();
    expect(within(row).getByText('6')).toBeInTheDocument();
  });

  it('shows "Updated just now" and then counts the seconds, as plain text', async () => {
    renderManaged('/', fakeManagedApi({ listSets: async () => ({ items: [setSummary()] }) }));
    await tick(0);
    expect(screen.getByText('Updated just now')).toBeInTheDocument();
    await tick(7000);
    expect(screen.getByText(/^Updated \d+ s ago$/).closest('[role="status"]')).toBeNull();
  });
});

describe('Set overview: polling', () => {
  it('restarts the fleet reading when the set summary brings a newer generation, so the badge is not stuck on Unknown', async () => {
    let generation = 5;
    const api = fakeManagedApi({
      getSet: async () => setSummary({ generation }),
      listNodes: async () => nodesResponse([node('a'), node('b')], { desired: { set_id: SET_ID, epoch: 1, generation, content_sha256: SHA } }),
      listRollouts: async () => ({ items: [rolloutSummary({ target_generation: generation })], next_before: null }),
    });
    renderManaged('/sets/payments/', api);
    await tick(0);
    expect(screen.getByText('Active on 2 of 2 nodes (reported by the nodes).')).toBeInTheDocument();
    expect(announced()).toBe('');
    generation = 6;
    await tick(FLEET_POLL_MS);
    await tick(0);
    expect(screen.queryByText('Status unavailable')).toBeNull();
    expect(screen.getByText('Waiting for nodes.')).toBeInTheDocument();
    // The change from Active to Pending is announced once.
    expect(announced()).toBe('Pending');
    await tick(FLEET_POLL_MS * 3);
    expect(announced()).toBe('Pending');
  });

  it('puts the poll flag on the set summary and fleet reads of a tick, and none on the first load', async () => {
    const api = fakeManagedApi({});
    renderManaged('/sets/payments/', api);
    await tick(0);
    const flag = (call: unknown[]) => (call[call.length - 1] as { poll?: boolean } | undefined)?.poll === true;
    expect(api.getSet.mock.calls.map(flag)).toEqual([false]);
    expect(api.listNodes.mock.calls.map(flag)).toEqual([false]);
    await tick(FLEET_POLL_MS);
    expect(api.getSet.mock.calls.map(flag)).toEqual([false, true]);
    expect(api.listNodes.mock.calls.map(flag)).toEqual([false, true]);
  });

  it('reads the set by its id, resolved from the name in the address', async () => {
    const api = fakeManagedApi({});
    renderManaged('/sets/payments/', api);
    await tick(0);
    expect(api.listNodes.mock.calls[0]![0]).toBe(SET_ID);
    expect(api.listRollouts.mock.calls[0]![0]).toBe(SET_ID);
    expect(api.getSet.mock.calls[0]![0]).toBe(SET_ID);
  });

  it('renders no raw server text: a hostile rollout state and node counts show as cleaned text', async () => {
    const api = fakeManagedApi({
      listRollouts: async () => ({ items: [rolloutSummary({ state: 'prom‮oted' as never, mode: '<b>x</b>' as never })], next_before: null }),
    });
    const { container } = renderManaged('/sets/payments/', api);
    await tick(0);
    expect(container.querySelector('b')).toBeNull();
    expect(container.textContent).not.toContain('‮');
  });
});
