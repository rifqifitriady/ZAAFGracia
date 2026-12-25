import { act, cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '../../api/client';
import { Aborted } from '../../managed/ManagedApi';
import { FLEET_POLL_MS } from '../../managed/useSetFleet';
import type { FleetNode, NodesResponse, NodesSummary } from '../../managed/types';
import { fakeManagedApi, node, nodesResponse, policy, rolloutSummary, SET_ID, setSummary, SHA } from '../../test/fakeManagedApi';
import { exampleDraftReads } from '../../test/exampleDraft';
import { renderManaged } from '../../test/renderManaged';
import { histogram } from './NodesPanel';

const PATH = '/sets/payments/gateways/api-gateway';
const OTHER_SHA = 'cd'.repeat(32);

/** A nodes answer whose summary is the default one for `items`, with `summary` laid over it. */
const answer = (items: FleetNode[], summary: Partial<NodesSummary> = {}, over: Partial<NodesResponse> = {}): NodesResponse => {
  const base = nodesResponse(items);
  return { ...base, summary: { ...base.summary, ...summary }, ...over };
};
/** The badges next to the page title. */
const headerBadges = () => within(screen.getByRole('heading', { level: 1 }).parentElement!);
const flag = (call: unknown[]) => (call[call.length - 1] as { poll?: boolean } | undefined)?.poll === true;

describe('Policy tab', () => {
  it('shows the soak, the staleness limit, the version and the rules read-only', async () => {
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi({ getPolicy: async () => policy({ canary_soak_seconds: 90, max_stale_seconds: 7200 }) }, 'viewer'));
    expect(await screen.findByText('90 s (1 min 30 s)')).toBeInTheDocument();
    expect(screen.getByText('7200 s (2 h)')).toBeInTheDocument();
    expect(screen.getByText('ada-admin')).toBeInTheDocument();
    expect(screen.getByText('Takes effect at the next publish or rollback.')).toBeInTheDocument();
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(screen.queryByRole('spinbutton')).toBeNull();
  });

  it('is a tab of Configuration, selected on its own page', async () => {
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi());
    expect(await screen.findByRole('tab', { name: 'Policy' })).toHaveAttribute('aria-selected', 'true');
  });

  it('says No limit for a null limit, and that a policy nobody changed shows the defaults', async () => {
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi({ getPolicy: async () => policy({ max_stale_seconds: null, updated_by: null, version: 1 }) }));
    expect(await screen.findByText('No limit')).toBeInTheDocument();
    expect(screen.getByText('Never changed: these are the defaults.')).toBeInTheDocument();
    // The time of a policy nobody changed is when it was created, not a change.
    expect(screen.queryByText('Last changed at')).toBeNull();
  });

  it('shows who changed the policy and when', async () => {
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi());
    expect(await screen.findByText('Last changed at')).toBeInTheDocument();
    expect(screen.queryByText(/Never changed/)).toBeNull();
  });

  it('disables Edit with the role it needs, and for an admin offers it enabled', async () => {
    const view = renderManaged('/sets/payments/configuration/policy', fakeManagedApi({ ...exampleDraftReads }, 'publisher'));
    const edit = await screen.findByRole('button', { name: 'Edit policy' });
    expect(edit).toHaveAttribute('aria-disabled', 'true');
    expect(edit).toHaveAccessibleDescription('Requires admin role. Your role on this set: publisher.');
    view.unmount();
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi({ ...exampleDraftReads }, 'admin'));
    const adminEdit = await screen.findByRole('button', { name: 'Edit policy' });
    expect(adminEdit).not.toHaveAttribute('aria-disabled');
    expect(adminEdit).toBeEnabled();
  });

  it('shows the control plane refusal with its request id', async () => {
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi({ getPolicy: async () => Promise.reject(new ApiError(403, 'forbidden', 'x', { required_role: 'viewer', request_id: 'rq-7' })) }));
    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Your role does not allow this. It needs the viewer role.');
    expect(alert).toHaveTextContent('rq-7');
  });

  it('reads the policy as the user, with no poll mark', async () => {
    const api = fakeManagedApi();
    renderManaged('/sets/payments/configuration/policy', api);
    await waitFor(() => expect(api.getPolicy).toHaveBeenCalled());
    expect(api.getPolicy.mock.calls.some(flag)).toBe(false);
  });

  it('shows values it cannot read as unreadable, never as a limit or as No limit', async () => {
    const bad = policy({ canary_soak_seconds: 'soon' as never, max_stale_seconds: undefined as never, version: { x: 1 } as never, updated_at: null as never });
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi({ getPolicy: async () => bad }));
    expect((await screen.findAllByText('Could not be read')).length).toBeGreaterThanOrEqual(3);
    expect(screen.queryByText('No limit')).toBeNull();
    expect(screen.queryByText(/NaN/)).toBeNull();
  });

  it('shows a number that is not a duration as unreadable', async () => {
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi({ getPolicy: async () => policy({ canary_soak_seconds: -5, max_stale_seconds: Infinity }) }));
    expect((await screen.findAllByText('Could not be read')).length).toBe(2);
  });

  it('shows what an administrator wrote as text only', async () => {
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi({ getPolicy: async () => policy({ updated_by: '<b>boss</b>‮x' }) }));
    const text = await screen.findByText('<b>boss</b>�x');
    expect(text.closest('dd')!.querySelector('b')).toBeNull();
  });

  it('does not accept an answer that is not an object', async () => {
    renderManaged('/sets/payments/configuration/policy', fakeManagedApi({ getPolicy: async () => null as never }));
    expect(await screen.findByText('The policy could not be read.')).toBeInTheDocument();
  });
});

