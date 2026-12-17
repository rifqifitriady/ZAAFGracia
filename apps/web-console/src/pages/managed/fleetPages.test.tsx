import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import { fakeManagedApi, node, nodesResponse, rolloutDetail, rolloutSummary } from '../../test/fakeManagedApi';
import type { NodesResponse } from '../../managed/types';
import { renderManaged } from '../../test/renderManaged';

/** A nodes answer whose summary is laid over the default one for one node (a malformed answer for the tests). */
const withSummary = (summary: unknown): NodesResponse => ({ ...nodesResponse([node('a')]), summary: summary as never });
const goodSummary = nodesResponse([node('a')]).summary;

describe('Deployment sets: fleet columns', () => {
  it('shows nodes connected of registered, the derived fleet state and the open rollout per row', async () => {
    const api = fakeManagedApi({
      listNodes: async (id) => (id.startsWith('1') ? nodesResponse([node('a'), node('b', { connected: false })]) : nodesResponse([])),
      listRollouts: async (id) => ({ items: id.startsWith('1') ? [rolloutSummary({ state: 'promoted' })] : [], next_before: null }),
    });
    renderManaged('/', api);
    const table = await screen.findByRole('table');
    const row = within(table).getByRole('link', { name: 'payments' }).closest('tr')!;
    await waitFor(() => expect(within(row).getByText('1 of 2')).toBeInTheDocument());
    expect(within(row).getByText('Stale')).toBeInTheDocument();
    expect(within(row).getByText('None open')).toBeInTheDocument();
    const other = within(table).getByRole('link', { name: 'search' }).closest('tr')!;
    // The generation column and the fleet badge both say it.
    await waitFor(() => expect(within(other).getAllByText('Nothing published')).toHaveLength(2));
    expect(within(other).getByText('0 of 0')).toBeInTheDocument();
  });

  it('reads at most two rows at a time', async () => {
    let running = 0;
    let peak = 0;
    const sets = Array.from({ length: 5 }, (_, i) => ({ id: `${i}0000000-0000-4000-8000-000000000000`, name: `s${i}`, created_at: '2026-12-01T00:00:00Z', generation: 1, draft_version: 1 }));
    const api = fakeManagedApi({
      listSets: async () => ({ items: sets }),
      listNodes: async () => {
        running += 1;
        peak = Math.max(peak, running);
        await new Promise((r) => setTimeout(r, 10));
        running -= 1;
        return nodesResponse([]);
      },
    });
    renderManaged('/', api);
    await waitFor(() => expect(api.listNodes).toHaveBeenCalledTimes(5));
    expect(peak).toBeLessThanOrEqual(2);
  });

  it('keeps every call of every row, nodes, rollouts and details together, at two in flight', async () => {
    let running = 0;
    let peak = 0;
    const slow = async <T,>(value: T) => {
      running += 1;
      peak = Math.max(peak, running);
      await new Promise((r) => setTimeout(r, 10));
      running -= 1;
      return value;
    };
    const sets = Array.from({ length: 5 }, (_, i) => ({ id: `${i}0000000-0000-4000-8000-000000000000`, name: `s${i}`, created_at: '2026-12-01T00:00:00Z', generation: 5, draft_version: 1 }));
    const api = fakeManagedApi({
      listSets: async () => ({ items: sets }),
      listNodes: async () => slow(nodesResponse([])),
      listRollouts: async () => slow({ items: [rolloutSummary({ state: 'canary' })], next_before: null }),
      getRollout: async () => slow({ rollout: rolloutDetail({ state: 'canary' }), etag: null, serverNow: null }),
    });
    renderManaged('/', api);
    await waitFor(() => expect(api.getRollout).toHaveBeenCalledTimes(5));
    expect(api.listNodes).toHaveBeenCalledTimes(5);
    expect(peak).toBe(2);
  });

  it('shows Unknown in the nodes cell, and does not fail, when the summary of the nodes answer is null', async () => {
    renderManaged('/', fakeManagedApi({ listNodes: async () => withSummary(null) }));
    const row = (await screen.findByRole('link', { name: 'payments' })).closest('tr')!;
    const cell = () => within(row).getAllByRole('cell')[4]!;
    await waitFor(() => expect(cell()).toHaveTextContent('Unknown'));
    expect(cell()).not.toHaveTextContent(/ of /);
    expect(within(row).queryByText('Active')).toBeNull();
  });

  it.each([
    ['registered is text', { ...goodSummary, registered: 'many' }],
    ['connected is null', { ...goodSummary, connected: null }],
    ['connected is negative', { ...goodSummary, connected: -1 }],
    ['connected is missing', { ...goodSummary, connected: undefined }],
  ])('shows Unknown, not a count, in the nodes cell when %s', async (_name, summary) => {
    renderManaged('/', fakeManagedApi({ listNodes: async () => withSummary(summary) }));
    const row = (await screen.findByRole('link', { name: 'payments' })).closest('tr')!;
    const cell = () => within(row).getAllByRole('cell')[4]!;
    await waitFor(() => expect(cell()).toHaveTextContent('Unknown'));
    expect(cell()).not.toHaveTextContent(/ of /);
    expect(within(row).queryByText('Active')).toBeNull();
  });

  it('shows Unknown, never a success, when the first read of a row fails', async () => {
    const api = fakeManagedApi({ listNodes: async () => Promise.reject(new ApiError(502, 'control_plane_unreachable', 'x', {})) });
    renderManaged('/', api);
    const row = (await screen.findByRole('link', { name: 'payments' })).closest('tr')!;
    await waitFor(() => expect(within(row).getByText('Status unavailable')).toBeInTheDocument());
    expect(within(row).queryByText('Active')).toBeNull();
  });
});

