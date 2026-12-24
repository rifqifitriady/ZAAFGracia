import { act, fireEvent, screen, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/client';
import { FLEET_POLL_MS } from '../../managed/useSetFleet';
import { fakeManagedApi, meWith, node, nodesResponse, OTHER_SET_ID, rolloutSummary, SET_ID, SHA, setSummary } from '../../test/fakeManagedApi';
import { noticeStatuses } from '../../test/notices';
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
      listNodes: async () => nodesResponse([node('a'), node('b')], { desired: { set_id: SET_ID, epoch: 1, generation, content_sha256: SHA }, rollout: { id: 'r1', state: 'promoted', mode: 'canary', target_generation: generation, baseline_generation: generation - 1 } }),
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

  it('keeps the rows of a search-hidden set: clearing the search reads nothing again and keeps their data', async () => {
    const api = fakeManagedApi({});
    renderManaged('/', api);
    await tick(0);
    const reads = api.listNodes.mock.calls.length;
    expect(reads).toBe(2);
    const box = screen.getByRole('searchbox', { name: 'Search deployment sets' });
    fireEvent.change(box, { target: { value: 'sea' } });
    expect(screen.queryByRole('link', { name: 'payments' })).toBeNull();
    fireEvent.change(box, { target: { value: '' } });
    await tick(0);
    expect(api.listNodes.mock.calls.length).toBe(reads);
    const row = screen.getByRole('link', { name: 'payments' }).closest('tr')!;
    expect(within(row).getByText('Active')).toBeInTheDocument();
    expect(within(row).queryByText('Loading…')).toBeNull();
  });

  it('does not announce the state change of a row that a search hides, and not later either', async () => {
    let connected = true;
    const api = fakeManagedApi({
      listNodes: async (id) => nodesResponse([node('a'), node('b', { connected: id === SET_ID ? connected : true })]),
    });
    renderManaged('/', api);
    await tick(0);
    const box = screen.getByRole('searchbox', { name: 'Search deployment sets' });
    fireEvent.change(box, { target: { value: 'sea' } });
    connected = false;
    await tick(FLEET_POLL_MS);
    // payments (hidden) went Stale: nothing is said about it, while it is hidden or when it is shown again.
    expect(announced()).toBe('');
    fireEvent.change(box, { target: { value: '' } });
    await tick(0);
    expect(within(screen.getByRole('link', { name: 'payments' }).closest('tr')!).getByText('Stale')).toBeInTheDocument();
    expect(announced()).toBe('');
    // A change of a row that is shown is still spoken.
    connected = true;
    await tick(FLEET_POLL_MS);
    expect(announced()).toBe('payments: Active');
  });

  it('keeps a row as old as its last answer when a new generation clears its data, not as old as its mount', async () => {
    let generation = 5;
    const api = fakeManagedApi({
      listSets: async () => ({ items: [setSummary({ generation })] }),
      listNodes: async () => {
        if (generation === 6) return new Promise<never>(() => undefined);
        return nodesResponse([node('a'), node('b')]);
      },
    });
    renderManaged('/', api);
    await tick(0);
    // An hour of polls: the row was mounted long ago, and has answered a moment ago.
    await tick(3_600_000);
    generation = 6;
    await tick(FLEET_POLL_MS);
    await tick(0);
    expect(within(screen.getByRole('link', { name: 'payments' }).closest('tr')!).getByText('Loading…')).toBeInTheDocument();
    expect(screen.getByText(/^Updated (just now|\d{1,2} s ago)$/)).toBeInTheDocument();
  });

  it('says how old the oldest row is, so a row still waiting in the queue is not hidden behind a fresh list', async () => {
    const api = fakeManagedApi({
      listNodes: async (id) => (id === SET_ID ? nodesResponse() : new Promise<never>(() => undefined)),
    });
    renderManaged('/', api);
    await tick(0);
    expect(screen.getByText('Updated just now')).toBeInTheDocument();
    await tick(30_000);
    // The set list and the first row are fresh, the second row has not answered in 30 s.
    expect(screen.getByText('Updated 30 s ago')).toBeInTheDocument();
    expect(screen.queryByText('Updated just now')).toBeNull();
  });

  it('marks a stale set list "as of" a time, as the spec asks, and not only with the banner', async () => {
    let lists = 0;
    const api = fakeManagedApi({
      listSets: async () => {
        lists += 1;
        if (lists > 2) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return { items: [setSummary()] };
      },
    });
    renderManaged('/', api);
    await tick(0);
    expect(screen.queryByText(/^The list of deployment sets is as of /)).toBeNull();
    await tick(FLEET_POLL_MS);
    await tick(FLEET_POLL_MS * 2);
    const line = screen.getByText(/^The list of deployment sets is as of /);
    expect(line).toBeInTheDocument();
    // The time is a <time> with the machine value and the UTC form as its title (spec section 16).
    const time = line.querySelector('time')!;
    expect(time.getAttribute('dateTime')).toMatch(/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{3}Z$/);
    expect(time.getAttribute('title')).toBe(`${time.getAttribute('dateTime')!.slice(0, 10)} ${time.getAttribute('dateTime')!.slice(11, 19)} UTC`);
  });

  it('clears the stale mark of a row that goes away, so the banner does not stay up for it', async () => {
    let failing = false;
    let gone = false;
    const api = fakeManagedApi({
      listSets: async () => ({ items: [gone ? setSummary({ id: OTHER_SET_ID, name: 'search' }) : setSummary()] }),
      getMe: async () => meWith('viewer'),
      listNodes: async (id) => {
        if (failing && id === SET_ID) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return nodesResponse([], { desired: { set_id: id, epoch: 1, generation: 0, content_sha256: null } });
      },
    });
    renderManaged('/', api);
    await tick(0);
    failing = true;
    await tick(FLEET_POLL_MS);
    await tick(FLEET_POLL_MS * 2);
    expect(noticeStatuses().some((el) => el.textContent?.includes('Status may be out of date'))).toBe(true);
    failing = false;
    gone = true;
    await tick(FLEET_POLL_MS);
    expect(screen.queryByRole('link', { name: 'payments' })).toBeNull();
    expect(noticeStatuses().some((el) => el.textContent?.includes('Status may be out of date'))).toBe(false);
  });

  it('cuts a long set name in the announcement at 100 characters', async () => {
    const name = `${'a'.repeat(150)}`;
    let connected = true;
    const api = fakeManagedApi({
      listSets: async () => ({ items: [setSummary({ name })] }),
      listNodes: async () => nodesResponse([node('a'), node('b', { connected })]),
    });
    renderManaged('/', api);
    await tick(0);
    connected = false;
    await tick(FLEET_POLL_MS);
    expect(announced()).toBe(`${'a'.repeat(100)}: Stale`);
  });

  it('gives the cells that have no value a word for a screen reader', async () => {
    const api = fakeManagedApi({ listNodes: async () => Promise.reject(new ApiError(502, 'control_plane_unreachable', 'x', {})) });
    renderManaged('/', api);
    await tick(0);
    const row = screen.getByRole('link', { name: 'payments' }).closest('tr')!;
    expect(within(row).getAllByText('Unknown')).toHaveLength(2);
    expect(within(row).getAllByText('—').every((dash) => dash.getAttribute('aria-hidden') === 'true')).toBe(true);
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
      listNodes: async () => nodesResponse([node('a'), node('b')], { desired: { set_id: SET_ID, epoch: 1, generation, content_sha256: SHA }, rollout: { id: 'r1', state: 'promoted', mode: 'canary', target_generation: generation, baseline_generation: generation - 1 } }),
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
    // The restart is a background read: every call of it carries the poll mark.
    const flag = (call: unknown[]) => (call[call.length - 1] as { poll?: boolean } | undefined)?.poll === true;
    expect(flag(api.listNodes.mock.calls.at(-1)!)).toBe(true);
    expect(flag(api.listRollouts.mock.calls.at(-1)!)).toBe(true);
    expect(announced()).toBe('Pending');
    await tick(FLEET_POLL_MS * 3);
    expect(announced()).toBe('Pending');
  });

  it('puts the poll flag on the set summary and fleet reads of a tick, and none on the first load', async () => {
    const api = fakeManagedApi({});
    renderManaged('/sets/payments/', api);
    await tick(0);
    const flag = (call: unknown[]) => (call[call.length - 1] as { poll?: boolean } | undefined)?.poll === true;
    // The first read of the set is the draft boundary's, the second the page's own.
    expect(api.getSet.mock.calls.map(flag)).toEqual([false, false]);
    expect(api.listNodes.mock.calls.map(flag)).toEqual([false]);
    await tick(FLEET_POLL_MS);
    expect(api.getSet.mock.calls.map(flag)).toEqual([false, false, true]);
    expect(api.listNodes.mock.calls.map(flag)).toEqual([false, true]);
  });

  it('shows how old the fleet reading is, as plain text', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({}));
    await tick(0);
    expect(screen.getByText('Updated just now')).toBeInTheDocument();
    await tick(4000);
    await tick(3000);
    expect(screen.getByText(/^Updated [67] s ago$/)).toBeInTheDocument();
  });

  it('bounds the length of a rollout state and mode from the server', async () => {
    const api = fakeManagedApi({
      listRollouts: async () => ({ items: [rolloutSummary({ state: 'x'.repeat(200) as never, mode: 'y'.repeat(200) as never })], next_before: null }),
    });
    const { container } = renderManaged('/sets/payments/', api);
    await tick(0);
    expect(container.textContent).not.toContain('x'.repeat(33));
    expect(container.textContent).not.toContain('y'.repeat(33));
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
