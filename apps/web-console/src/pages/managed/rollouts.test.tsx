import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/client';
import { fakeManagedApi, node, nodesResponse, rolloutDetail, rolloutSummary, SET_ID, setSummary, SHA } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';
import type { RolloutDetail } from '../../managed/types';
import { FLEET_POLL_MS } from '../../managed/useSetFleet';
import { isSettled, progressSteps } from './RolloutDetailPage';

const ID = '33333333-3333-4333-8333-333333333333';
const PATH = `/sets/payments/configuration/rollouts/${ID}`;
const read = (over: Partial<RolloutDetail>) => async () => ({ rollout: rolloutDetail(over), etag: '"4"', serverNow: Date.parse('2026-12-16T12:00:00Z') });
/** The open rollout is read every 5 s (spec D14); not taken from the code under test. */
const ROLLOUT_POLL_MS = 5_000;
const flag = (call: unknown[]) => (call[call.length - 1] as { poll?: boolean } | undefined)?.poll === true;

describe('Rollouts tab', () => {
  it('lists rollouts with state, mode, generations, cohort and times, each a link', async () => {
    const api = fakeManagedApi({
      listRollouts: async () => ({
        items: [
          rolloutSummary({ state: 'halted', ended_at: '2026-12-16T09:45:00Z' }),
          rolloutSummary({ id: '55555555-5555-4555-8555-555555555555', state: 'superseded', target_generation: 4, baseline_generation: null, mode: 'immediate' }),
        ],
        next_before: null,
      }),
    });
    renderManaged('/sets/payments/configuration/rollouts', api);
    const table = await screen.findByRole('table', { name: 'Rollouts, newest first' });
    const rows = within(table).getAllByRole('row');
    expect(within(rows[1]!).getByText('Halted')).toBeInTheDocument();
    expect(within(rows[1]!).getByRole('link', { name: 'Open the rollout of generation 5' })).toHaveAttribute('href', `/sets/payments/configuration/rollouts/${ID}`);
    expect(within(rows[2]!).getByText('Immediate')).toBeInTheDocument();
    expect(within(rows[2]!).getByText('None')).toBeInTheDocument();
  });

  it.each(['__proto__', 'constructor'])('shows a rollout state and mode named %s as plain short text', async (word) => {
    const api = fakeManagedApi({
      listRollouts: async () => ({ items: [rolloutSummary({ state: word as never, mode: word as never })], next_before: null }),
    });
    renderManaged('/sets/payments/configuration/rollouts', api);
    const table = await screen.findByRole('table', { name: 'Rollouts, newest first' });
    const row = within(table).getAllByRole('row')[1]!;
    // The word is shown twice (state badge and mode cell), as text and not as an object or a function.
    expect(within(row).getAllByText(word)).toHaveLength(2);
  });

  it('shows the empty state and a problem card', async () => {
    renderManaged('/sets/payments/configuration/rollouts', fakeManagedApi({ listRollouts: async () => ({ items: [], next_before: null }) }));
    expect(await screen.findByText('No rollouts yet.')).toBeInTheDocument();
    cleanup();
    renderManaged('/sets/payments/configuration/rollouts', fakeManagedApi({ listRollouts: async () => Promise.reject(new ApiError(503, 'database_unavailable', 'x', {})) }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The control plane database is not available.');
  });

  it('pages older rollouts with the before cursor, as the user\'s own read', async () => {
    const older = '66666666-6666-4666-8666-666666666666';
    const listRollouts = vi.fn(async (_id: string, paging?: { before?: number; limit?: number }) =>
      paging?.before === undefined
        ? { items: [rolloutSummary({ target_generation: 5 })], next_before: 5 }
        : { items: [rolloutSummary({ id: older, target_generation: 4 })], next_before: null },
    );
    const api = fakeManagedApi({ listRollouts });
    const { user } = renderManaged('/sets/payments/configuration/rollouts', api);
    await user.click(await screen.findByRole('button', { name: 'Load more' }));
    expect(await screen.findByRole('link', { name: 'Open the rollout of generation 4' })).toHaveAttribute('href', `/sets/payments/configuration/rollouts/${older}`);
    expect(listRollouts.mock.calls.map((c) => c[1])).toEqual([{ before: undefined, limit: 50 }, { before: 5, limit: 50 }]);
    // Every one of these reads is the user's own: none carries the poll mark.
    expect(listRollouts.mock.calls.some((c) => flag(c))).toBe(false);
  });

  it('shows a tab for the rollouts in the configuration section, selected on the list', async () => {
    renderManaged('/sets/payments/configuration/rollouts', fakeManagedApi());
    const tab = await screen.findByRole('tab', { name: 'Rollouts' });
    expect(tab).toHaveAttribute('aria-selected', 'true');
  });
});

describe('progress steps', () => {
  const steps = (over: Partial<RolloutDetail>, active = false) => Object.fromEntries(progressSteps(rolloutDetail(over), active).map((s) => [s.id, s.state]));

  it('has the soak current in a canary and the last step done only when the fleet is Active', () => {
    expect(steps({ state: 'canary' })).toEqual({ published: 'done', soak: 'current', promoted: 'pending', active: 'pending' });
    expect(steps({ state: 'promoted' })).toEqual({ published: 'done', soak: 'done', promoted: 'done', active: 'current' });
    expect(steps({ state: 'promoted' }, true)).toEqual({ published: 'done', soak: 'done', promoted: 'done', active: 'done' });
  });

  it('never completes the last step of a rollout that is not promoted, whatever the fleet says', () => {
    expect(steps({ state: 'canary' }, true).active).not.toBe('done');
    expect(steps({ state: 'halted' }, true).active).not.toBe('done');
    expect(steps({ state: 'superseded' }, true).active).not.toBe('done');
  });

  it('skips the soak of an immediate rollout, and has no step past a halt', () => {
    expect(steps({ state: 'promoted', mode: 'immediate' }).soak).toBe('skipped');
    // A held rollout is stuck at the soak: nothing is current, the soak says held.
    expect(steps({ state: 'halted' })).toEqual({ published: 'done', soak: 'held', promoted: 'pending', active: 'pending' });
    expect(steps({ state: 'blocked' })).toEqual({ published: 'done', soak: 'current', promoted: 'pending', active: 'pending' });
  });

  it('has exactly one current step while the rollout is open, and none once it was held or replaced', () => {
    for (const state of ['canary', 'blocked', 'promoted'] as const) {
      expect(progressSteps(rolloutDetail({ state }), false).filter((s) => s.state === 'current')).toHaveLength(1);
    }
    expect(progressSteps(rolloutDetail({ state: 'halted' }), false).filter((s) => s.state === 'current')).toHaveLength(0);
    // Replaced before it was promoted: it never reached Promoted, and nothing is "current" any more.
    expect(steps({ state: 'superseded', promoted_at: null })).toEqual({ published: 'done', soak: 'pending', promoted: 'pending', active: 'pending' });
    // Replaced after it was promoted: it did reach Promoted, and "All nodes active" is not claimed for it.
    expect(steps({ state: 'superseded' })).toEqual({ published: 'done', soak: 'done', promoted: 'done', active: 'pending' });
  });

  it('is settled when superseded, or promoted with everything on the target, and not when held', () => {
    expect(isSettled(rolloutDetail({ state: 'superseded' }))).toBe(true);
    // A held rollout can still be promoted by an admin: it is not settled.
    expect(isSettled(rolloutDetail({ state: 'halted' }))).toBe(false);
    expect(isSettled(rolloutDetail({ state: 'promoted', counts: { on_target: 2, on_baseline: 0, other: 0, none: 0 } }))).toBe(true);
    expect(isSettled(rolloutDetail({ state: 'promoted', counts: { on_target: 1, on_baseline: 1, other: 0, none: 0 } }))).toBe(false);
    expect(isSettled(rolloutDetail({ state: 'promoted', counts: { on_target: 1, on_baseline: 0, other: 1, none: 0 } }))).toBe(false);
    expect(isSettled(rolloutDetail({ state: 'promoted', counts: { on_target: 1, on_baseline: 0, other: 0, none: 1 } }))).toBe(false);
    expect(isSettled(rolloutDetail({ state: 'canary' }))).toBe(false);
    expect(isSettled(rolloutDetail({ state: 'blocked' }))).toBe(false);
  });

  it('is never settled by counts that are missing or not numbers', () => {
    expect(isSettled(rolloutDetail({ state: 'promoted', counts: { on_target: 2, on_baseline: undefined, other: 0, none: 0 } as never }))).toBe(false);
    expect(isSettled(rolloutDetail({ state: 'promoted', counts: undefined as never }))).toBe(false);
    // Impossible counts that add up to zero must not end the polling either.
    expect(isSettled(rolloutDetail({ state: 'promoted', counts: { on_target: 2, on_baseline: -1, other: 1, none: 0 } }))).toBe(false);
    expect(isSettled(rolloutDetail({ state: 'weird' as never }))).toBe(false);
  });
});

describe('Rollout detail', () => {
  it('explains a canary, shows the gate and soak, and says the countdown is advisory', async () => {
    const api = fakeManagedApi({
      getRollout: read({ state: 'canary', gate_since: '2026-12-16T11:55:00Z', promote_after: '2026-12-16T12:05:00Z', soak_seconds: 600 }),
      listRollouts: async () => ({ items: [rolloutSummary({ state: 'canary' })], next_before: null }),
    });
    renderManaged(`${PATH}`, api);
    expect(await screen.findByRole('heading', { name: 'Rollout of generation 5' })).toBeInTheDocument();
    expect(screen.getByText('Canary nodes run generation 5. Other nodes still run 4.')).toBeInTheDocument();
    expect(screen.getByText(/^Gate open since/)).toBeInTheDocument();
    expect(screen.getByText('Soak: 10 min.')).toBeInTheDocument();
    expect(screen.getByText(/about 5 minutes/)).toBeInTheDocument();
    expect(screen.getByText('The countdown is advisory; the control plane decides.')).toBeInTheDocument();
    expect(screen.getByRole('listitem', { current: 'step' })).toHaveTextContent('Canary soak');
  });

  it('shows a closed gate, and the countdown follows the server clock, not the browser clock', async () => {
    const closed = fakeManagedApi({ getRollout: read({ state: 'canary', gate_since: null, promote_after: null }) });
    renderManaged(PATH, closed);
    expect(await screen.findByText(/Gate closed/)).toBeInTheDocument();
    cleanup();
    // The server says it is 11:55; the promotion is due at 12:05: 10 minutes, whatever this machine thinks.
    const skewed = fakeManagedApi({
      getRollout: async () => ({ rollout: rolloutDetail({ state: 'canary', gate_since: '2026-12-16T11:50:00Z', promote_after: '2026-12-16T12:05:00Z' }), etag: null, serverNow: Date.parse('2026-12-16T11:55:00Z') }),
    });
    renderManaged(PATH, skewed);
    expect(await screen.findByText(/about 10 minutes/)).toBeInTheDocument();
  });

  it('gives no countdown without a server time, only the absolute time of the promotion', async () => {
    const api = fakeManagedApi({
      getRollout: async () => ({ rollout: rolloutDetail({ state: 'canary', gate_since: '2026-12-16T11:50:00Z', promote_after: '2026-12-16T12:05:00Z' }), etag: null, serverNow: null }),
    });
    renderManaged(PATH, api);
    expect(await screen.findByText(/^Promotes after .* if the gate holds\./)).toBeInTheDocument();
    expect(screen.queryByText(/about \d+ minute/)).toBeNull();
    expect(screen.queryByText(/due now/)).toBeNull();
  });

  it('says "due now" at or past the promotion time, and never a negative number of minutes', async () => {
    const api = fakeManagedApi({
      getRollout: async () => ({ rollout: rolloutDetail({ state: 'canary', gate_since: '2026-12-16T11:50:00Z', promote_after: '2026-12-16T12:05:00Z' }), etag: null, serverNow: Date.parse('2026-12-16T12:09:00Z') }),
    });
    renderManaged(PATH, api);
    expect(await screen.findByText(/\(due now\)/)).toBeInTheDocument();
  });

  it('says "due now" at the promotion time itself, not "about 0 minutes"', async () => {
    const api = fakeManagedApi({
      getRollout: async () => ({ rollout: rolloutDetail({ state: 'canary', gate_since: '2026-12-16T11:50:00Z', promote_after: '2026-12-16T12:05:00Z' }), etag: null, serverNow: Date.parse('2026-12-16T12:05:00Z') }),
    });
    renderManaged(PATH, api);
    expect(await screen.findByText(/\(due now\)/)).toBeInTheDocument();
    expect(screen.queryByText(/about 0/)).toBeNull();
  });

  it('rounds the countdown to the nearest minute', async () => {
    const api = fakeManagedApi({
      getRollout: async () => ({ rollout: rolloutDetail({ state: 'canary', gate_since: '2026-12-16T11:50:00Z', promote_after: '2026-12-16T12:05:00Z' }), etag: null, serverNow: Date.parse('2026-12-16T12:00:20Z') }),
    });
    renderManaged(PATH, api);
    expect(await screen.findByText(/about 5 minutes\)/)).toBeInTheDocument();
  });

  it('says what the gate is, by the state of the rollout: open or closed while it waits, and what it was once it ended', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'blocked', gate_since: '2026-12-16T11:55:00Z' }) }));
    expect(await screen.findByText(/^Gate open since/)).toBeInTheDocument();
    cleanup();
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'blocked', gate_since: null }) }));
    expect(await screen.findByText(/^Gate closed/)).toBeInTheDocument();
    cleanup();
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'halted', gate_since: '2026-12-16T11:55:00Z' }) }));
    expect(await screen.findByText(/^The gate was open since/)).toBeInTheDocument();
    expect(screen.queryByText(/^Gate (open|closed)/)).toBeNull();
    cleanup();
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'promoted', gate_since: null }) }));
    expect(await screen.findByText('The gate was not open.')).toBeInTheDocument();
    expect(screen.queryByText(/Gate closed/)).toBeNull();
  });

  it('says the counts could not be read, instead of showing zeros, when they are missing or impossible', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ counts: { on_target: 2, on_baseline: -1, other: 1, none: 0 } }) }));
    expect(await screen.findByText('The node counts could not be read.')).toBeInTheDocument();
    expect(screen.queryByRole('list', { name: 'Nodes by revision' })).toBeNull();
    cleanup();
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ counts: undefined as never }) }));
    expect(await screen.findByText('The node counts could not be read.')).toBeInTheDocument();
  });

  it('says "1 minute" in the singular', async () => {
    const api = fakeManagedApi({
      getRollout: async () => ({ rollout: rolloutDetail({ state: 'canary', gate_since: '2026-12-16T11:50:00Z', promote_after: '2026-12-16T12:05:00Z' }), etag: null, serverNow: Date.parse('2026-12-16T12:04:00Z') }),
    });
    renderManaged(PATH, api);
    expect(await screen.findByText(/about 1 minute\)/)).toBeInTheDocument();
  });

  it('has no gate for an immediate rollout', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'promoted', mode: 'immediate', gate_since: null, promote_after: null, baseline: null }) }));
    expect(await screen.findByText('This rollout has no canary gate.')).toBeInTheDocument();
    expect(screen.queryByText(/Gate closed/)).toBeNull();
  });

  it.each([
    ['blocked', 'A canary node needs a restart to take this change.'],
    ['promoted', 'Every node was told to run generation 5.'],
    ['superseded', 'Replaced by a newer publish or rollback.'],
  ] as const)('explains %s', async (state, text) => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state }) }));
    expect(await screen.findByText(text)).toBeInTheDocument();
  });

  it('does not explain a state it does not know as if it were a good one', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'weird' as never }) }));
    expect(await screen.findByText('The control plane reported a state this console does not know.')).toBeInTheDocument();
    expect(screen.queryByText(/Every node was told/)).toBeNull();
  });

  it('explains a halt, names who or what halted it, and says nothing was reverted', async () => {
    const api = fakeManagedApi({
      getRollout: read({
        state: 'halted',
        halted_by: 'pat-publisher',
        halt_reason: [
          { node_id: 'canary-1', code: 'SCHEMA_INVALID', pointer: '/spec/routes/0' },
          { node_id: null, code: 'MANUAL_HALT', pointer: '' },
          { node_id: null, code: 'COHORT_LOST', pointer: '' },
        ],
      }),
    });
    renderManaged(PATH, api);
    expect(await screen.findByText(/Nothing was reverted/)).toBeInTheDocument();
    expect(screen.getByText('Halted by a publisher')).toBeInTheDocument();
    expect(screen.getByText('SCHEMA_INVALID')).toBeInTheDocument();
    expect(screen.getByText('/spec/routes/0')).toBeInTheDocument();
    expect(screen.getByText('Node canary-1')).toBeInTheDocument();
    // A reason that is not a manual halt keeps its code, and "no node" when none is named.
    expect(screen.getByText('COHORT_LOST')).toBeInTheDocument();
    expect(screen.getByText(/^No node/)).toBeInTheDocument();
    expect(screen.queryByText('MANUAL_HALT')).toBeNull();
  });

  it('renders the cohort with ACK and NACK results, and node-supplied text only as text', async () => {
    const hostile = '<img src=x onerror=alert(1)> javascript:alert(1) ‮evil';
    const long = 'y'.repeat(700);
    const api = fakeManagedApi({
      getRollout: read({
        state: 'canary',
        cohort: [
          { node_id: 'c1', registered: true, connected: true, active: { epoch: 1, generation: 5, content_sha256: SHA }, on_target: true, last_result: { status: 'ack', epoch: 1, generation: 5, at: null, errors: [] } },
          {
            node_id: 'c2',
            registered: true,
            connected: false,
            active: null,
            on_target: false,
            last_result: { status: 'nack', epoch: 1, generation: 5, at: null, errors: [{ code: 'BAD', pointer: '/spec/x', message: hostile }, { code: 'LONG', pointer: '', message: long }] },
          },
        ],
      }),
    });
    const { container } = renderManaged(PATH, api);
    const table = await screen.findByRole('table', { name: 'Canary cohort nodes' });
    const rowOf = (id: string) => within(table).getByText(id).closest('tr')!;
    expect(within(rowOf('c1')).getByText(/^ACK for generation 5/)).toBeInTheDocument();
    expect(within(rowOf('c2')).getByText(/^NACK for generation 5/)).toBeInTheDocument();
    // Only the node that is on the target carries the success mark.
    expect(rowOf('c1').querySelector('.lucide-circle-check')).not.toBeNull();
    expect(rowOf('c2').querySelector('.lucide-circle-check')).toBeNull();
    expect(within(table).getByText(hostile.replace('‮', '�'))).toBeInTheDocument();
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(container.querySelector('a[href^="javascript"]')).toBeNull();
    expect(within(table).getByText(`${'y'.repeat(512)}…`)).toBeInTheDocument();
    expect(within(table).getByRole('button', { name: 'Show all' })).toBeInTheDocument();
  });

  it('says so when a cohort node has no result yet, and when there is no cohort', async () => {
    const cohort = [{ node_id: 'c1', registered: false, connected: false, active: null, on_target: false, last_result: null }];
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'canary', cohort }) }));
    expect(await screen.findByText('No result yet')).toBeInTheDocument();
    cleanup();
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'canary', cohort: [] }) }));
    expect(await screen.findByText('This rollout has no canary nodes.')).toBeInTheDocument();
  });

  it('shows the node counts as a list with text values', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ counts: { on_target: 3, on_baseline: 1, other: 0, none: 2 } }) }));
    const list = await screen.findByRole('list', { name: 'Nodes by revision' });
    expect(within(list).getByText('On target').closest('li')).toHaveTextContent('3');
    expect(within(list).getByText('No revision reported').closest('li')).toHaveTextContent('2');
  });

  it('shows Active only when the fleet is Active, never from the rollout state alone', async () => {
    const behind = fakeManagedApi({
      getRollout: read({ state: 'promoted', counts: { on_target: 1, on_baseline: 1, other: 0, none: 0 } }),
      listNodes: async () => nodesResponse([node('a'), node('b', { active: { epoch: 1, generation: 4, content_sha256: SHA }, converged: false })]),
    });
    const { container } = renderManaged(PATH, behind);
    expect(await screen.findByText('Partial')).toBeInTheDocument();
    expect(screen.getByRole('listitem', { current: 'step' })).toHaveTextContent('All nodes active');
    // Promoted is not a success: nothing on the page carries the success icon while the fleet is only Partial.
    expect(container.querySelector('.lucide-circle-check')).toBeNull();
    cleanup();
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'promoted' }) }));
    expect(await screen.findByText('Active')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByRole('listitem', { current: 'step' })).toBeNull());
  });

  it('does not show the fleet state of the set on the page of a rollout that is not the newest one', async () => {
    const api = fakeManagedApi({
      getRollout: read({ state: 'superseded', target: { generation: 4, content_sha256: SHA, kind: 'publish', rollback_of: null } }),
    });
    renderManaged(PATH, api);
    await screen.findByText('Replaced by a newer publish or rollback.');
    await waitFor(() => expect(api.listNodes).toHaveBeenCalled());
    expect(screen.queryByText(/^Fleet state/)).toBeNull();
    expect(screen.queryByRole('listitem', { current: 'step' })).toBeNull();
    expect(within(screen.getByRole('list', { name: 'Rollout progress' })).getByText(/All nodes active/)).toHaveTextContent('not reached');
  });

  it('does not let the fleet speak for a rollout that is not the newest one the fleet read, even at the same generation', async () => {
    const api = fakeManagedApi({
      getRollout: read({ state: 'promoted' }),
      listRollouts: async () => ({ items: [rolloutSummary({ id: '77777777-7777-4777-8777-777777777777' })], next_before: null }),
    });
    renderManaged(PATH, api);
    await screen.findByText('Every node was told to run generation 5.');
    await waitFor(() => expect(api.listRollouts).toHaveBeenCalled());
    expect(screen.queryByText('Fleet state:')).toBeNull();
    expect(screen.getByRole('listitem', { current: 'step' })).toHaveTextContent('All nodes active');
  });

  it('shows a not-found page for a missing rollout and for a malformed id, with a way back', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: async () => Promise.reject(new ApiError(404, 'rollout_not_found', 'x', {})) }));
    expect(await screen.findByRole('heading', { name: 'Rollout not found' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Back to rollouts' })).toHaveAttribute('href', '/sets/payments/configuration/rollouts');
    expect(screen.getByRole('alert')).toHaveTextContent('That rollout does not exist.');
    cleanup();
    const api = fakeManagedApi();
    renderManaged('/sets/payments/configuration/rollouts/not-a-uuid', api);
    expect(await screen.findByRole('heading', { name: 'Rollout not found' })).toBeInTheDocument();
    expect(api.getRollout).not.toHaveBeenCalled();
    // A malformed id reads nothing of the set or the fleet either.
    expect(api.listNodes).not.toHaveBeenCalled();
    // The only read of the set is the draft boundary's.
    expect(api.getSet).toHaveBeenCalledTimes(1);
  });

  it('keeps the last data with a stale banner when the control plane stops answering', async () => {
    let down = false;
    const api = fakeManagedApi({
      getRollout: async () => {
        if (down) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return { rollout: rolloutDetail({ state: 'canary' }), etag: null, serverNow: null };
      },
    });
    const { user } = renderManaged(PATH, api);
    await screen.findByRole('heading', { name: 'Rollout of generation 5' });
    down = true;
    await user.click(screen.getByRole('button', { name: 'Refresh' }));
    expect(await screen.findByText('Status may be out of date. Retrying…')).toBeInTheDocument();
    expect(screen.getByRole('heading', { name: 'Rollout of generation 5' })).toBeInTheDocument();
    expect(screen.getByText(/^As of/)).toBeInTheDocument();
  });

  it('puts every value the server sent as text: a hostile creator and a long actor are cleaned and cut', async () => {
    const api = fakeManagedApi({ getRollout: read({ state: 'promoted', created_by: '<b>x</b>‮z', promoted_by: 'q'.repeat(600) }) });
    const { container } = renderManaged(PATH, api);
    await screen.findByRole('heading', { name: 'Rollout of generation 5' });
    expect(container.querySelector('b')).toBeNull();
    expect(container.textContent).not.toContain('‮');
    expect(container.textContent).toContain(`${'q'.repeat(512)}…`);
    expect(container.textContent).not.toContain('q'.repeat(513));
  });
});