describe('Set overview', () => {
  it('shows Active only with the nodes-reported wording, the node counts and a link to the rollout', async () => {
    const api = fakeManagedApi({}, 'viewer');
    renderManaged('/sets/payments/', api);
    expect(await screen.findByText('Active on 2 of 2 nodes (reported by the nodes).')).toBeInTheDocument();
    expect(screen.getByText('2 registered, 2 connected, 2 on the desired revision')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'View rollout' })).toHaveAttribute('href', '/sets/payments/configuration/rollouts/33333333-3333-4333-8333-333333333333');
  });

  it('uses the rollout detail for the canary gate time', async () => {
    const api = fakeManagedApi({
      listRollouts: async () => ({ items: [rolloutSummary({ state: 'canary' })], next_before: null }),
      getRollout: async () => ({ rollout: rolloutDetail({ state: 'canary', gate_since: '2026-12-16T09:10:00Z' }), etag: '"1"', serverNow: null }),
      listNodes: async () => nodesResponse([node('a', { cohort: true, canary: true }), node('b', { active: null, converged: false })]),
    });
    renderManaged('/sets/payments/', api);
    expect(await screen.findByText(/^Canary gate open since/)).toBeInTheDocument();
    expect(api.getRollout).toHaveBeenCalled();
  });

  it('shows a problem card with the request id and Try again when the fleet cannot be read', async () => {
    const api = fakeManagedApi({ listNodes: async () => Promise.reject(new ApiError(404, 'deployment_set_not_found', 'x', { request_id: 'req-9' })) });
    renderManaged('/sets/payments/', api);
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('That deployment set does not exist, or you cannot see it.');
    expect(alert).toHaveTextContent('req-9');
    expect(within(alert).getByRole('button', { name: 'Try again' })).toBeInTheDocument();
  });

  it('says the nodes could not be read, and does not fail, when the summary of the nodes answer is null', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({ listNodes: async () => withSummary(null) }));
    expect(await screen.findByText('The nodes could not be read.')).toBeInTheDocument();
    expect(screen.queryByText(/registered, /)).toBeNull();
    expect(screen.getByRole('heading', { level: 1, name: 'payments' })).toBeInTheDocument();
    expect(screen.queryByText('Active')).toBeNull();
  });

  it.each([
    ['registered is text', { ...goodSummary, registered: 'many' }],
    ['registered is negative', { ...goodSummary, registered: -1 }],
    ['registered is null', { ...goodSummary, registered: null }],
  ])('says the nodes could not be read when %s', async (_name, summary) => {
    renderManaged('/sets/payments/', fakeManagedApi({ listNodes: async () => withSummary(summary) }));
    expect(await screen.findByText('The nodes could not be read.')).toBeInTheDocument();
    expect(screen.queryByText(/registered, /)).toBeNull();
  });

  it('shows a dash for a connected or converged count that is not a count, and keeps the registered one', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({ listNodes: async () => withSummary({ ...goodSummary, registered: 3, connected: null, converged: -1 }) }));
    expect(await screen.findByText('3 registered, — connected, — on the desired revision')).toBeInTheDocument();
  });
});
