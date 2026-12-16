import { act, screen, within } from '@testing-library/react';
import { describe, expect, it } from 'vitest';
import { renderApp } from '../../test/renderApp';

/** The form's own live region (the header badges also use role=status). */
const formStatus = () => within(document.querySelector('form')!).getByRole('status');

describe('route editor', () => {
  it('creates a route through the five steps and shows it in the inspector', async () => {
    const { user, router } = renderApp('/routes/new');
    await screen.findByRole('heading', { level: 1, name: 'New route' });
    const steps = Array.from(document.querySelectorAll('form > fieldset > legend')).map((l) => l.textContent);
    expect(steps).toEqual(['1Identity', '2Match', '3Upstream', '4Policy', '5Filters']);

    await user.type(screen.getByLabelText('Route ID'), 'orders');
    await user.type(screen.getByLabelText('Hostnames'), 'shop.localhost');
    await user.clear(screen.getByLabelText('Path'));
    await user.type(screen.getByLabelText('Path'), '/orders');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));

    expect(await screen.findByRole('complementary', { name: 'orders' })).toBeInTheDocument();
    expect(router.state.location.pathname).toBe('/routes/orders');
  });

  it('names every policy kind in step 4 and says IP access and CORS run before authentication', async () => {
    renderApp('/routes/echo-route/edit');
    const step = (await screen.findByText('Policies applied to this route')).closest('fieldset')!.parentElement!;
    expect(
      within(step).getByText('IP access and CORS run before authentication. A route can use one CORS policy.'),
    ).toBeInTheDocument();
    expect(within(step).getByRole('checkbox', { name: 'ip-limit (Local rate limit)' })).toBeChecked();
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

  it('moves focus to the ID field and announces a blocked save', async () => {
    const { user } = renderApp('/routes/new');
    await user.click(await screen.findByRole('button', { name: 'Save to draft' }));
    const id = screen.getByLabelText('Route ID');
    expect(id).toHaveFocus();
    expect(id).toHaveAccessibleDescription(/Use lowercase letters/);
    expect(formStatus()).toHaveTextContent(/^Not saved: Use lowercase letters/);
    // Editing clears the announcement so keystrokes are never announced.
    await user.type(id, 'a');
    expect(formStatus()).toBeEmptyDOMElement();
  });

  it('focuses the ID field and announces when the ID is a duplicate', async () => {
    const { user } = renderApp('/routes/new');
    const id = await screen.findByLabelText('Route ID');
    await user.type(id, 'echo-route');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(id).toHaveFocus();
    expect(formStatus()).toHaveTextContent('Not saved: Another route already uses this ID.');
  });

  it.each(['1.5', '2abc', '', ' ', '-1'])('rejects weight %j with a visible error and blocks saving', async (bad) => {
    const { user, router } = renderApp('/routes/echo-route/edit');
    const weight = await screen.findByLabelText('Weight');
    await user.clear(weight);
    if (bad !== '') await user.type(weight, bad);
    expect(weight).toHaveAttribute('aria-invalid', 'true');
    expect(weight).toHaveAccessibleDescription('Weight must be a whole number such as 1 or 10.');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    expect(router.state.location.pathname).toBe('/routes/echo-route/edit');
    expect(weight).toHaveFocus();
    expect(formStatus()).toHaveTextContent('Not saved: Weight must be a whole number');
  });

  it('accepts a whole-number weight and saves it', async () => {
    const { user, router } = renderApp('/routes/echo-route/edit');
    const weight = await screen.findByLabelText('Weight');
    await user.clear(weight);
    await user.type(weight, '3');
    expect(weight).toHaveAttribute('aria-invalid', 'false');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await screen.findByRole('complementary', { name: 'echo-route' });
    expect(router.state.location.pathname).toBe('/routes/echo-route');
  });

  it('remounts the form when the route changes without leaving the editor', async () => {
    const { user, router } = renderApp('/routes/new');
    await user.type(await screen.findByLabelText('Route ID'), 'orders');
    await user.type(screen.getByLabelText('Hostnames'), 'shop.localhost');
    await user.click(screen.getByRole('button', { name: 'Save to draft' }));
    await screen.findByRole('complementary', { name: 'orders' });

    await act(() => router.navigate('/routes/echo-route/edit'));
    expect(await screen.findByLabelText('Route ID')).toHaveValue('echo-route');
    await act(() => router.navigate('/routes/orders/edit'));
    expect(await screen.findByLabelText('Route ID')).toHaveValue('orders');
    expect(screen.getByLabelText('Hostnames')).toHaveValue('shop.localhost');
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
    expect(screen.getByLabelText('Hostnames')).toHaveValue('api.localhost\nb.localhost');

    await user.click(screen.getByRole('button', { name: 'Cancel' }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));
    expect(router.state.location.pathname).toBe('/routes/echo-route');
  });
  describe('step 5, filters', () => {
    const filtersStep = async () => (await screen.findByRole('group', { name: /Filters$/ })) as HTMLElement;

    it('starts empty and saves a route without a filters key', async () => {
      const { user } = renderApp('/routes/echo-route/edit');
      const step = await filtersStep();
      expect(within(step).getByText('No changes. Headers are forwarded as received.')).toBeInTheDocument();
      expect(within(step).getByText('No changes. Response headers are returned as the upstream sent them.')).toBeInTheDocument();
      expect(within(step).getByText('No changes. The query is forwarded as received.')).toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: 'Save to draft' }));
      const inspector = await screen.findByRole('complementary', { name: 'echo-route' });
      expect(within(inspector).queryByText('Filters')).not.toBeInTheDocument();
    });

    it('shows a live preview of the prefix rewrite and saves it', async () => {
      const { user } = renderApp('/routes/echo-route/edit');
      const step = await filtersStep();
      await user.click(within(step).getByRole('checkbox', { name: 'Rewrite the URL sent upstream' }));
      await user.selectOptions(within(step).getByLabelText('Path'), 'prefix');
      await user.type(within(step).getByLabelText('With'), '/orders');
      expect(within(step).getByText('GET /api/example → /orders/example')).toBeInTheDocument();
      await user.click(screen.getByRole('button', { name: 'Save to draft' }));
      const inspector = await screen.findByRole('complementary', { name: 'echo-route' });
      expect(within(inspector).getByText('Filters')).toBeInTheDocument();
      expect(within(inspector).getByText('Rewrites /api → /orders')).toBeInTheDocument();
    });

    it('turns the prefix rewrite off when a match is Exact', async () => {
      const { user } = renderApp('/routes/echo-route/edit');
      await user.selectOptions(await screen.findByLabelText('Path match type'), 'Exact');
      const step = await filtersStep();
      await user.click(within(step).getByRole('checkbox', { name: 'Rewrite the URL sent upstream' }));
      expect(within(step).getByRole('option', { name: 'Replace matched prefix' })).toBeDisabled();
      expect(within(step).getByText('Available only when every match of this route is PathPrefix.')).toBeInTheDocument();
    });

    it('flags a prefix rewrite that is still selected after a match becomes Exact', async () => {
      const { user } = renderApp('/routes/echo-route/edit');
      const step = await filtersStep();
      await user.click(within(step).getByRole('checkbox', { name: 'Rewrite the URL sent upstream' }));
      await user.selectOptions(within(step).getByLabelText('Path'), 'prefix');
      expect(within(step).queryByText(/needs every match of this route to be PathPrefix/)).not.toBeInTheDocument();
      await user.selectOptions(screen.getByLabelText('Path match type'), 'Exact');
      expect(within(step).getByLabelText('Path')).toBeInvalid();
      expect(
        within(step).getByText(
          'Replace matched prefix needs every match of this route to be PathPrefix. Choose another path option or change the match type.',
        ),
      ).toBeInTheDocument();
      // Choosing another option clears it.
      await user.selectOptions(within(step).getByLabelText('Path'), 'full');
      expect(within(step).getByLabelText('Path')).toBeValid();
    });

    it('keeps the preview empty until the replacement is a path', async () => {
      const { user } = renderApp('/routes/echo-route/edit');
      const step = await filtersStep();
      await user.click(within(step).getByRole('checkbox', { name: 'Rewrite the URL sent upstream' }));
      await user.selectOptions(within(step).getByLabelText('Path'), 'full');
      expect(within(step).queryByText(/→/)).not.toBeInTheDocument();
      await user.type(within(step).getByLabelText('With'), '/health');
      expect(within(step).getByText('GET /api/example → /health')).toBeInTheDocument();
    });

    it('adds and removes rows, refuses protected names and stops at 16 changes', async () => {
      const { user } = renderApp('/routes/echo-route/edit');
      const step = await filtersStep();
      const table = within(within(step).getByRole('group', { name: 'Request headers' }));
      await user.click(table.getByRole('button', { name: 'Add change' }));
      await user.type(table.getByLabelText('Request headers change 1 name'), 'Host');
      expect(table.getByText('This header is managed by the gateway and cannot be changed here.')).toBeInTheDocument();
      await user.clear(table.getByLabelText('Request headers change 1 name'));
      await user.type(table.getByLabelText('Request headers change 1 name'), 'X-Api-Version');
      await user.selectOptions(table.getByLabelText('Request headers change 1 operation'), 'remove');
      expect(table.getByLabelText('Request headers change 1 value')).toBeDisabled();
      await user.click(table.getByRole('button', { name: 'Remove request headers change 1' }));
      expect(table.queryByLabelText('Request headers change 1 name')).not.toBeInTheDocument();

      for (let i = 0; i < 16; i += 1) await user.click(table.getByRole('button', { name: 'Add change' }));
      expect(table.getByRole('button', { name: 'Add change' })).toBeDisabled();
      expect(table.getByText('At most 16 changes.')).toBeInTheDocument();
    });

    it('shows a schema issue on the row it belongs to, whatever the row order', async () => {
      const { user } = renderApp('/routes/echo-route/edit');
      const step = await filtersStep();
      const table = within(within(step).getByRole('group', { name: 'Request headers' }));
      await user.click(table.getByRole('button', { name: 'Add change' }));
      await user.selectOptions(table.getByLabelText('Request headers change 1 operation'), 'add');
      await user.type(table.getByLabelText('Request headers change 1 name'), 'x-ok');
      await user.click(table.getByRole('button', { name: 'Add change' }));
      await user.type(table.getByLabelText('Request headers change 2 name'), 'bad name');
      // The invalid name is the first `set` of the saved modifier, but the second row of the table.
      expect(table.getByLabelText('Request headers change 2 name')).toBeInvalid();
      expect(table.getByLabelText('Request headers change 1 name')).toBeValid();
    });
  });
});