describe('Rollout detail: polling', () => {
  beforeEach(() => vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] }));
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });
  const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
  const announced = () =>
    screen
      .getAllByRole('status')
      .filter((el) => el.classList.contains('visually-hidden'))
      .map((el) => el.textContent)
      .join('|');

  it('reads again every 5 s while the rollout is open, marks the ticks as polls, and leaves the first load and Refresh unmarked', async () => {
    const api = fakeManagedApi({ getRollout: read({ state: 'canary' }) });
    renderManaged(PATH, api);
    await tick(0);
    expect(api.getRollout.mock.calls.map(flag)).toEqual([false]);
    await tick(ROLLOUT_POLL_MS);
    expect(api.getRollout.mock.calls.map(flag)).toEqual([false, true]);
    await tick(ROLLOUT_POLL_MS);
    expect(api.getRollout.mock.calls.map(flag)).toEqual([false, true, true]);
    fireEvent.click(screen.getByRole('button', { name: 'Refresh' }));
    await tick(0);
    expect(api.getRollout.mock.calls.map(flag)).toEqual([false, true, true, false]);
    // The rollout is read by the id of the address.
    expect(api.getRollout.mock.calls[0]!.slice(0, 2)).toEqual([SET_ID, ID]);
  });

  it('stops reading once the rollout is replaced, and reads it once more at the transition', async () => {
    let state: RolloutDetail['state'] = 'canary';
    const api = fakeManagedApi({ getRollout: async () => ({ rollout: rolloutDetail({ state }), etag: null, serverNow: Date.now() }) });
    renderManaged(PATH, api);
    await tick(0);
    await tick(ROLLOUT_POLL_MS);
    expect(api.getRollout).toHaveBeenCalledTimes(2);
    state = 'superseded';
    await tick(ROLLOUT_POLL_MS);
    expect(api.getRollout).toHaveBeenCalledTimes(3);
    expect(screen.getByText('Replaced by a newer publish or rollback.')).toBeInTheDocument();
    await tick(ROLLOUT_POLL_MS * 6);
    expect(api.getRollout).toHaveBeenCalledTimes(3);
  });

  it('keeps reading a held rollout, so a promotion made elsewhere is seen without Refresh', async () => {
    let state: RolloutDetail['state'] = 'halted';
    const api = fakeManagedApi({ getRollout: async () => ({ rollout: rolloutDetail({ state }), etag: null, serverNow: Date.now() }) });
    renderManaged(PATH, api);
    await tick(0);
    expect(screen.getByText(/Nothing was reverted/)).toBeInTheDocument();
    await tick(ROLLOUT_POLL_MS * 3);
    expect(api.getRollout).toHaveBeenCalledTimes(4);
    state = 'promoted';
    await tick(ROLLOUT_POLL_MS);
    expect(screen.queryByText(/Nothing was reverted/)).toBeNull();
    expect(screen.getByRole('heading', { name: 'Rollout of generation 5' })).toBeInTheDocument();
  });

  it('never takes a set answer that is not a set: a generation as text or a missing id leaves the rollout read as it was', async () => {
    for (const answer of [{ generation: '9' }, { name: 'payments', generation: 9 }, { id: SET_ID, name: 'payments', generation: '9' }]) {
      const api = fakeManagedApi({ getSet: async () => answer as never, getRollout: read({ state: 'canary' }) });
      const view = renderManaged(PATH, api);
      await tick(0);
      await tick(FLEET_POLL_MS);
      await tick(ROLLOUT_POLL_MS * 2);
      expect(screen.queryByRole('heading', { name: 'Rollout not found' })).toBeNull();
      expect(api.getRollout.mock.calls.every((call) => call[0] === SET_ID)).toBe(true);
      expect(screen.getByRole('heading', { name: 'Rollout of generation 5' })).toBeInTheDocument();
      view.unmount();
    }
  });

  it('keeps reading a promoted rollout until every node is on the target, then stops', async () => {
    let counts = { on_target: 1, on_baseline: 1, other: 0, none: 0 };
    const api = fakeManagedApi({ getRollout: async () => ({ rollout: rolloutDetail({ state: 'promoted', counts }), etag: null, serverNow: Date.now() }) });
    renderManaged(PATH, api);
    await tick(0);
    await tick(ROLLOUT_POLL_MS * 2);
    expect(api.getRollout).toHaveBeenCalledTimes(3);
    counts = { on_target: 2, on_baseline: 0, other: 0, none: 0 };
    await tick(ROLLOUT_POLL_MS);
    await tick(ROLLOUT_POLL_MS * 4);
    expect(api.getRollout).toHaveBeenCalledTimes(4);
  });

  it('reads again at once when a newer generation is published, even after the rollout settled, and shows it as replaced', async () => {
    let generation = 5;
    const api = fakeManagedApi({
      getSet: async () => setSummary({ generation }),
      getRollout: async () => ({ rollout: rolloutDetail({ state: generation === 5 ? 'promoted' : 'superseded' }), etag: null, serverNow: Date.now() }),
    });
    renderManaged(PATH, api);
    await tick(0);
    expect(screen.getByText('Every node was told to run generation 5.')).toBeInTheDocument();
    await tick(ROLLOUT_POLL_MS * 3);
    expect(api.getRollout).toHaveBeenCalledTimes(1);
    generation = 6;
    // The set summary is read every 10 s; the restart that follows is a background read.
    await tick(FLEET_POLL_MS);
    await tick(0);
    expect(api.getRollout).toHaveBeenCalledTimes(2);
    expect(flag(api.getRollout.mock.calls.at(-1)!)).toBe(true);
    expect(screen.getByText('Replaced by a newer publish or rollback.')).toBeInTheDocument();
    expect(announced()).toBe('Rollout of generation 5: Superseded');
    await tick(ROLLOUT_POLL_MS * 4);
    expect(api.getRollout).toHaveBeenCalledTimes(2);
    expect(announced()).toBe('Rollout of generation 5: Superseded');
  });

  it.each([
    ['Halt rollout', 'publisher', 'canary'],
    ['Force promote', 'admin', 'halted'],
  ] as const)('keeps an open %s dialog, and what was typed in it, when someone else publishes a new generation, and turns Confirm off', async (button, role, state) => {
    let generation = 5;
    let release: () => void = () => undefined;
    const api = fakeManagedApi(
      {
        getSet: async () => setSummary({ generation }),
        getRollout: async () => {
          if (generation === 6) await new Promise<void>((resolve) => (release = resolve));
          return { rollout: rolloutDetail(generation === 5 ? { state, version: 4 } : { state: 'superseded', version: 5 }), etag: null, serverNow: Date.now() };
        },
      },
      role,
    );
    renderManaged(PATH, api);
    await tick(0);
    fireEvent.click(screen.getByRole('button', { name: button }));
    const dialog = screen.getByRole('alertdialog');
    if (button === 'Force promote') fireEvent.change(within(dialog).getByLabelText('Type the deployment set name, payments, to confirm'), { target: { value: 'payments' } });
    // The set summary is read every 10 s; the read of the rollout that follows is still out.
    generation = 6;
    await tick(FLEET_POLL_MS);
    await tick(0);
    expect(api.getRollout.mock.calls.length).toBeGreaterThan(1);
    expect(screen.getByRole('alertdialog')).toBe(dialog);
    if (button === 'Force promote') expect(within(dialog).getByLabelText('Type the deployment set name, payments, to confirm')).toHaveValue('payments');
    // The answer comes: the rollout is another one now, the dialog stays and says so, and Confirm is off.
    release();
    await tick(0);
    expect(screen.getByRole('alertdialog')).toBe(dialog);
    expect(within(dialog).getByText('The rollout changed since you opened this. Read it again and look before you act.')).toBeInTheDocument();
    expect(within(dialog).getByRole('button', { name: button === 'Halt rollout' ? 'Halt rollout' : 'Force promote' })).toBeDisabled();
    expect(api.haltRollout).not.toHaveBeenCalled();
    expect(api.promoteRollout).not.toHaveBeenCalled();
  });

  it('announces a change of state once, and says nothing at the start or when a poll brings the same state', async () => {
    let state: RolloutDetail['state'] = 'canary';
    const api = fakeManagedApi({ getRollout: async () => ({ rollout: rolloutDetail({ state, counts: { on_target: 1, on_baseline: 1, other: 0, none: 0 } }), etag: null, serverNow: Date.now() }) });
    renderManaged(PATH, api);
    await tick(0);
    expect(announced()).toBe('');
    await tick(ROLLOUT_POLL_MS * 2);
    expect(announced()).toBe('');
    state = 'promoted';
    await tick(ROLLOUT_POLL_MS);
    expect(announced()).toBe('Rollout of generation 5: Promoted');
    await tick(ROLLOUT_POLL_MS * 3);
    expect(announced()).toBe('Rollout of generation 5: Promoted');
  });

  it('puts no countdown on a view that is out of date', async () => {
    let down = false;
    const api = fakeManagedApi({
      getRollout: async () => {
        if (down) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return { rollout: rolloutDetail({ state: 'canary', gate_since: '2026-12-16T11:50:00Z', promote_after: new Date(Date.now() + 300_000).toISOString() }), etag: null, serverNow: Date.now() };
      },
    });
    renderManaged(PATH, api);
    await tick(0);
    expect(screen.getByText(/about 5 minutes/)).toBeInTheDocument();
    down = true;
    await tick(ROLLOUT_POLL_MS);
    await tick(ROLLOUT_POLL_MS * 2);
    expect(screen.getByText('Status may be out of date. Retrying…')).toBeInTheDocument();
    expect(screen.queryByText(/about \d+ minute/)).toBeNull();
    expect(screen.getByText(/^Promotes after /)).toBeInTheDocument();
  });

  it('counts down with the clock, from the time the server gave', async () => {
    const api = fakeManagedApi({
      getRollout: async () => ({
        rollout: rolloutDetail({ state: 'canary', gate_since: '2026-12-16T11:50:00Z', promote_after: new Date(Date.now() + 300_000).toISOString() }),
        etag: null,
        serverNow: Date.now(),
      }),
    });
    renderManaged(PATH, api);
    await tick(0);
    expect(screen.getByText(/about 5 minutes/)).toBeInTheDocument();
    // The next poll brings the same promotion time and a later server time.
    await tick(ROLLOUT_POLL_MS);
    expect(screen.getByText(/about 5 minutes/)).toBeInTheDocument();
    // No later read for a while (the line is wanted): the countdown still follows the clock of the last answer.
    api.getRollout.mockImplementation(() => new Promise<never>(() => undefined));
    await tick(150_000);
    expect(screen.getByText(/about 3 minutes/)).toBeInTheDocument();
  });

  it('completes the last step only while the fleet reading is fresh, and not from an old one', async () => {
    let failing = false;
    const api = fakeManagedApi({
      getRollout: read({ state: 'promoted' }),
      listNodes: async () => {
        if (failing) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return nodesResponse();
      },
    });
    renderManaged(PATH, api);
    await tick(0);
    expect(screen.getByText('Fleet state:')).toBeInTheDocument();
    expect(screen.queryByRole('listitem', { current: 'step' })).toBeNull();
    failing = true;
    await tick(FLEET_POLL_MS);
    await tick(FLEET_POLL_MS * 2);
    expect(screen.getByRole('listitem', { current: 'step' })).toHaveTextContent('All nodes active');
  });

  it('stops reading a rollout that does not exist', async () => {
    const api = fakeManagedApi({ getRollout: async () => Promise.reject(new ApiError(404, 'rollout_not_found', 'x', {})) });
    renderManaged(PATH, api);
    await tick(0);
    expect(screen.getByRole('heading', { name: 'Rollout not found' })).toBeInTheDocument();
    await tick(ROLLOUT_POLL_MS * 10);
    expect(api.getRollout).toHaveBeenCalledTimes(1);
  });

  it('reads nothing of the page again when the tab is hidden', async () => {
    const api = fakeManagedApi({ getRollout: read({ state: 'canary' }) });
    renderManaged(PATH, api);
    await tick(0);
    const visibility = vi.spyOn(document, 'visibilityState', 'get').mockReturnValue('hidden');
    await tick(ROLLOUT_POLL_MS * 4);
    expect(api.getRollout).toHaveBeenCalledTimes(1);
    visibility.mockReturnValue('visible');
    document.dispatchEvent(new Event('visibilitychange'));
    await tick(0);
    expect(api.getRollout).toHaveBeenCalledTimes(2);
    expect(flag(api.getRollout.mock.calls.at(-1)!)).toBe(true);
  });
});

