import { act, cleanup, screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { ApiError } from '../../api/client';
import { managedStrings } from '../../i18n/managed';
import { opsStrings } from '../../i18n/managedOps';
import type { ManagedApi } from '../../managed/ManagedApi';
import { fakeManagedApi, nodesResponse, revision, SET_ID, setSummary } from '../../test/fakeManagedApi';
import { exampleDraftReads } from '../../test/exampleDraft';
import { renderManaged } from '../../test/renderManaged';

const doc = (routes: { id: string }[], extra: Record<string, unknown> = {}) => ({
  apiVersion: 'v1',
  kind: 'GatewayConfig',
  metadata: { name: 'x' },
  spec: { listeners: [{ id: 'http' }], routes, backends: [{ id: 'api', password: 'hunter2' }], policies: [], plugins: [], ...extra },
});

/** What the control plane says is the set's desired revision: generation 5 with the content hash of `revision(5)`. */
const desired = (over: Partial<{ epoch: number; generation: number; content_sha256: string | null }> = {}) => ({
  set_id: SET_ID,
  epoch: 1,
  generation: 5,
  content_sha256: revision(5).content_sha256 as string | null,
  ...over,
});
const nodesWith = (over: Parameters<typeof desired>[0] = {}): Partial<ManagedApi> => ({
  listNodes: async () => nodesResponse([], { desired: desired(over) }),
});

const flag = (call: unknown[]) => (call[call.length - 1] as { poll?: boolean } | undefined)?.poll === true;

describe('Configuration tabs', () => {
  it('opens on Review & publish and moves between tabs as routes', async () => {
    const { user, router } = renderManaged('/sets/payments/configuration', fakeManagedApi({ ...exampleDraftReads }, 'publisher'));
    expect(await screen.findByRole('tab', { name: 'Review & publish', selected: true })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/sets/payments/configuration/review');
    expect(await screen.findByRole('button', { name: 'Publish this draft' })).toBeInTheDocument();
    await user.click(screen.getByRole('tab', { name: 'Revisions' }));
    expect(router.state.location.pathname).toBe('/sets/payments/configuration/revisions');
    expect(await screen.findByRole('table', { name: 'Revisions, newest first' })).toBeInTheDocument();
    await user.click(screen.getByRole('tab', { name: 'Review & publish' }));
    expect(router.state.location.pathname).toBe('/sets/payments/configuration/review');
  });

  it('keeps every tab pointing at a panel that exists after the tab changes', async () => {
    const { user } = renderManaged('/sets/payments/configuration', fakeManagedApi({ ...exampleDraftReads }, 'publisher'));
    await screen.findByRole('tab', { name: 'Review & publish', selected: true });
    await user.click(screen.getByRole('tab', { name: 'Revisions' }));
    const tab = await screen.findByRole('tab', { name: 'Revisions', selected: true });
    const panel = await screen.findByRole('tabpanel', { name: 'Revisions' });
    expect(tab.getAttribute('aria-controls')).toBe(panel.id);
  });

  it('keeps the Revisions tab selected on a revision, and gives a role below publisher the reason on the publish button', async () => {
    renderManaged('/sets/payments/configuration/revisions/4', fakeManagedApi({}, 'viewer'));
    expect(await screen.findByRole('tab', { name: 'Revisions', selected: true })).toBeInTheDocument();
    cleanup();
    renderManaged('/sets/payments/configuration/review', fakeManagedApi({}, 'viewer'));
    const buttons = await screen.findAllByRole('button', { name: 'Publish' });
    expect(buttons.every((b) => b.getAttribute('aria-disabled') === 'true')).toBe(true);
    expect(buttons.some((b) => b.getAttribute('aria-describedby') !== null)).toBe(true);
    expect(screen.getAllByText('Requires publisher role. Your role on this set: viewer.').length).toBeGreaterThan(0);
  });

  it('reads the draft for the Review tab, and no list of revisions', async () => {
    const api = fakeManagedApi({ ...exampleDraftReads }, 'publisher');
    renderManaged('/sets/payments/configuration/review', api);
    await screen.findByRole('tab', { name: 'Review & publish', selected: true });
    await waitFor(() => expect(api.getDraft).toHaveBeenCalled());
    expect(api.listRevisions).not.toHaveBeenCalled();
  });
});

describe('Revisions tab', () => {
  it('lists revisions newest first with kind, who, hash and staleness limit, and marks the current one', async () => {
    const api = fakeManagedApi({
      ...nodesWith(),
      listRevisions: async () => ({
        items: [revision(5, { kind: 'rollback', rollback_of: 3, max_stale_seconds: 3600 }), revision(4)],
        next_before: null,
      }),
    });
    renderManaged('/sets/payments/configuration/revisions', api);
    const table = await screen.findByRole('table', { name: 'Revisions, newest first' });
    await waitFor(() => expect(within(within(table).getAllByRole('row')[1]!).getByText('(Current)', { exact: false })).toBeInTheDocument());
    const rows = within(table).getAllByRole('row');
    expect(within(rows[1]!).getByText(/Rollback · Rollback of generation 3/)).toBeInTheDocument();
    expect(within(rows[1]!).getByText('1 h')).toBeInTheDocument();
    expect(within(rows[1]!).getByText('0505050505050505'.slice(0, 12))).toBeInTheDocument();
    expect(within(rows[2]!).queryByText('(Current)', { exact: false })).toBeNull();
    expect(within(rows[2]!).getByText('No limit')).toBeInTheDocument();
    expect(within(rows[2]!).getByRole('link', { name: 'Open revision 4' })).toHaveAttribute('href', '/sets/payments/configuration/revisions/4');
    expect(api.listRevisions).toHaveBeenCalledWith(expect.any(String), { before: undefined, limit: 50 }, { signal: expect.any(AbortSignal) });
  });

  describe('the Current mark needs the generation and the content hash to agree with what the control plane says is desired', () => {
    const current = async (apiOver: Partial<ManagedApi>) => {
      const api = fakeManagedApi({ listRevisions: async () => ({ items: [revision(5), revision(4)], next_before: null }), ...apiOver });
      renderManaged('/sets/payments/configuration/revisions', api);
      const table = await screen.findByRole('table');
      await waitFor(() => {
        expect(api.getSet).toHaveBeenCalled();
        expect(api.listNodes).toHaveBeenCalled();
      });
      // The fake answers in microtasks: this is long enough for both answers to have been applied.
      await act(async () => void (await new Promise((resolve) => setTimeout(resolve, 30))));
      return within(table).queryAllByText('(Current)', { exact: false });
    };

    it('marks the revision when generation and hash agree', async () => {
      expect(await current(nodesWith())).toHaveLength(1);
    });

    it('does not mark a revision with the right generation and another content hash', async () => {
      expect(await current(nodesWith({ content_sha256: 'ee'.repeat(32) }))).toHaveLength(0);
    });

    it('does not mark the revision when the desired generation is another one', async () => {
      expect(await current(nodesWith({ generation: 6 }))).toHaveLength(0);
    });

    it('does not mark the revision when the set has moved on to a newer generation', async () => {
      expect(await current({ ...nodesWith(), getSet: async () => setSummary({ generation: 6 }) })).toHaveLength(0);
    });

    it('does not mark anything when nothing is published (a null hash) or the control plane cannot say', async () => {
      expect(await current(nodesWith({ content_sha256: null }))).toHaveLength(0);
      cleanup();
      expect(await current({ listNodes: async () => Promise.reject(new ApiError(502, 'control_plane_unreachable', 'x', {})) })).toHaveLength(0);
      cleanup();
      // The first read of the set is the draft boundary's, which must succeed for the page to open at all.
      let reads = 0;
      const getSet = async () => {
        reads += 1;
        if (reads > 1) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return setSummary();
      };
      expect(await current({ ...nodesWith(), getSet })).toHaveLength(0);
    });

    it('does not mark a revision when the list shows a newer one than the current read knows about', async () => {
      expect(await current({ ...nodesWith(), listRevisions: async () => ({ items: [revision(6), revision(5)], next_before: null }) })).toHaveLength(0);
    });

    it('removes the mark when a Refresh of the current read fails, and brings it back when it answers', async () => {
      let failing = false;
      const api = fakeManagedApi({
        ...nodesWith(),
        getSet: async () => {
          if (failing) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
          return setSummary({ generation: 5 });
        },
      });
      const { user } = renderManaged('/sets/payments/configuration/revisions', api);
      await waitFor(() => expect(screen.getAllByText('(Current)', { exact: false })).toHaveLength(1));
      failing = true;
      await user.click(screen.getByRole('button', { name: 'Refresh' }));
      await waitFor(() => expect(api.getSet).toHaveBeenCalledTimes(3));
      await act(async () => void (await new Promise((resolve) => setTimeout(resolve, 30))));
      expect(screen.queryByText('(Current)', { exact: false })).toBeNull();
      failing = false;
      await user.click(screen.getByRole('button', { name: 'Refresh' }));
      await waitFor(() => expect(screen.getAllByText('(Current)', { exact: false })).toHaveLength(1));
    });

    it('does not mark an older revision that has the desired hash (a rollback republished the same content)', async () => {
      const same = revision(5).content_sha256;
      expect(await current({ ...nodesWith(), listRevisions: async () => ({ items: [revision(6, { content_sha256: same }), revision(5)], next_before: null }), getSet: async () => setSummary({ generation: 6 }) })).toHaveLength(0);
    });
  });

  it('asks for the set and the nodes with the user\'s own call on open, and the page of revisions without the poll mark', async () => {
    const api = fakeManagedApi({});
    renderManaged('/sets/payments/configuration/revisions', api);
    await screen.findByRole('table');
    await waitFor(() => expect(api.listNodes).toHaveBeenCalled());
    // The first read of the set is the draft boundary's.
    expect(api.getSet.mock.calls.map(flag)).toEqual([false, false]);
    // One node is enough: only the `desired` field of the answer is used.
    expect(api.listNodes.mock.calls[0]![1]).toEqual({ limit: 1 });
    expect(api.listNodes.mock.calls.map(flag)).toEqual([false]);
    expect(api.listRevisions.mock.calls.map(flag)).toEqual([false]);
  });

  it('pages with Load more using the before cursor and keeps the rows when a page fails', async () => {
    let fail = false;
    const api = fakeManagedApi({
      listRevisions: async (_id, paging) => {
        if (paging?.before === 4) {
          if (fail) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
          return { items: [revision(3)], next_before: null };
        }
        return { items: [revision(5), revision(4)], next_before: 4 };
      },
    });
    const { user } = renderManaged('/sets/payments/configuration/revisions', api);
    await screen.findByRole('table');
    fail = true;
    await user.click(screen.getByRole('button', { name: 'Load more' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The control plane is not reachable.');
    expect(screen.getAllByRole('row')).toHaveLength(3);
    fail = false;
    await user.click(screen.getByRole('button', { name: 'Load more' }));
    await waitFor(() => expect(screen.getAllByRole('row')).toHaveLength(4));
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(api.listRevisions.mock.calls.map((c) => c[1])).toEqual([
      { before: undefined, limit: 50 },
      { before: 4, limit: 50 },
      { before: 4, limit: 50 },
    ]);
  });

  it('says there are no revisions, and shows a problem card with Try again on failure', async () => {
    const empty = renderManaged('/sets/payments/configuration/revisions', fakeManagedApi({ listRevisions: async () => ({ items: [], next_before: null }) }));
    expect(await screen.findByText(/No revisions yet/)).toBeInTheDocument();
    empty.unmount();
    let calls = 0;
    const api = fakeManagedApi({
      listRevisions: async () => {
        calls += 1;
        if (calls === 1) throw new ApiError(404, 'deployment_set_not_found', 'x', { request_id: 'rq-1' });
        return { items: [revision(2)], next_before: null };
      },
    });
    const { user } = renderManaged('/sets/payments/configuration/revisions', api);
    expect(await screen.findByRole('alert')).toHaveTextContent('rq-1');
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('table')).toBeInTheDocument();
  });

  it('refreshes on demand, and keeps the rows marked as of a time when the refresh fails', async () => {
    let calls = 0;
    const api = fakeManagedApi({
      listRevisions: async () => {
        calls += 1;
        if (calls === 2) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return { items: calls === 1 ? [revision(5), revision(4)] : [revision(6), revision(5), revision(4)], next_before: null };
      },
    });
    const { user } = renderManaged('/sets/payments/configuration/revisions', api);
    await screen.findByRole('table');
    expect(screen.queryByText('As of')).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Refresh' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('The control plane is not reachable.');
    expect(screen.getAllByRole('row')).toHaveLength(3);
    const asOf = screen.getByText('As of');
    expect(asOf.querySelector('time')?.getAttribute('title')).toMatch(/ UTC$/);
    await user.click(screen.getByRole('button', { name: 'Refresh' }));
    await waitFor(() => expect(screen.getAllByRole('row')).toHaveLength(4));
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText('As of')).toBeNull();
    // A refresh is the user's own read: no poll mark.
    expect(api.listRevisions.mock.calls.map(flag)).toEqual([false, false, false]);
  });

  it('renders a hostile publisher name as text', async () => {
    const hostile = '<img src=x onerror=alert(1)>';
    const api = fakeManagedApi({ listRevisions: async () => ({ items: [revision(5, { published_by: hostile })], next_before: null }) });
    const { container } = renderManaged('/sets/payments/configuration/revisions', api);
    expect(await screen.findByText(hostile)).toBeInTheDocument();
    expect(container.querySelector('img[src=x]')).toBeNull();
  });

  it('shows values the control plane should never send as bounded, cleaned text and does not break', async () => {
    const hostile = {
      ...revision(5),
      kind: 'constructor' as never,
      rollback_of: '<b>3</b>' as never,
      published_at: 'not a time' as never,
      content_sha256: `ab‮cd${'x'.repeat(300)}` as never,
      max_stale_seconds: 'soon' as never,
      draft_version: `${'9'.repeat(80)}` as never,
    };
    const api = fakeManagedApi({ listRevisions: async () => ({ items: [hostile, { ...revision(4), content_sha256: 7 as never, published_by: 'x'.repeat(2000) }], next_before: null }) });
    const { container } = renderManaged('/sets/payments/configuration/revisions', api);
    const table = await screen.findByRole('table');
    expect(container.querySelector('b')).toBeNull();
    expect(container.textContent).not.toContain('‮');
    expect(container.textContent).not.toContain('x'.repeat(600));
    expect(container.textContent).not.toContain('9'.repeat(40));
    const first = within(table).getAllByRole('row')[1]!;
    expect(within(first).getByText(`ab\ufffdcd${'x'.repeat(7)}`)).toBeInTheDocument();
    expect(within(first).getByText(/^constructor · Rollback of generation/)).toBeInTheDocument();
    expect(within(first).getByText('soon')).toBeInTheDocument();
    expect(within(first).getByText('—')).toBeInTheDocument();
    expect(within(within(table).getAllByRole('row')[2]!).getByText('7')).toBeInTheDocument();
  });

  it('copies the whole content hash, and says whether it worked', async () => {
    const { user } = renderManaged('/sets/payments/configuration/revisions', fakeManagedApi({}));
    await screen.findByRole('table');
    await user.click(screen.getByRole('button', { name: 'Copy content hash of revision 5' }));
    expect(await navigator.clipboard.readText()).toBe(revision(5).content_sha256);
    expect(await screen.findByText('Copied')).toBeInTheDocument();
  });

  it('stops offering Load more when the control plane repeats the cursor it was given', async () => {
    const api = fakeManagedApi({
      listRevisions: async (_id, paging) => (paging?.before === 4 ? { items: [revision(3)], next_before: 4 } : { items: [revision(5), revision(4)], next_before: 4 }),
    });
    const { user } = renderManaged('/sets/payments/configuration/revisions', api);
    await screen.findByRole('table');
    await user.click(screen.getByRole('button', { name: 'Load more' }));
    await waitFor(() => expect(screen.getAllByRole('row')).toHaveLength(4));
    expect(screen.queryByRole('button', { name: 'Load more' })).toBeNull();
  });
});

describe('Revision viewer', () => {
  const api = (over: Partial<ManagedApi> = {}) =>
    fakeManagedApi({
      ...nodesWith(),
      getRevision: async (_id, generation) => ({
        ...revision(generation),
        document: generation === 5 ? doc([{ id: 'r1' }, { id: 'r2' }]) : doc([{ id: 'r1' }], { policies: [{ id: 'p1', token: 'abc' }] }),
      }),
      ...over,
    });

  it('shows the facts, the contents, the changes against the current revision and the masked document', async () => {
    renderManaged('/sets/payments/configuration/revisions/4', api());
    expect(await screen.findByRole('heading', { name: 'Revision 4' })).toBeInTheDocument();
    expect(await screen.findByText('Routes: 1')).toBeInTheDocument();
    expect(await screen.findByText('Policies: 1')).toBeInTheDocument();
    expect(await screen.findByText('Compared with generation 5, the current revision.')).toBeInTheDocument();
    expect(await screen.findByText(/Added · Policy/)).toBeInTheDocument();
    expect(await screen.findByText(/Removed · Route/)).toBeInTheDocument();
    const json = await screen.findByLabelText('Document');
    expect(json.textContent).toContain('••• masked');
    expect(json.textContent).not.toContain('hunter2');
    expect(json.textContent).not.toContain('"abc"');
  });

  it('shows the facts of the revision with the time and the hash', async () => {
    renderManaged('/sets/payments/configuration/revisions/4', api());
    await screen.findByRole('heading', { name: 'Revision 4' });
    const facts = (await screen.findByText('Content hash')).closest('dl')!;
    expect(within(facts).getByText('pat-publisher')).toBeInTheDocument();
    expect(within(facts).getByText('No limit')).toBeInTheDocument();
    expect(within(facts).getByText('040404040404')).toBeInTheDocument();
    expect(within(facts).getByRole('button', { name: 'Copy content hash of revision 4' })).toBeInTheDocument();
    expect(facts.querySelector('time')?.getAttribute('title')).toBe('2026-12-14 10:00:00 UTC');
    expect(screen.getByRole('link', { name: 'Back' })).toHaveAttribute('href', '/sets/payments/configuration/revisions');
  });

  it('says the current revision is current and shows no comparison', async () => {
    renderManaged('/sets/payments/configuration/revisions/5', api());
    expect(await screen.findByText('This is the current revision.')).toBeInTheDocument();
    expect(screen.queryByText('Changes against the newest revision')).toBeNull();
  });

  it('does not say a revision is current when the hash is not the desired one, and compares nothing with itself', async () => {
    renderManaged('/sets/payments/configuration/revisions/5', api(nodesWith({ content_sha256: 'ee'.repeat(32) })));
    expect(await screen.findByText('Routes: 2')).toBeInTheDocument();
    expect(screen.queryByText('This is the current revision.')).toBeNull();
    expect(screen.queryByText('Changes against the newest revision')).toBeNull();
  });

  it('does not say a revision is current when the desired revision cannot be read', async () => {
    renderManaged('/sets/payments/configuration/revisions/5', api({ listNodes: async () => Promise.reject(new ApiError(502, 'control_plane_unreachable', 'x', {})) }));
    expect(await screen.findByText('Routes: 2')).toBeInTheDocument();
    expect(screen.queryByText('This is the current revision.')).toBeNull();
  });

  it('reports an unreadable document, a missing revision and a malformed generation', async () => {
    renderManaged('/sets/payments/configuration/revisions/5', fakeManagedApi({ getRevision: async (_i, g) => ({ ...revision(g), document: 'nope' }) }));
    expect(await screen.findByText('The document of this revision could not be read.')).toBeInTheDocument();
    cleanup();
    renderManaged('/sets/payments/configuration/revisions/99', fakeManagedApi({ getRevision: async (_i, g) => (g === 99 ? Promise.reject(new ApiError(404, 'revision_not_found', 'x', {})) : { ...revision(g), document: { version: 1 } }) }));
    expect(await screen.findByRole('alert')).toHaveTextContent('That revision does not exist.');
    cleanup();
    const malformed = fakeManagedApi();
    renderManaged('/sets/payments/configuration/revisions/0x', malformed);
    expect(await screen.findByRole('alert')).toHaveTextContent('That revision does not exist.');
    // Only the draft boundary's read of the current revision.
    expect(malformed.getRevision.mock.calls.map((c) => c[1])).toEqual([5]);
  });

  it('treats a document whose lists hold something other than objects as unreadable instead of crashing', async () => {
    const bad = (extra: Record<string, unknown>) => ({ spec: { listeners: [], routes: [], backends: [], policies: [], plugins: [], ...extra } });
    for (const document of [bad({ routes: [null] }), bad({ routes: ['r1'] }), bad({ backends: [[]] }), bad({ policies: {} }), { spec: null }, [], null]) {
      renderManaged('/sets/payments/configuration/revisions/4', fakeManagedApi({ getRevision: async (_i, g) => ({ ...revision(g), document }) }));
      expect(await screen.findByText('The document of this revision could not be read.')).toBeInTheDocument();
      cleanup();
    }
  });

  it('says there are no differences from the newest revision, not from "the current" one, when the documents are equal', async () => {
    renderManaged('/sets/payments/configuration/revisions/4', api({ getRevision: async (_i, g) => ({ ...revision(g), document: doc([{ id: 'r1' }]) }) }));
    expect(await screen.findByText('No differences from the newest revision.')).toBeInTheDocument();
  });

  it('says so when the current revision cannot be read for the comparison, and still shows the revision', async () => {
    // The first read of generation 5 is the draft boundary's, which must succeed for the page to open at all.
    let reads = 0;
    const getRevision: ManagedApi['getRevision'] = async (_id, generation) => {
      if (generation === 5 && (reads += 1) > 1) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
      return { ...revision(generation), document: doc([{ id: 'r1' }]) };
    };
    renderManaged('/sets/payments/configuration/revisions/4', api({ getRevision }));
    expect(await screen.findByText('Routes: 1')).toBeInTheDocument();
    expect(screen.getByText('The newest revision could not be read, so nothing is compared with it.')).toBeInTheDocument();
    expect(screen.queryByText('Changes against the newest revision')).toBeNull();
  });

  it('masks every secret-looking key, at any depth and inside lists, and never shows the value anywhere on the page', async () => {
    const secret = 'S3cr3t-value-123';
    const document = doc([{ id: 'r1' }], {
      backends: [{ id: 'api', auth: { clientSecret: secret, headers: [{ Authorization: secret }, { name: 'x-api-key', api_key: secret }] }, tls: { privateKey: secret }, credential: [secret] }],
      plugins: [{ id: 'p', config: { passwd: secret, TOKEN: secret, harmless: 'visible-value' } }],
    });
    const { container } = renderManaged('/sets/payments/configuration/revisions/4', api({ getRevision: async (_i, g) => ({ ...revision(g), document }) }));
    const json = await screen.findByLabelText('Document');
    expect(json.textContent).toContain('visible-value');
    expect(json.textContent?.match(/••• masked/g)?.length).toBeGreaterThanOrEqual(7);
    expect(container.textContent).not.toContain(secret);
  });

  it('bounds a very long value, never cuts the mask, and cleans control and bidirectional characters', async () => {
    const document = doc([{ id: 'r1' }], { settings: { note: `${'a'.repeat(100_000)}`, evil: 'x‮y', password: 'p'.repeat(100_000) } });
    renderManaged('/sets/payments/configuration/revisions/4', api({ getRevision: async (_i, g) => ({ ...revision(g), document }) }));
    const json = await screen.findByLabelText('Document');
    expect(json.textContent!.length).toBeLessThan(20_000);
    expect(json.textContent).not.toContain('a'.repeat(5000));
    expect(json.textContent).toContain('"password": "••• masked"');
    expect(json.textContent).not.toContain('‮');
    expect(json.textContent).toContain('x�y');
    expect(json.textContent).toMatch(/\d+ more characters/);
  });

  it('shows a hostile resource id and publisher as text', async () => {
    const hostile = '<img src=x onerror=alert(1)>';
    const { container } = renderManaged(
      '/sets/payments/configuration/revisions/4',
      api({
        getRevision: async (_i, g) => ({ ...revision(g, { published_by: hostile }), document: g === 5 ? doc([]) : doc([{ id: hostile }]) }),
      }),
    );
    expect(await screen.findByText(/Added · Route/)).toBeInTheDocument();
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(screen.getAllByText(hostile).length).toBeGreaterThan(0);
  });

  it('passes the read options on every call, and does not mark the first read or the move to another revision as a poll', async () => {
    const mock = api();
    const { router } = renderManaged('/sets/payments/configuration/revisions/4', mock);
    await screen.findByText('Routes: 1');
    // The first read of generation 5 and of the set is the draft boundary's.
    // The last read can land after the routes render, so wait for it.
    await waitFor(() =>
      expect(mock.getRevision.mock.calls.map((c) => [c[1], flag(c)])).toEqual([
        [5, false],
        [4, false],
        [5, false],
      ]),
    );
    expect(mock.getSet.mock.calls.map(flag)).toEqual([false, false]);
    expect(mock.listNodes.mock.calls.map(flag)).toEqual([false]);
    // The user picks another revision: a read of their own, with no poll mark, whatever the previous key was.
    await router.navigate('/configuration/revisions/3');
    await screen.findByRole('heading', { name: 'Revision 3' });
    await waitFor(() => expect(mock.getRevision.mock.calls.some((c) => c[1] === 3)).toBe(true));
    expect(mock.getRevision.mock.calls.filter((c) => c[1] === 3).map(flag)).toEqual([false]);
    expect(mock.getRevision.mock.calls.every((c) => !flag(c))).toBe(true);
  });

  it('shows the revision of the address, not the one before it, while the next one loads', async () => {
    const mock = api({
      getRevision: async (_i, g) => {
        if (g === 3) return new Promise<never>(() => undefined);
        return { ...revision(g), document: doc([{ id: 'r1' }]) };
      },
    });
    const { router } = renderManaged('/sets/payments/configuration/revisions/4', mock);
    await screen.findByText('Routes: 1');
    await router.navigate('/configuration/revisions/3');
    expect(await screen.findByRole('heading', { name: 'Revision 3' })).toBeInTheDocument();
    expect(screen.queryByText('Routes: 1')).toBeNull();
    expect(screen.getByText('Loading the revision…')).toBeInTheDocument();
  });

  it('shows a problem card with Try again when the revision cannot be read', async () => {
    let calls = 0;
    const mock = api({
      getRevision: async (_i, g) => {
        calls += 1;
        // The first read is the draft boundary's: a viewer who cannot have it keeps the shell, and the page asks for its own revision.
        if (calls === 2) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
        return { ...revision(g), document: doc([{ id: 'r1' }]) };
      },
    });
    const { user } = renderManaged('/sets/payments/configuration/revisions/4', mock);
    expect(await screen.findByRole('alert')).toHaveTextContent('The control plane is not reachable.');
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('Routes: 1')).toBeInTheDocument();
  });

  it('says "newest" and not "current" when the newest revision is not confirmed as the desired one', async () => {
    renderManaged('/sets/payments/configuration/revisions/4', api(nodesWith({ content_sha256: 'ee'.repeat(32) })));
    expect(await screen.findByText(/^Compared with generation 5, the newest revision\./)).toBeInTheDocument();
    expect(screen.queryByText(/the current revision\.$/)).toBeNull();
    expect(screen.getByText(/Added · Policy/)).toBeInTheDocument();
  });

  it('offers Try again when the current revision cannot be read, as the user\'s own read, and then compares', async () => {
    let failing = true;
    // The first read of generation 5 is the draft boundary's, which must succeed for the page to open at all.
    let reads = 0;
    const getRevision: ManagedApi['getRevision'] = async (_id, generation) => {
      if (generation === 5 && (reads += 1) > 1 && failing) throw new ApiError(502, 'control_plane_unreachable', 'x', {});
      return { ...revision(generation), document: doc([{ id: 'r1' }]) };
    };
    const mock = api({ getRevision });
    const { user } = renderManaged('/sets/payments/configuration/revisions/4', mock);
    await screen.findByText('The newest revision could not be read, so nothing is compared with it.');
    failing = false;
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText(/^Compared with generation 5/)).toBeInTheDocument();
    expect(mock.getRevision.mock.calls.every((c) => !flag(c))).toBe(true);
  });

  it('refuses a generation too large to be exact and makes no read for it', async () => {
    const mock = fakeManagedApi();
    renderManaged('/sets/payments/configuration/revisions/9007199254740993', mock);
    expect(await screen.findByRole('alert')).toHaveTextContent('That revision does not exist.');
    // Only the draft boundary's read of the current revision.
    expect(mock.getRevision.mock.calls.map((c) => c[1])).toEqual([5]);
    cleanup();
    const ok = fakeManagedApi();
    renderManaged('/sets/payments/configuration/revisions/999999999999999', ok);
    await waitFor(() => expect(ok.getRevision).toHaveBeenCalledWith(expect.any(String), 999999999999999, expect.anything()));
  });
});

describe('Rolling back, per role', () => {
  const listed = { listRevisions: async () => ({ items: [revision(5), revision(4)], next_before: null }) };

  it.each(['viewer', 'editor', 'publisher'] as const)('a %s sees "Roll back to this revision" on a revision page, disabled, with the requires-admin reason', async (role) => {
    renderManaged('/sets/payments/configuration/revisions/4', fakeManagedApi({}, role));
    const button = await screen.findByRole('button', { name: opsStrings.rollback.button });
    expect(button).toHaveAttribute('aria-disabled', 'true');
    expect(button).toHaveAccessibleDescription(managedStrings.roles.requires('admin', role));
  });

  it('an administrator sees it enabled on a revision page', async () => {
    renderManaged('/sets/payments/configuration/revisions/4', fakeManagedApi({}, 'admin'));
    const button = await screen.findByRole('button', { name: opsStrings.rollback.buttonOf('4') });
    expect(button).not.toHaveAttribute('aria-disabled');
  });

  it('an administrator gets a button on every row of the revision list, and no sentence that says only an administrator can', async () => {
    renderManaged('/sets/payments/configuration/revisions', fakeManagedApi(listed, 'admin'));
    expect(await screen.findByRole('button', { name: opsStrings.rollback.buttonOf('5') })).toBeEnabled();
    expect(screen.getByRole('button', { name: opsStrings.rollback.buttonOf('4') })).toBeEnabled();
    expect(screen.queryByText(opsStrings.rollback.noRole)).toBeNull();
  });

  it.each(['viewer', 'publisher'] as const)('a %s gets no button in the revision list and is told who can roll back', async (role) => {
    renderManaged('/sets/payments/configuration/revisions', fakeManagedApi(listed, role));
    await screen.findByRole('table', { name: 'Revisions, newest first' });
    expect(screen.queryByRole('button', { name: /Roll back/ })).toBeNull();
    expect(screen.getByText(opsStrings.rollback.noRole)).toBeVisible();
  });
});
