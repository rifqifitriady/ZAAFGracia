import { screen, waitFor, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { loadExampleConfig } from '../draft/example';
import { draftRead, fakeManagedApi, revision, setSummary } from '../test/fakeManagedApi';
import { renderManaged } from '../test/renderManaged';

const example = loadExampleConfig();
const reads = {
  getDraft: async () => draftRead({ document: example }),
  getRevision: async (_s: string, g: number) => ({ ...revision(g), document: example }),
};

describe('the editors in the managed console', () => {
  it('lets an editor add a route and saves it with the CSRF token and the version that was read', async () => {
    const api = fakeManagedApi(reads, 'editor');
    const { user, router } = renderManaged('/sets/payments/routes/new', api);
    await screen.findByRole('heading', { level: 1, name: 'New route' });
    await user.type(screen.getByLabelText('Route ID'), 'orders');
    await user.type(screen.getByLabelText('Hostnames'), 'shop.localhost');
    await user.clear(screen.getByLabelText('Path'));
    await user.type(screen.getByLabelText('Path'), '/orders');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(await screen.findByRole('complementary', { name: 'orders' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/sets/payments/routes/orders');
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1), { timeout: 3000 });
    const [csrf, setId, document, version] = api.putDraft.mock.calls[0]!;
    expect([csrf, version]).toEqual(['csrf-1', 3]);
    expect(setId).toBe(setSummary().id);
    expect((document as typeof example).spec.routes.map((route) => route.id)).toContain('orders');
    await waitFor(() => expect(within(screen.getByRole('banner')).getByText('Saved')).toBeInTheDocument());
  });

  it('gives an editor the editor entries and the traffic map as links', async () => {
    renderManaged('/sets/payments/', fakeManagedApi(reads, 'editor'));
    const nav = await screen.findByRole('navigation', { name: 'Main navigation' });
    expect(within(nav).getByRole('link', { name: /API Routes/ })).toHaveAttribute('href', '/sets/payments/routes');
    expect(within(nav).getByRole('link', { name: /Traffic map/ })).toHaveAttribute('href', '/sets/payments/traffic');
  });

  it('draws the traffic map from the draft for an editor, and from the current revision for a viewer', async () => {
    const editor = renderManaged('/sets/payments/traffic', fakeManagedApi(reads, 'editor'));
    expect(await screen.findByText('From the draft')).toBeInTheDocument();
    expect(screen.getByText('The managed console draws the configuration only. Live traffic is not shown.')).toBeInTheDocument();
    editor.unmount();
    renderManaged('/sets/payments/traffic', fakeManagedApi(reads, 'viewer'));
    expect(await screen.findByText('From the current revision')).toBeInTheDocument();
    expect(screen.queryByText('From the draft')).toBeNull();
  });

  it('says nothing is published instead of drawing a map for a viewer of a new set', async () => {
    const fresh = setSummary({ generation: 0 });
    renderManaged('/sets/payments/traffic', fakeManagedApi({ ...reads, getSet: async () => fresh, listSets: async () => ({ items: [fresh] }) }, 'viewer'));
    expect(await screen.findByText('Nothing is published yet, so there is no traffic map to draw.')).toBeInTheDocument();
  });

  it('does not call a published revision that cannot be read "nothing"', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({ ...reads, getRevision: async (_s: string, g: number) => ({ ...revision(g), document: 'nope' }) }, 'viewer'));
    expect(await screen.findByText('The configuration is not shaped like a gateway configuration, so it cannot be counted.')).toBeInTheDocument();
    expect(screen.queryByText(/Nothing is published yet/)).toBeNull();
  });
});