describe('Rollout detail: the counts table', () => {
  it('shows the counts as a table under the bar list, with its caption and scope headers', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ counts: { on_target: 3, on_baseline: 1, other: 0, none: 2 } }) }));
    const region = await screen.findByRole('region', { name: 'Nodes by revision' });
    expect(region).toHaveAttribute('tabindex', '0');
    const table = within(region).getByRole('table', { name: 'Nodes by revision' });
    const columns = within(table).getAllByRole('columnheader');
    expect(columns.map((c) => c.textContent)).toEqual(['Revision', 'Nodes']);
    for (const column of columns) expect(column).toHaveAttribute('scope', 'col');
    const rows = within(table).getAllByRole('row').slice(1);
    expect(rows.map((r) => r.textContent)).toEqual(['On target3', 'On baseline1', 'On another revision0', 'No revision reported2']);
    for (const header of within(table).getAllByRole('rowheader')) expect(header).toHaveAttribute('scope', 'row');
  });

  it('has no table, only the sentence, when the counts cannot be read', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ counts: undefined as never }) }));
    expect(await screen.findByText('The node counts could not be read.')).toBeInTheDocument();
    expect(screen.queryByRole('table', { name: 'Nodes by revision' })).toBeNull();
  });
});

describe('Rollout detail: answers that are not what they should be', () => {
  it('says the cohort could not be read when it is not a list, never that there are no canary nodes', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ cohort: 'nope' as never }) }));
    expect(await screen.findByText('The canary cohort could not be read.')).toBeInTheDocument();
    expect(screen.queryByText('This rollout has no canary nodes.')).toBeNull();
    cleanup();
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ cohort: undefined as never }) }));
    expect(await screen.findByText('The canary cohort could not be read.')).toBeInTheDocument();
    cleanup();
    // A list in which no entry is an object has nothing that can be read either.
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ cohort: [null, 'x'] as never }) }));
    expect(await screen.findByText('The canary cohort could not be read.')).toBeInTheDocument();
    expect(screen.queryByText('This rollout has no canary nodes.')).toBeNull();
  });

  it('skips a cohort entry that is not an object, and reads an active revision that is not one as none', async () => {
    const entry = { node_id: 'c1', registered: true, connected: true, active: 'running', on_target: true, last_result: null };
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'canary', cohort: [null, 7, 'x', entry, { ...entry, node_id: 'c2', active: { epoch: 1, generation: 5, content_sha256: SHA } }] as never }) }));
    const table = await screen.findByRole('table', { name: 'Canary cohort nodes' });
    expect(within(table).getAllByRole('row')).toHaveLength(3);
    const c1 = within(table).getByText('c1').closest('tr')!;
    expect(within(c1).getAllByRole('cell')[2]).toHaveTextContent('—');
    expect(within(within(table).getByText('c2').closest('tr')!).getAllByRole('cell')[2]).toHaveTextContent('5');
  });

  it('does not take a result that is not an answer for a NACK, and skips errors that are not objects', async () => {
    const cohort = [
      { node_id: 'c1', registered: true, connected: true, active: null, on_target: false, last_result: 'weird' },
      { node_id: 'c2', registered: true, connected: true, active: null, on_target: false, last_result: { status: 'maybe', epoch: 1, generation: 5, at: null, errors: [] } },
      { node_id: 'c3', registered: true, connected: true, active: null, on_target: false, last_result: { status: 'nack', epoch: 1, generation: 5, at: null, errors: [null, 3, { code: 'E1', pointer: '', message: '' }] } },
    ];
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'canary', cohort: cohort as never }) }));
    const table = await screen.findByRole('table', { name: 'Canary cohort nodes' });
    const c1 = within(table).getByText('c1').closest('tr')!;
    const c2 = within(table).getByText('c2').closest('tr')!;
    for (const row of [c1, c2]) {
      expect(row).toHaveTextContent('The result could not be read.');
      expect(row).not.toHaveTextContent(/ACK/);
    }
    // Only a real NACK says NACK; its errors that are not objects are skipped.
    const c3 = within(table).getByText('c3').closest('tr')!;
    expect(c3).toHaveTextContent('NACK for generation 5');
    expect(within(c3).getAllByRole('listitem')).toHaveLength(1);
    expect(within(c3).getByText('E1')).toBeInTheDocument();
  });

  it('says the reason for a halt could not be read when it is not a list', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'halted', halt_reason: 'nope' as never }) }));
    expect(await screen.findByText('The reason it was halted could not be read.')).toBeInTheDocument();
    cleanup();
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'halted', halt_reason: undefined as never }) }));
    expect(await screen.findByText('The reason it was halted could not be read.')).toBeInTheDocument();
  });

  it('skips a halt reason that is not an object', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'halted', halt_reason: [null, 4, 'x', { node_id: 'canary-1', code: 'SCHEMA_INVALID', pointer: '' }] as never }) }));
    expect(await screen.findByText('SCHEMA_INVALID')).toBeInTheDocument();
    expect(screen.getByText('Node canary-1')).toBeInTheDocument();
    expect(screen.queryByText('The reason it was halted could not be read.')).toBeNull();
  });

  it('shows a rollout whose target is not an object, without a generation it does not know', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'promoted', target: null as never, baseline: 'x' as never }) }));
    expect(await screen.findByRole('heading', { name: 'Rollout of generation unknown' })).toBeInTheDocument();
    expect(screen.queryByText(/undefined|null|NaN/)).toBeNull();
    // A target nobody can read is not a target the fleet can speak for.
    expect(screen.queryByText('Fleet state:')).toBeNull();
  });

  it('does not read a baseline that is not an object when it explains a canary', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'canary', baseline: 7 as never }) }));
    expect(await screen.findByText('Canary nodes run generation 5. Other nodes still run their previous revision.')).toBeInTheDocument();
  });
});