describe('API Gateway page and nodes panel', () => {
  it('redirects Gateways to the API Gateway page', async () => {
    const { router } = renderManaged('/sets/payments/gateways', fakeManagedApi());
    expect(await screen.findByLabelText('Draft, desired and active')).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/sets/payments/gateways/api-gateway');
  });

  it('shows draft, desired and active as three columns, then the nodes', async () => {
    const api = fakeManagedApi({
      listRollouts: async () => ({ items: [rolloutSummary()], next_before: null }),
      listNodes: async () =>
        answer([node('a'), node('b', { active: { epoch: 1, generation: 4, content_sha256: SHA }, converged: false })], {
          generations: [
            { epoch: 1, generation: 5, nodes: 1 },
            { epoch: 1, generation: 4, nodes: 1 },
          ],
        }),
    });
    renderManaged(PATH, api);
    const columns = await screen.findByLabelText('Draft, desired and active');
    expect(within(columns).getByRole('heading', { name: 'Draft' })).toBeInTheDocument();
    expect(within(columns).getByRole('heading', { name: 'Desired' })).toBeInTheDocument();
    expect(within(columns).getByRole('heading', { name: 'Active' })).toBeInTheDocument();
    expect(within(columns).getByText('Draft version 3')).toBeInTheDocument();
    expect(within(columns).getByText('Generation 5')).toBeInTheDocument();
    expect(await within(columns).findByText('1 of 2 nodes on generation 5')).toBeInTheDocument();
    expect((await screen.findAllByText('Partial')).length).toBeGreaterThan(0);
    expect(within(columns).getByRole('link', { name: 'View rollout' })).toHaveAttribute('href', '/sets/payments/configuration/rollouts/33333333-3333-4333-8333-333333333333');
  });

  it('counts the nodes of the desired epoch only, and says no node runs the desired generation yet', async () => {
    const other = answer([node('a'), node('b')], { generations: [{ epoch: 2, generation: 5, nodes: 2 }] });
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => other }));
    expect(await screen.findByText('No node runs generation 5 yet.')).toBeInTheDocument();
    expect(screen.queryByText(/nodes on generation 5/)).toBeNull();
    expect(screen.queryByText('No node reports a revision.')).toBeNull();
  });

  it('says no node runs the desired generation when every node runs another one', async () => {
    const older = answer([node('a', { active: { epoch: 1, generation: 4, content_sha256: SHA }, converged: false })], { generations: [{ epoch: 1, generation: 4, nodes: 1 }] });
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => older }));
    expect(await screen.findByText('No node runs generation 5 yet.')).toBeInTheDocument();
    expect(screen.queryByText('No node reports a revision.')).toBeNull();
  });

  it('says no node reports a revision only when no node has an active revision at all', async () => {
    const none = answer([node('a', { active: null, converged: false })], { generations: [{ epoch: null, generation: null, nodes: 1 }] });
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => none }));
    expect(await screen.findByText('No node reports a revision.')).toBeInTheDocument();
    expect(screen.queryByText(/No node runs generation/)).toBeNull();
  });

  it('says no node reports a revision when no node is registered', async () => {
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => answer([], { generations: [] }) }));
    expect(await screen.findByText('No node reports a revision.')).toBeInTheDocument();
  });

  it('says no node reports a revision when none is registered, even if the histogram names a generation', async () => {
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => answer([], { generations: [{ epoch: 1, generation: 4, nodes: 2 }] }) }));
    expect(await screen.findByText('No node reports a revision.')).toBeInTheDocument();
    expect(screen.queryByText(/No node runs generation/)).toBeNull();
  });

  it('does not say who runs what when the generations of the summary are not a list', async () => {
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => answer([node('a')], { generations: 'x' as never }) }));
    const columns = await screen.findByLabelText('Draft, desired and active');
    expect(await within(columns).findByText('Not known: the nodes could not be read.')).toBeInTheDocument();
  });

  it('does not take a set answer without a text id for the set', async () => {
    const api = fakeManagedApi({ getSet: async () => ({ generation: 7, draft_version: 9 }) as never });
    renderManaged(PATH, api);
    const columns = await screen.findByLabelText('Draft, desired and active');
    await waitFor(() => expect(api.getSet).toHaveBeenCalled());
    await waitFor(() => expect(api.listNodes).toHaveBeenCalled());
    await act(async () => undefined);
    expect(within(columns).getByText('Draft version 3')).toBeInTheDocument();
    expect(within(columns).getByText('Generation 5')).toBeInTheDocument();
    expect(api.listNodes.mock.calls.every((call) => call[0] === SET_ID)).toBe(true);
    expect(api.listRollouts.mock.calls.every((call) => call[0] === SET_ID)).toBe(true);
  });

  it('says the nodes could not be read, not that none reports a revision, while nothing was read', async () => {
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => Promise.reject(new ApiError(502, 'control_plane_unreachable', 'x', {})) }));
    const columns = await screen.findByLabelText('Draft, desired and active');
    expect(await within(columns).findByText('Not known: the nodes could not be read.')).toBeInTheDocument();
    expect(within(columns).queryByText('No node reports a revision.')).toBeNull();
  });

  it('says nothing is published for a set without a revision', async () => {
    const empty = setSummary({ generation: 0, draft_version: 0 });
    renderManaged(PATH, fakeManagedApi({ listSets: async () => ({ items: [empty] }), getSet: async () => empty, listNodes: async () => answer([], {}, { desired: { set_id: SET_ID, epoch: 1, generation: 0, content_sha256: null } }) }));
    const columns = await screen.findByLabelText('Draft, desired and active');
    expect(within(columns).getByText('Nothing published')).toBeInTheDocument();
    expect(within(columns).getByText('Draft version 0')).toBeInTheDocument();
  });

  it('lists every node field, with text for state, and never calls a disconnected node converged', async () => {
    const api = fakeManagedApi({
      listNodes: async () =>
        nodesResponse([
          node('n1', { canary: true, cohort: true, description: 'edge <b>one</b>' }),
          node('n2', { connected: false, last_seen_at: '2026-12-16T08:00:00Z', converged: true }),
          node('n3', { connected_at: null, last_seen_at: null, connected: false, active: null, converged: false, last_result: null }),
          node('n4', {
            compatibility: 'incompatible',
            missing_capabilities: ['managed_staleness'],
            last_result: { status: 'nack', epoch: 1, generation: 5, at: '2026-12-16T11:00:00Z', errors: [{ code: 'SCHEMA_INVALID', pointer: '', message: '<img src=x onerror=1>' }] },
          }),
          node('n5', { certificate: { serial: '09', not_after: '2020-01-01T00:00:00Z' }, stale_after: '2026-12-16T13:00:00Z' }),
        ]),
    });
    const { container } = renderManaged(PATH, api);
    const table = await screen.findByRole('table', { name: 'Nodes of this deployment set' });
    const row = (id: string) => within(table).getByText(id, { selector: 'code' }).closest('tr')!;
    expect(within(row('n1')).getByText('Canary')).toBeInTheDocument();
    expect(within(row('n1')).getByText('In the rollout cohort')).toBeInTheDocument();
    expect(within(row('n1')).getByText('edge <b>one</b>')).toBeInTheDocument();
    expect(within(row('n1')).getByText('Connected')).toBeInTheDocument();
    expect(within(row('n1')).getByText('Converged')).toBeInTheDocument();
    expect(within(row('n1')).getByText('Compatible')).toBeInTheDocument();
    expect(within(row('n1')).getByText('1.0.0', { selector: 'code' })).toBeInTheDocument();
    expect(within(row('n2')).getByText(/^Disconnected since/)).toBeInTheDocument();
    expect(within(row('n2')).getByText('Not converged')).toBeInTheDocument();
    expect(within(row('n3')).getByText('Never connected')).toBeInTheDocument();
    expect(within(row('n3')).getByText('No result yet')).toBeInTheDocument();
    expect(within(row('n3')).getByText('Not converged')).toBeInTheDocument();
    expect(within(row('n4')).getByText('Incompatible')).toBeInTheDocument();
    expect(within(row('n4')).getByText('Missing: managed_staleness')).toBeInTheDocument();
    expect(within(row('n4')).getByText('SCHEMA_INVALID')).toBeInTheDocument();
    expect(within(row('n4')).getByText('NACK')).toBeInTheDocument();
    expect(within(row('n5')).getByText('Expired')).toBeInTheDocument();
    expect(within(row('n5')).getByText("Estimate; the node's own clock decides.")).toBeInTheDocument();
    expect(within(row('n1')).queryByText('Expired')).toBeNull();
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(container.querySelector('b')).toBeNull();
  });

  it('marks a node converged only when it is connected and its active revision is its desired one', async () => {
    const same = { epoch: 1, generation: 5, content_sha256: SHA };
    const api = fakeManagedApi({
      listNodes: async () =>
        nodesResponse([
          node('ok', { converged: true }),
          node('flag-only', { converged: true, active: { ...same, generation: 4 } }),
          node('hash', { converged: true, active: { ...same, content_sha256: OTHER_SHA } }),
          node('epoch', { converged: true, active: { ...same, epoch: 2 } }),
          node('no-desired', { converged: true, desired: null }),
          node('no-active', { converged: true, active: null }),
          node('down', { converged: true, connected: false }),
          node('claims-not', { converged: false }),
        ]),
    });
    renderManaged(PATH, api);
    const table = await screen.findByRole('table', { name: 'Nodes of this deployment set' });
    const mark = (id: string) => within(within(table).getByText(id, { selector: 'code' }).closest('tr')!).queryByText('Converged') !== null;
    expect(mark('ok')).toBe(true);
    for (const id of ['flag-only', 'hash', 'epoch', 'no-desired', 'no-active', 'down', 'claims-not']) expect(mark(id)).toBe(false);
  });

  it('shows the active and the desired generation with their epoch, and a dash for none', async () => {
    const api = fakeManagedApi({
      listNodes: async () => nodesResponse([node('a', { active: { epoch: 2, generation: 4, content_sha256: SHA }, desired: { epoch: 2, generation: 6, content_sha256: SHA } }), node('b', { active: null, desired: null })]),
    });
    renderManaged(PATH, api);
    const table = await screen.findByRole('table', { name: 'Nodes of this deployment set' });
    const a = within(table).getByText('a', { selector: 'code' }).closest('tr')!;
    expect(within(a).getByText('4 (epoch 2)')).toBeInTheDocument();
    expect(within(a).getByText('6 (epoch 2)')).toBeInTheDocument();
    const b = within(table).getByText('b', { selector: 'code' }).closest('tr')!;
    expect(within(b).getAllByText('None').length).toBeGreaterThanOrEqual(2);
  });

  it('says how nodes are registered when there are none', async () => {
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => nodesResponse([]) }));
    expect(await screen.findByText('No node is registered for this set.')).toBeInTheDocument();
    expect(screen.getByText(/registered by a global administrator through the control-plane API/)).toBeInTheDocument();
  });

  it('shows the summary line, with the refused nodes, and the open rollout with its cohort', async () => {
    const response = answer(
      [node('a', { cohort: true }), node('b')],
      { registered: 7, connected: 6, converged: 5, nacked: 2, cohort: 1 },
      { rollout: { id: '33333333-3333-4333-8333-333333333333', state: 'canary', mode: 'canary', target_generation: 5, baseline_generation: 4 } },
    );
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => response }));
    expect(await screen.findByText('7 registered, 6 connected, 5 converged, 2 refused')).toBeInTheDocument();
    expect(screen.getByText('Rollout 33333333-3333-4333-8333-333333333333: canary, 1 canary node')).toBeInTheDocument();
  });

  it('shows the generations as a list with text, newest first and the nodes without a revision last', async () => {
    const response = answer([node('a'), node('b'), node('c')], {
      generations: [
        { epoch: null, generation: null, nodes: 1 },
        { epoch: 1, generation: 4, nodes: 1 },
        { epoch: 1, generation: 5, nodes: 1 },
      ],
    });
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => response }));
    const list = await screen.findByRole('list', { name: 'Nodes by active generation' });
    expect(within(list).getAllByRole('listitem').map((li) => li.textContent)).toEqual(['Generation 51', 'Generation 41', 'No revision reported1']);
  });

  it('loads further pages with the after cursor and says how many it shows', async () => {
    const first = Array.from({ length: 2 }, (_, i) => node(`a${i}`));
    const api = fakeManagedApi({
      listNodes: async (_id, paging) =>
        paging?.after === 'a1'
          ? answer([node('b0')], { registered: 3, connected: 3, converged: 3 })
          : answer(first, { registered: 3, connected: 3, converged: 3 }, { next_after: paging?.limit === 100 ? 'a1' : null }),
    });
    const { user } = renderManaged(PATH, api);
    expect(await screen.findByText('Showing 2 of 3')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Load more' }));
    await waitFor(() => expect(screen.getByText('b0', { selector: 'code' })).toBeInTheDocument());
    // Every node is shown: nothing is said about "showing" any more.
    expect(screen.queryByText(/^Showing/)).toBeNull();
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
    expect(api.listNodes).toHaveBeenCalledWith(expect.any(String), { after: 'a1', limit: 100 }, { signal: expect.any(AbortSignal) });
  });

  it('ends the list when a page brings back the cursor it was asked for', async () => {
    const api = fakeManagedApi({
      listNodes: async (_id, paging) => answer([node(paging?.after ? 'b0' : 'a0')], { registered: 5, connected: 5, converged: 5 }, { next_after: paging?.limit === 100 ? 'a0' : null }),
    });
    const { user } = renderManaged(PATH, api);
    await user.click(await screen.findByRole('button', { name: 'Load more' }));
    await screen.findByText('b0', { selector: 'code' });
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
    expect(screen.getByText('Showing 2 of 5')).toBeInTheDocument();
  });

  it('shows a first page of 100 even when the badge reads every node, 500 a page', async () => {
    const all = Array.from({ length: 3 }, (_, i) => node(`n${i}`));
    const api = fakeManagedApi({
      listNodes: async (_id, paging) =>
        paging?.limit === 100 ? answer(all.slice(0, 2), { registered: 3, connected: 3, converged: 3 }, { next_after: 'n1' }) : answer(all, { registered: 3, connected: 3, converged: 3 }),
      listRollouts: async () => ({ items: [rolloutSummary()], next_before: null }),
    });
    renderManaged(PATH, api);
    expect(await screen.findByText('Showing 2 of 3')).toBeInTheDocument();
    // The badge read the whole list and found every node on the target: Active, not "only some are loaded".
    await waitFor(() => expect(headerBadges().getByText('Active')).toBeInTheDocument());
    expect(api.listNodes).toHaveBeenCalledWith(expect.any(String), { limit: 100 }, expect.anything());
    expect(api.listNodes).toHaveBeenCalledWith(expect.any(String), { limit: 500 }, expect.anything());
  });

  it('gives Unknown, never Active, when the badge could not read every page', async () => {
    const api = fakeManagedApi({
      listNodes: async (_id, paging) => {
        const two = [node('a'), node('b')];
        const summary = { registered: 3, connected: 3, converged: 3, generations: [{ epoch: 1, generation: 5, nodes: 3 }] };
        if (paging?.limit === 100) return answer(two, summary, { next_after: 'b' });
        // The cursor does not advance: the pages are not one list.
        return paging?.after ? answer([node('c')], summary, { next_after: paging.after }) : answer(two, summary, { next_after: 'b' });
      },
      listRollouts: async () => ({ items: [rolloutSummary()], next_before: null }),
    });
    renderManaged(PATH, api);
    expect(await screen.findByText('Showing 2 of 3')).toBeInTheDocument();
    await waitFor(() => expect(headerBadges().getByText('Status unavailable')).toBeInTheDocument());
    expect(headerBadges().queryByText('Active')).toBeNull();
  });

  it('keeps the rows and shows the problem when a further page fails', async () => {
    const api = fakeManagedApi({
      listNodes: async (_id, paging) => {
        if (paging?.after) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return answer([node('a0')], { registered: 2, connected: 2, converged: 2 }, { next_after: 'a0' });
      },
    });
    const { user } = renderManaged(PATH, api);
    await user.click(await screen.findByRole('button', { name: 'Load more' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The control plane is not reachable.');
    expect(screen.getByText('a0', { selector: 'code' })).toBeInTheDocument();
    // The button stays, so the page can be asked for again.
    expect(screen.getByRole('button', { name: 'Load more' })).toBeInTheDocument();
  });

  it('does not repeat a node a later page brings again', async () => {
    const api = fakeManagedApi({
      listNodes: async (_id, paging) =>
        paging?.after ? answer([node('a0'), node('b0')], { registered: 2, connected: 2, converged: 2 }) : answer([node('a0')], { registered: 2, connected: 2, converged: 2 }, { next_after: paging?.limit === 100 ? 'a0' : null }),
    });
    const { user } = renderManaged(PATH, api);
    await user.click(await screen.findByRole('button', { name: 'Load more' }));
    await screen.findByText('b0', { selector: 'code' });
    expect(screen.getAllByText('a0', { selector: 'code' })).toHaveLength(1);
  });

  it('puts the generations histogram with the unreported nodes last, as text', () => {
    const response = answer([], {
      registered: 4,
      connected: 4,
      converged: 1,
      generations: [
        { epoch: null, generation: null, nodes: 1 },
        { epoch: 1, generation: 4, nodes: 1 },
        { epoch: 1, generation: 5, nodes: 2 },
      ],
    });
    expect(histogram(response)).toEqual([
      { label: 'Generation 5', value: 2 },
      { label: 'Generation 4', value: 1 },
      { label: 'No revision reported', value: 1 },
    ]);
  });

  it('sorts by the generation as a number, and names the epoch only when one generation has two', () => {
    const response = answer([], {
      generations: [
        { epoch: 1, generation: 9, nodes: 1 },
        { epoch: 1, generation: 10, nodes: 2 },
        { epoch: 2, generation: 10, nodes: 3 },
        { epoch: null, generation: null, nodes: 4 },
        { epoch: null, generation: null, nodes: 5 },
      ],
    });
    expect(histogram(response)).toEqual([
      { label: 'Generation 10 (epoch 2)', value: 3 },
      { label: 'Generation 10 (epoch 1)', value: 2 },
      { label: 'Generation 9', value: 1 },
      { label: 'No revision reported', value: 9 },
    ]);
  });

  it('skips histogram entries that are not counts, and has none when the list is not a list', () => {
    const response = answer([], {
      generations: [null, 'x', { epoch: 1, generation: 'five', nodes: 1 }, { epoch: 1, generation: 5, nodes: -2 }, { epoch: 1, generation: 5, nodes: 2 }] as never,
    });
    expect(histogram(response)).toEqual([{ label: 'Generation 5', value: 2 }]);
    expect(histogram(answer([], { generations: 'none' as never }))).toEqual([]);
    expect(histogram(null as never)).toEqual([]);
  });

  it('shows a problem card when the nodes cannot be read', async () => {
    renderManaged(PATH, fakeManagedApi({ listNodes: async () => Promise.reject(new ApiError(404, 'deployment_set_not_found', 'x', {})) }));
    expect(await screen.findByRole('alert')).toHaveTextContent('That deployment set does not exist, or you cannot see it.');
    cleanup();
  });

  it('retries a failed first read as the user', async () => {
    let fail = true;
    const api = fakeManagedApi({
      listNodes: async () => {
        if (fail) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return nodesResponse([node('late')]);
      },
    });
    const { user } = renderManaged(PATH, api);
    const retry = await screen.findByRole('button', { name: 'Try again' });
    fail = false;
    await user.click(retry);
    expect(await screen.findByText('late', { selector: 'code' })).toBeInTheDocument();
    expect(api.listNodes.mock.calls.filter((c) => c[1]?.limit === 100).some(flag)).toBe(false);
  });
});

describe('Nodes panel: text from the nodes and answers that are not what they should be', () => {
  it('shows what a node supplied as text only, cleaned and cut, in every field', async () => {
    const hostile = '<img src=x onerror=alert(1)> javascript:alert(1)';
    const bidi = String.fromCharCode(0x202e);
    const long = `${bidi}${'z'.repeat(700)}`;
    const api = fakeManagedApi({
      listNodes: async () =>
        nodesResponse([
          node(`<b>id</b>${bidi}x`, {
            description: `${hostile}${bidi}d`,
            runtime_version: `<i>v</i>${bidi}r`,
            compatibility: 'incompatible',
            missing_capabilities: [`<u>cap</u>${bidi}c`],
            last_result: { status: 'nack', epoch: 1, generation: 5, at: null, errors: [{ code: `<s>CODE</s>${bidi}e`, pointer: '', message: long }] },
          }),
        ]),
    });
    const { container } = renderManaged(PATH, api);
    await screen.findByRole('table', { name: 'Nodes of this deployment set' });
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(container.querySelector('a[href^="javascript"]')).toBeNull();
    for (const tag of ['b', 'i', 'u', 's']) expect(container.querySelector(tag)).toBeNull();
    expect(screen.getByText('<b>id</b>\ufffdx', { selector: 'code' })).toBeInTheDocument();
    expect(screen.getByText(`${hostile}\ufffdd`)).toBeInTheDocument();
    expect(screen.getByText('<i>v</i>\ufffdr', { selector: 'code' })).toBeInTheDocument();
    expect(screen.getByText('Missing: <u>cap</u>\ufffdc')).toBeInTheDocument();
    expect(screen.getByText('<s>CODE</s>\ufffde', { selector: 'code' })).toBeInTheDocument();
    expect(screen.getByText(`\ufffd${'z'.repeat(511)}…`)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Show all' })).toBeInTheDocument();
    expect(container.textContent).not.toContain(bidi);
  });

  it('shows a node with fields of the wrong kind as text and does not crash', async () => {
    const api = fakeManagedApi({
      listNodes: async () =>
        nodesResponse([
          node('odd', {
            active: 'running' as never,
            desired: { epoch: 1, generation: '<i>g</i>' as never, content_sha256: SHA },
            certificate: null as never,
            missing_capabilities: 'all' as never,
            compatibility: 'incompatible',
            last_result: { status: 'maybe' as never, epoch: null, generation: { x: 1 } as never, at: 7 as never, errors: 'broken' as never },
            stale_after: 12 as never,
            last_seen_at: { y: 1 } as never,
            connected: 'yes' as never,
          }),
        ]),
    });
    const { container } = renderManaged(PATH, api);
    const table = await screen.findByRole('table', { name: 'Nodes of this deployment set' });
    const row = within(table).getByText('odd', { selector: 'code' }).closest('tr')!;
    expect(container.querySelector('i')).toBeNull();
    // A truthy string is not "connected", and nothing here is a success.
    expect(within(row).queryByText('Connected')).toBeNull();
    expect(within(row).queryByText('Converged')).toBeNull();
    expect(within(row).queryByText('ACK')).toBeNull();
  });

  it('skips a node entry that is not an object, and an entry without a node id', async () => {
    const api = fakeManagedApi({ listNodes: async () => ({ ...nodesResponse([node('ok')]), items: [null, 5, 'x', { description: 'no id' }, node('ok')] as never }) });
    renderManaged(PATH, api);
    const table = await screen.findByRole('table', { name: 'Nodes of this deployment set' });
    expect(within(table).getAllByRole('row')).toHaveLength(2);
    expect(within(table).getByText('ok', { selector: 'code' })).toBeInTheDocument();
  });

  it.each([
    ['items that are not a list', { items: 'nope' }],
    ['a summary that is not an object', { summary: null }],
    ['an answer that is not an object', null],
  ])('says the nodes could not be read for %s', async (_name, broken) => {
    const api = fakeManagedApi({ listNodes: async () => (broken === null ? (null as never) : ({ ...nodesResponse([node('a')]), ...broken } as never)) });
    renderManaged(PATH, api);
    expect(await screen.findByText('The nodes could not be read.')).toBeInTheDocument();
    expect(screen.queryByRole('table', { name: 'Nodes of this deployment set' })).toBeNull();
    expect(screen.queryByText('No node is registered for this set.')).toBeNull();
    // The page and its header are still there, with a badge that is not a success.
    expect(screen.getByLabelText('Draft, desired and active')).toBeInTheDocument();
    expect(headerBadges().queryByText('Active')).toBeNull();
  });

  it.each([
    ['text', 'many'],
    ['negative', -1],
    ['missing', undefined],
    ['null', null],
  ])('says the nodes could not be read when the registered count is %s', async (_name, registered) => {
    const api = fakeManagedApi({ listNodes: async () => answer([node('a')], { registered: registered as never }) });
    renderManaged(PATH, api);
    expect(await screen.findByText('The nodes could not be read.')).toBeInTheDocument();
    expect(screen.queryByText(/registered, /)).toBeNull();
  });

  it.each([
    ['null', null],
    ['negative', -1],
    ['missing', undefined],
    ['text', '7'],
  ])('shows a dash for a connected, converged and refused count that is %s, never a number', async (_name, value) => {
    const api = fakeManagedApi({ listNodes: async () => answer([node('a')], { connected: value as never, converged: value as never, nacked: value as never }) });
    renderManaged(PATH, api);
    const panel = await screen.findByRole('region', { name: 'Nodes' });
    expect(await within(panel).findByText('1 registered, — connected, — converged, — refused')).toBeInTheDocument();
  });
});

describe('Nodes panel: polling', () => {
  beforeEach(() => vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] }));
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });
  const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));
  const panelCalls = (api: { listNodes: { mock: { calls: unknown[][] } } }) => api.listNodes.mock.calls.filter((c) => (c[1] as { limit?: number } | undefined)?.limit === 100);

  it('reads the first page as the user, polls it with the mark, and a Load more is the user\'s own read', async () => {
    const api = fakeManagedApi({
      listNodes: async (_id, paging) => (paging?.after ? answer([node('b0')], { registered: 2 }) : answer([node('a0')], { registered: 2 }, { next_after: paging?.limit === 100 ? 'a0' : null })),
    });
    renderManaged(PATH, api);
    await tick(0);
    expect(panelCalls(api).map(flag)).toEqual([false]);
    await tick(FLEET_POLL_MS);
    expect(panelCalls(api).map(flag)).toEqual([false, true]);
    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    await tick(0);
    const more = panelCalls(api).filter((c) => (c[1] as { after?: string }).after === 'a0');
    expect(more).toHaveLength(1);
    // The options carry the signal and no poll mark.
    expect(more[0]).toHaveLength(3);
    expect(more[0]![2]).toEqual({ signal: expect.any(AbortSignal) });
    expect(screen.getByText('b0', { selector: 'code' })).toBeInTheDocument();
  });

  it('cancels a Load more that is still out when the panel is refreshed or goes away, and shows no error for it', async () => {
    const signals: AbortSignal[] = [];
    const api = fakeManagedApi({
      listNodes: async (_id, paging, read) => {
        if (!paging?.after || paging.limit !== 100) return answer([node('a0')], { registered: 2 }, { next_after: paging?.limit === 100 ? 'a0' : null });
        signals.push(read!.signal!);
        return new Promise<never>((_, reject) => read!.signal!.addEventListener('abort', () => reject(new Aborted())));
      },
    });
    const view = renderManaged(PATH, api);
    await tick(0);
    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    await tick(0);
    expect(signals).toHaveLength(1);
    expect(signals[0]!.aborted).toBe(false);
    fireEvent.click(within(screen.getByRole('region', { name: 'Nodes' })).getByRole('button', { name: 'Refresh' }));
    await tick(0);
    expect(signals[0]!.aborted).toBe(true);
    expect(screen.queryByRole('alert')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    await tick(0);
    expect(signals).toHaveLength(2);
    view.unmount();
    expect(signals[1]!.aborted).toBe(true);
  });

  it('reads the first page again on Refresh as the user, and drops the pages it had loaded', async () => {
    const api = fakeManagedApi({
      listNodes: async (_id, paging) => (paging?.after ? answer([node('b0')], { registered: 2 }) : answer([node('a0')], { registered: 2 }, { next_after: paging?.limit === 100 ? 'a0' : null })),
    });
    renderManaged(PATH, api);
    await tick(0);
    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    await tick(0);
    expect(screen.getByText('b0', { selector: 'code' })).toBeInTheDocument();
    fireEvent.click(within(screen.getByRole('region', { name: 'Nodes' })).getByRole('button', { name: 'Refresh' }));
    await tick(0);
    expect(panelCalls(api).filter((c) => !(c[1] as { after?: string }).after).map(flag)).toEqual([false, false]);
    expect(screen.queryByText('b0', { selector: 'code' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Load more' })).toBeInTheDocument();
  });

  it('says the rows beyond the first page were read at an earlier time', async () => {
    const api = fakeManagedApi({
      listNodes: async (_id, paging) => (paging?.after ? answer([node('b0')], { registered: 2 }) : answer([node('a0')], { registered: 2 }, { next_after: paging?.limit === 100 ? 'a0' : null })),
    });
    renderManaged(PATH, api);
    await tick(0);
    expect(screen.queryByText(/Rows after the first page/)).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Load more' }));
    await tick(0);
    expect(screen.getByText(/^Rows after the first page were read from /)).toBeInTheDocument();
  });

  it('keeps the rows and says "as of" when the nodes stop answering', async () => {
    let down = false;
    const api = fakeManagedApi({
      listNodes: async (_id, paging) => {
        if (down && paging?.limit === 100) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return nodesResponse([node('keep')]);
      },
    });
    renderManaged(PATH, api);
    await tick(0);
    down = true;
    await tick(FLEET_POLL_MS);
    const panel = screen.getByRole('region', { name: 'Nodes' });
    expect(within(panel).getByText('keep', { selector: 'code' })).toBeInTheDocument();
    expect(within(panel).getByText(/^As of/)).toBeInTheDocument();
  });

  it('restarts quietly, as a poll, when someone else publishes a newer generation', async () => {
    let live = 5;
    const api = fakeManagedApi({
      getSet: async () => setSummary({ generation: live }),
      listNodes: async () => nodesResponse([node('a')]),
    });
    renderManaged(PATH, api);
    await tick(0);
    live = 6;
    await tick(FLEET_POLL_MS);
    await tick(0);
    // The first load is the user's; the tick and the restart that the new generation causes are polls.
    expect(panelCalls(api).map(flag)).toEqual([false, true, true]);
  });
});

describe('Policy tab: polling', () => {
  beforeEach(() => vi.useFakeTimers({ toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] }));
  afterEach(() => {
    vi.useRealTimers();
    vi.restoreAllMocks();
  });
  const tick = (ms: number) => act(async () => void (await vi.advanceTimersByTimeAsync(ms)));

  it('reads the policy as the user on opening, and every tick after it carries the poll mark', async () => {
    const api = fakeManagedApi();
    renderManaged('/sets/payments/configuration/policy', api);
    await tick(0);
    expect(api.getPolicy.mock.calls.map(flag)).toEqual([false]);
    await tick(60_000);
    expect(api.getPolicy.mock.calls.map(flag)).toEqual([false, true]);
    await tick(60_000);
    expect(api.getPolicy.mock.calls.map(flag)).toEqual([false, true, true]);
  });

  it('reads the policy again on Try again as the user', async () => {
    let down = true;
    const api = fakeManagedApi({
      getPolicy: async () => {
        if (down) throw new ApiError(503, 'database_unavailable', 'x', {});
        return policy();
      },
    });
    renderManaged('/sets/payments/configuration/policy', api);
    await tick(0);
    down = false;
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    await tick(0);
    expect(api.getPolicy.mock.calls.map(flag)).toEqual([false, false]);
  });
});
