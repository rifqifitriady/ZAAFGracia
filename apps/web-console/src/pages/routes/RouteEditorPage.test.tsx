import { screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

describe('route editor', () => {
  it('creates a route through the four steps and shows it in the inspector', async () => {
    const { user, router } = renderApp('/routes/new');
    await screen.findByRole('heading', { level: 1, name: 'New route' });
    const steps = Array.from(document.querySelectorAll('form > fieldset > legend')).map((l) => l.textContent);
    expect(steps).toEqual(['1Identity', '2Match', '3Upstream', '4Policy']);

    await user.type(screen.getByLabelText('Route ID'), 'orders');
    await user.type(screen.getByLabelText('Hostnames'), 'shop.localhost');
    await user.clear(screen.getByLabelText('Path'));
    await user.type(screen.getByLabelText('Path'), '/orders');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));

    expect(await screen.findByRole('complementary', { name: 'orders' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/routes/orders');
  });

  it('shows schema issues next to the fields after a save attempt and blocks an empty ID', async () => {
    const { user, router } = renderApp('/routes/new');
    await user.click(await screen.findByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/routes/new');
    const id = screen.getByLabelText('Route ID');
    expect(id).toHaveAttribute('aria-invalid', 'true');
    expect(id).toHaveAccessibleDescription(/Use lowercase letters/);
    expect(screen.getByLabelText('Hostnames')).toHaveAccessibleDescription(/Add at least 1 item/);
  });

  it('rejects a duplicate route ID', async () => {
    const { user, router } = renderApp('/routes/new');
    await user.type(await screen.findByLabelText('Route ID'), 'echo-route');
    expect(screen.getByLabelText('Route ID')).toHaveAccessibleDescription(/Another route already uses this ID/);
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/routes/new');
  });

  it('allows saving a schema-invalid route because drafts may be invalid', async () => {
    const { user } = renderApp('/routes/echo-route/edit');
    const path = await screen.findByLabelText('Path');
    await user.clear(path);
    await user.type(path, 'no-slash');
    expect(path).toHaveAccessibleDescription(/Must start with "\/"/);
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    const inspector = await screen.findByRole('complementary', { name: 'echo-route' });
    expect(within(inspector).getByText('Schema issues for this route')).toBeInTheDocument();
  });

  it('asks before discarding unsaved changes', async () => {
    const { user, router } = renderApp('/routes/echo-route/edit');
    await user.type(await screen.findByLabelText('Hostnames'), '{enter}b.localhost');
    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    const dialog = await screen.findByRole('alertdialog', { name: 'Discard unsaved changes?' });
    await user.click(within(dialog).getByRole('button', { name: 'Keep editing' }));
    expect(router.state.location.pathname).toBe('/routes/echo-route/edit');

    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));
    expect(router.state.location.pathname).toBe('/routes/echo-route');
  });
});