describe('Rollout detail: the gate and the steps', () => {
  it('says there is no canary gate only for an immediate rollout, and something neutral for a mode it does not know', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'promoted', mode: 'immediate' }) }));
    expect(await screen.findByText('This rollout has no canary gate.')).toBeInTheDocument();
    cleanup();
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'canary', mode: 'weird' as never }) }));
    expect(await screen.findByText('The gate of this rollout could not be told: the control plane sent a mode this console does not know.')).toBeInTheDocument();
    expect(screen.queryByText('This rollout has no canary gate.')).toBeNull();
    expect(screen.queryByText(/Gate (open|closed)/)).toBeNull();
  });

  it('does not say the soak was skipped for a mode it does not know', () => {
    expect(progressSteps(rolloutDetail({ state: 'promoted', mode: 'weird' as never }), false).find((s) => s.id === 'soak')!.state).not.toBe('skipped');
    expect(progressSteps(rolloutDetail({ state: 'canary', mode: 'weird' as never }), false).find((s) => s.id === 'soak')!.state).toBe('current');
  });

  it('promises a promotion only when the gate is open', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'canary', gate_since: null, promote_after: '2026-12-16T12:05:00Z' }) }));
    expect(await screen.findByText(/^Gate closed/)).toBeInTheDocument();
    expect(screen.queryByText(/Promotes after/)).toBeNull();
    cleanup();
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'canary', gate_since: '2026-12-16T11:50:00Z', promote_after: '2026-12-16T12:05:00Z' }) }));
    expect(await screen.findByText(/^Promotes after .* if the gate holds\./)).toBeInTheDocument();
  });

  it('says "not reached" for the steps a replaced rollout never took, not "not yet"', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'superseded', promoted_at: null }) }));
    const strip = await screen.findByRole('list', { name: 'Rollout progress' });
    expect(within(strip).getByText(/All nodes active/)).toHaveTextContent('(not reached)');
    expect(within(strip).getByText(/Promoted/)).toHaveTextContent('(not reached)');
    expect(strip.textContent).not.toContain('not yet');
  });

  it('keeps no step current on a halted canary, and says its soak is held', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'halted' }) }));
    const strip = await screen.findByRole('list', { name: 'Rollout progress' });
    expect(within(strip).queryByRole('listitem', { current: 'step' })).toBeNull();
    expect(within(strip).getByText(/Canary soak/)).toHaveTextContent('(held)');
    expect(within(strip).getByText(/Promoted/)).toHaveTextContent('(not reached)');
  });

  it('still says "not yet" for what an open rollout has ahead of it', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'canary' }) }));
    const strip = await screen.findByRole('list', { name: 'Rollout progress' });
    expect(within(strip).getByText(/Promoted/)).toHaveTextContent('(not yet)');
  });
});

