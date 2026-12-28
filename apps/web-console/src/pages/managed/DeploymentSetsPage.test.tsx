import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { fakeManagedApi, meWith, OTHER_SET_ID, SET_ID, setSummary } from '../../test/fakeManagedApi';
import { renderManaged } from '../../test/renderManaged';

describe('DeploymentSetsPage', () => {
  it('lists the visible sets with generation, draft version and the role on each', async () => {
    renderManaged('/', fakeManagedApi({}, 'publisher'));
    const table = await screen.findByRole('table', { name: 'Deployment sets you can see' });
    const rows = within(table).getAllByRole('row');
    expect(rows).toHaveLength(3);
    const first = within(rows[1]!);
    expect(first.getByRole('link', { name: 'payments' })).toHaveAttribute('href', '/sets/payments/');
    expect(first.getByText(SET_ID)).toBeInTheDocument();
    expect(first.getByText('Publisher')).toBeInTheDocument();
    expect(first.getByText('5')).toBeInTheDocument();
    const second = within(rows[2]!);
    expect(second.getByText('Nothing published')).toBeInTheDocument();
    expect(second.getByText('Viewer')).toBeInTheDocument();
  });

  it('puts the table in a labelled, focusable scroll region', async () => {
    renderManaged('/', fakeManagedApi());
    expect(await screen.findByRole('region', { name: 'Deployment sets you can see' })).toHaveAttribute('tabindex', '0');
  });

  it('filters by name or id and says when nothing matches', async () => {
    const { user } = renderManaged('/', fakeManagedApi());
    await screen.findByRole('table');
    await user.type(screen.getByRole('searchbox', { name: 'Search deployment sets' }), 'sea');
    expect(screen.queryByRole('link', { name: 'payments' })).toBeNull();
    expect(screen.getByRole('link', { name: 'search' })).toBeInTheDocument();
    await user.clear(screen.getByRole('searchbox'));
    await user.type(screen.getByRole('searchbox'), OTHER_SET_ID.slice(0, 8));
    expect(screen.getByRole('link', { name: 'search' })).toBeInTheDocument();
    await user.clear(screen.getByRole('searchbox'));
    await user.type(screen.getByRole('searchbox'), 'zzz');
    // The page also has its own, empty, announcement region: the notice is the one inside the table's region.
    const region = screen.getByRole('region', { name: 'Deployment sets you can see' });
    expect(within(region).getByRole('status')).toHaveTextContent('No deployment set matches the search.');
  });

  it('renders a hostile set name as text, and encodes it in the link', async () => {
    const hostile = '<img src=x onerror=1>/..';
    const api = fakeManagedApi({
      listSets: async () => ({ items: [setSummary({ name: hostile })] }),
      getMe: async () => meWith('viewer', { set_roles: [{ set_id: SET_ID, name: hostile, role: 'viewer' }] }),
    });
    const { container } = renderManaged('/', api);
    const link = await screen.findByRole('link', { name: hostile });
    expect(link).toHaveAttribute('href', `/sets/${encodeURIComponent(hostile)}/`);
    expect(container.querySelector('img[src=x]')).toBeNull();
    expect(container.querySelector('img[onerror]')).toBeNull();
  });

  it('says plainly that the account has no access when the list is empty', async () => {
    renderManaged('/', fakeManagedApi({ listSets: async () => ({ items: [] }), getMe: async () => meWith(null, { set_roles: [] }) }));
    expect(await screen.findByText(/Your account has no access to any deployment set/)).toBeInTheDocument();
    expect(screen.queryByText(/Create the first deployment set/)).toBeNull();
  });

  it('adds the create-first hint for a global admin', async () => {
    renderManaged('/', fakeManagedApi({ listSets: async () => ({ items: [] }), getMe: async () => meWith(null, { global_role: 'admin', set_roles: [] }) }));
    expect(await screen.findByText('Create the first deployment set with the New deployment set button.')).toBeInTheDocument();
  });

  it('disables New with the role it needs, and enables it for a global admin', async () => {
    const view = renderManaged('/', fakeManagedApi());
    const viewerButton = await screen.findByRole('button', { name: 'New deployment set' });
    expect(viewerButton).toHaveAttribute('aria-disabled', 'true');
    expect(viewerButton).toHaveAccessibleDescription('Requires the global admin role.');
    view.unmount();
    renderManaged('/', fakeManagedApi({ getMe: async () => meWith('viewer', { global_role: 'admin' }) }));
    const adminButton = await screen.findByRole('button', { name: 'New deployment set' });
    expect(adminButton).not.toHaveAttribute('aria-disabled', 'true');
    expect(adminButton).toBeEnabled();
  });
});
