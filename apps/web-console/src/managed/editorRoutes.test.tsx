import { screen, waitFor, within } from '@testing-library/react';
import { ApiError } from '../api/client';
import { describe, expect, it, vi } from 'vitest';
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
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1));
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
    expect(screen.queryByRole('region', { name: 'Traffic load' })).toBeNull();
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
    expect(await screen.findByText('The configuration could not be read, so it cannot be counted.')).toBeInTheDocument();
    expect(screen.queryByText(/Nothing is published yet/)).toBeNull();
  });

  it('says so on the traffic map too, when the published revision cannot be read', async () => {
    renderManaged('/sets/payments/traffic', fakeManagedApi({ ...reads, getRevision: async (_s: string, g: number) => ({ ...revision(g), document: 'nope' }) }, 'viewer'));
    expect(await screen.findByText('The configuration could not be read, so there is no traffic map to draw.')).toBeInTheDocument();
    expect(screen.queryByText(/Nothing is published yet/)).toBeNull();
  });
});

describe('a draft that cannot be had keeps the shell', () => {
  const unreachable = () => new ApiError(502, 'control_plane_unreachable', 'x', {});

  it('keeps the header, the set switcher and the sidebar when the draft cannot be read, and says why in the page', async () => {
    renderManaged('/sets/payments/routes', fakeManagedApi({ ...reads, getDraft: async () => Promise.reject(unreachable()) }, 'editor'));
    expect(await screen.findByRole('heading', { level: 1, name: 'The draft is not available' })).toBeInTheDocument();
    const main = screen.getByRole('main');
    expect(within(main).getByRole('alert')).toHaveTextContent('The control plane is not reachable.');
    const banner = screen.getByRole('banner');
    expect(within(banner).getByRole('combobox', { name: 'Deployment set' })).toHaveValue('payments');
    expect(within(banner).getByRole('button', { name: /Vera Viewer/ })).toBeInTheDocument();
    expect(within(banner).queryByRole('group', { name: 'Draft checks' })).toBeNull();
    expect(screen.getByRole('navigation', { name: 'Main navigation' })).toBeInTheDocument();
  });

  it('opens the editor pages again once the draft is read', async () => {
    const getDraft = vi.fn().mockRejectedValueOnce(unreachable()).mockResolvedValue(draftRead({ document: example }));
    const { user } = renderManaged('/sets/payments/routes', fakeManagedApi({ ...reads, getDraft }, 'editor'));
    await user.click(await screen.findByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'API Routes' })).toBeInTheDocument();
    expect(within(screen.getByRole('banner')).getByRole('group', { name: 'Draft checks' })).toBeInTheDocument();
    // The button that was pressed is gone with the card: focus is not lost to the page body.
    await waitFor(() => expect(screen.getByRole('main')).toHaveFocus());
  });

  it('names the current revision, not the draft, when that is what could not be read', async () => {
    renderManaged('/sets/payments/routes', fakeManagedApi({ ...reads, getRevision: async () => Promise.reject(unreachable()) }, 'editor'));
    expect(await screen.findByRole('heading', { level: 1, name: 'The current revision is not available' })).toBeInTheDocument();
    expect(within(screen.getByRole('main')).getByText('The current revision could not be read.')).toBeInTheDocument();
  });

  it('offers a viewer Try again where the configuration is drawn, and draws it once the read answers', async () => {
    const getRevision = vi.fn().mockRejectedValueOnce(unreachable()).mockImplementation(async (_s: string, g: number) => ({ ...revision(g), document: example }));
    const { user } = renderManaged('/sets/payments/', fakeManagedApi({ ...reads, getRevision }, 'viewer'));
    expect(await screen.findByText('The current revision could not be read.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByRole('region', { name: 'Current revision' })).toBeInTheDocument();
    await waitFor(() => expect(screen.getByRole('main')).toHaveFocus());
  });

  it.each([
    ['revisions', '/sets/payments/configuration/revisions', 'table', 'Revisions, newest first', true],
    ['rollouts', '/sets/payments/configuration/rollouts', 'table', undefined, false],
  ] as const)('lets an admin with a saved draft that is not a configuration reach %s', async (_name, path, role, name, saysWhy) => {
    renderManaged(path, fakeManagedApi({ ...reads, getDraft: async () => draftRead({ version: 6, document: { spec: [] } }) }, 'admin'));
    expect(await screen.findByRole(role, name ? { name } : undefined)).toBeInTheDocument();
    // The Revisions tab says in its own page area why the draft cannot be used; the list stays. Rollouts has no use for the draft.
    const why = screen.queryByRole('heading', { name: 'The saved draft cannot be opened' });
    if (saysWhy) expect(why).toBeInTheDocument();
    else expect(why).toBeNull();
    expect(within(screen.getByRole('banner')).getByRole('combobox', { name: 'Deployment set' })).toBeInTheDocument();
  });

  it('puts the choice of a new start in the page, asks before the old draft is replaced, and keeps the shell', async () => {
    const api = fakeManagedApi({ ...reads, getDraft: async () => draftRead({ version: 6, document: { spec: [] } }) }, 'admin');
    const { user } = renderManaged('/sets/payments/routes', api);
    expect(await screen.findByRole('heading', { name: 'The saved draft cannot be opened' })).toBeInTheDocument();
    const main = screen.getByRole('main');
    expect(screen.getByRole('navigation', { name: 'Main navigation' })).toBeInTheDocument();
    await user.click(within(main).getByRole('button', { name: /Start from the current revision/ }));
    expect(await screen.findByText('The saved draft is replaced when the first autosave runs. The old one is not kept.')).toBeInTheDocument();
    expect(api.putDraft).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Replace the draft' }));
    expect(await screen.findByRole('heading', { level: 1, name: 'API Routes' })).toBeInTheDocument();
    await waitFor(() => expect(api.putDraft).toHaveBeenCalledTimes(1));
    expect(api.putDraft.mock.calls[0]![3]).toBe(6);
  });

  it('lets a viewer keep the shell and read Overview when the revision cannot be read', async () => {
    renderManaged('/sets/payments/', fakeManagedApi({ ...reads, getRevision: async () => Promise.reject(unreachable()) }, 'viewer'));
    expect(await screen.findByText('The current revision could not be read.')).toBeInTheDocument();
    expect(within(screen.getByRole('banner')).getByRole('combobox', { name: 'Deployment set' })).toBeInTheDocument();
  });

  it('offers a viewer Try again on the traffic map too when the read failed, and draws the map once it answers', async () => {
    const getRevision = vi.fn().mockRejectedValueOnce(unreachable()).mockImplementation(async (_s: string, g: number) => ({ ...revision(g), document: example }));
    const api = fakeManagedApi({ ...reads, getRevision }, 'viewer');
    const { user } = renderManaged('/sets/payments/traffic', api);
    expect(await screen.findByText('The current revision could not be read.')).toBeInTheDocument();
    expect(screen.queryByText('The configuration could not be read, so there is no traffic map to draw.')).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(await screen.findByText('From the current revision')).toBeInTheDocument();
    expect(getRevision).toHaveBeenCalledTimes(2);
  });
});