describe('Rollout detail: announcements per rollout', () => {
  beforeEach(() => vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] }));
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });
  const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
  const announced = () =>
    screen
      .getAllByRole('status')
      .filter((el) => el.classList.contains('visually-hidden'))
      .map((el) => el.textContent)
      .join('|');

  it('does not announce a different rollout opened in the same page as a change of state', async () => {
    const other = '88888888-8888-4888-8888-888888888888';
    const api = fakeManagedApi({
      getRollout: async (_set, id) => ({
        rollout: id === other ? rolloutDetail({ id: other, state: 'halted', target: { generation: 6, content_sha256: SHA, kind: 'publish', rollback_of: null } }) : rolloutDetail({ state: 'promoted' }),
        etag: null,
        serverNow: Date.now(),
      }),
    });
    const { router } = renderManaged(PATH, api);
    await tick(0);
    expect(screen.getByRole('heading', { name: 'Rollout of generation 5' })).toBeInTheDocument();
    await act(async () => void (await router.navigate(`/configuration/rollouts/${other}`)));
    await tick(0);
    expect(screen.getByRole('heading', { name: 'Rollout of generation 6' })).toBeInTheDocument();
    expect(announced()).toBe('');
  });
});

describe('Rollout detail: actions', () => {
  it('shows Halt and Force promote on an open rollout, disabled with the reason for a viewer', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'canary' }) }, 'viewer'));
    const group = await screen.findByRole('group', { name: 'Rollout actions' });
    expect(within(group).getByRole('button', { name: 'Halt rollout' })).toHaveAttribute('aria-disabled', 'true');
    expect(within(group).getByRole('button', { name: 'Force promote' })).toHaveAttribute('aria-disabled', 'true');
  });

  it('has no actions on a rollout that has ended', async () => {
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'superseded' }) }, 'admin'));
    await screen.findByRole('heading', { name: 'Rollout of generation 5' });
    expect(screen.queryByRole('group', { name: 'Rollout actions' })).toBeNull();
  });

  it('halts against the version it read, then reads the rollout again and shows what it finds', async () => {
    let state: RolloutDetail['state'] = 'canary';
    const api = fakeManagedApi(
      {
        getRollout: async () => ({ rollout: rolloutDetail({ state, version: state === 'canary' ? 4 : 5, halted_by: state === 'halted' ? 'user-1' : null }), etag: null, serverNow: null }),
        haltRollout: async () => {
          state = 'halted';
          return { rollout: rolloutDetail({ state: 'halted', version: 5, halted_by: 'user-1' }), etag: '"5"', serverNow: null };
        },
      },
      'publisher',
    );
    const { user } = renderManaged(PATH, api);
    await user.click(await screen.findByRole('button', { name: 'Halt rollout' }));
    await user.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Halt rollout' }));
    await waitFor(() => expect(screen.getByText(/Halted by/)).toBeInTheDocument());
    expect(api.haltRollout).toHaveBeenCalledWith('csrf-1', SET_ID, ID, 4);
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('links to the activity list for a promotion that a person made, and not for one the distributor made', async () => {
    const human = renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'promoted', promoted_by: 'ada-admin' }) }, 'viewer'));
    expect(await screen.findByRole('link', { name: 'See the audit row' })).toHaveAttribute('href', '/sets/payments/activity');
    human.unmount();
    cleanup();
    renderManaged(PATH, fakeManagedApi({ getRollout: read({ state: 'promoted', promoted_by: 'system:distributor' }) }, 'viewer'));
    await screen.findByRole('heading', { name: 'Rollout of generation 5' });
    expect(screen.queryByRole('link', { name: 'See the audit row' })).toBeNull();
  });
});
